"""Poly VideoOS (Studio X30, X32, X50, X52, X70, X72, G7500, G62) over its local REST API.

Sources:
- REST API guide for VideoOS 4.4.0: https://kaas.hpcloud.hp.com/pdf-public/pdf_11545198_en-US-1.pdf
- OpenAPI file for VideoOS 5.0: https://developers.hp.com/node/289516
- Sign-in cookies and X-XSRF-TOKEN: https://developers.hp.com/node/289931 and /node/290241

Calls that only the 5.0 file documents are treated as optional, because the X30 stays on 4.x.

Zoom, Google Meet and Teams ("partner modes"): the web page and API stay on, and HP's partner-mode
guide names the REST API as a way to restart. The 5.0 file says volume is refused. HP support staff
say the API is fully supported only in Poly Video mode, so the rest is marked as unconfirmed.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from ..tls import PinnedContext, pinned_context
from .base import Adapter, Capability, DeviceError, Paired, PortalLogin, Status, offline_hint

XSRF_COOKIE = "XSRF-TOKEN"
XSRF_HEADER = "X-XSRF-TOKEN"

LENS_ROUTE = (
    "HP documents a local password change only from VideoOS 5.0. For this device, change it in"
    " Poly Lens (Settings > Security > Local Accounts) or on the device's own page."
)

LOCKED = {"ACCOUNT_LOCKED_OUT", "ACCOUNT_LOCKED_OUT_FIRST_TIME", "PORT_LOCKED_OUT", "PORT_LOCKED_OUT_FIRST_TIME"}

PARTNER_APPS = {"zoom", "meet", "teams"}
MUTE_NOTE = (
    "Not confirmed on a real device in this meeting app. The app may keep showing its own microphone"
    " state, so check the room after using this."
)
VOLUME_NOTE = "Not confirmed on a real device in this meeting app. HP says to use the meeting app's own volume."

STATUS_NAMES = {
    "ipnetwork": "Network",
    "sipserver": "SIP server",
    "gatekeeper": "H.323 gatekeeper",
    "calendar": "Calendar",
    "microphones": "Microphones",
    "provisioning": "Provisioning service",
    "globaldirectory": "Global directory",
    "mr.audio": "Paired audio devices",
    "mr.camera": "Cameras",
}


class _Client(httpx.AsyncClient):
    tls: PinnedContext


class PolyAdapter(Adapter):
    key = "poly"
    label = "Poly Studio X, G7500 or G62"
    needs_login = True
    portal_note = (
        "Signed-in opening is built on HP's documented API session and has only been tested with a"
        " simulated device. If the page still asks for a login, use the direct link."
    )
    password_help = LENS_ROUTE

    def __init__(self, target):
        super().__init__(target)
        self._client: _Client | None = None
        self._signed_in = False
        self._login_refused: DeviceError | None = None
        self._lock = asyncio.Lock()
        self._info: dict[str, Any] = {}
        self._paired: list[Paired] = []
        self._password_call = False
        self._default_password = False
        self._details_read = False

    # --- connection ---------------------------------------------------------------------------

    def _new_client(self) -> _Client:
        if not self.target.fingerprint:
            raise DeviceError("cert_changed", "The device certificate has not been approved yet.")
        tls = pinned_context(self.target.fingerprint)
        client = _Client(
            base_url=self.target.origin,
            verify=tls,
            timeout=httpx.Timeout(10.0, connect=5.0),
            headers={"Origin": self.target.origin, "Referer": self.target.origin + "/"},
            trust_env=False,
        )
        client.tls = tls
        return client

    async def _send(self, client: _Client, method: str, path: str, **options) -> httpx.Response:
        token = client.cookies.get(XSRF_COOKIE)
        headers = {XSRF_HEADER: token} if token and method != "GET" else {}
        try:
            return await client.request(method, path, headers=headers, **options)
        except httpx.HTTPError as error:
            if client.tls.mismatch:
                raise DeviceError(
                    "cert_changed",
                    "The device presented a different certificate, so nothing was sent to it."
                    " An admin must approve the new certificate.",
                ) from error
            if isinstance(error, (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError)):
                raise DeviceError("no_reply", "The device closed the connection without answering.") from error
            raise DeviceError("offline", "The device does not answer." + offline_hint(error)) from error

    async def _sign_in(self) -> _Client:
        """Open a new signed-in client. A refused password is never retried on its own (lockouts)."""
        if self._login_refused:
            raise self._login_refused
        client = self._new_client()
        try:
            reply = await self._send(
                client,
                "POST",
                "/rest/session",
                json={"user": self.target.username, "password": self.target.password},
            )
            body = _json(reply)
            body = body if isinstance(body, dict) else {}
            if reply.status_code == 200 and body.get("success") is not False:
                return client
            if reply.status_code >= 500 or reply.status_code == 404:
                raise DeviceError("offline", f"The device could not sign in (HTTP {reply.status_code}).")
            result = (body.get("loginStatus") or {}).get("loginResult", "")
            if result in LOCKED:
                message = "The device has locked this login after too many wrong passwords. Wait, then retry."
            elif result == "PASSWORD_EXPIRED":
                message = "The device says this password has expired. Change it on the device's own page."
            else:
                message = "The device refused this username or password."
            self._login_refused = DeviceError("login_refused", message)
            raise self._login_refused
        except BaseException:
            await client.aclose()
            raise

    async def _call(self, method: str, path: str, **options) -> httpx.Response:
        """Send a request, signing in first or once more when the device has ended the session."""
        async with self._lock:
            fresh = False
            if self._client is None:
                self._client = await self._sign_in()
                fresh = True
            reply = await self._send(self._client, method, path, **options)
            if reply.status_code in (401, 403) and not fresh:
                await self._drop_client()
                self._client = await self._sign_in()
                reply = await self._send(self._client, method, path, **options)
            return reply

    async def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client:
            await client.aclose()

    async def _read(self, path: str, method: str = "GET", **options) -> Any:
        """Read optional data. None means this firmware does not offer the call."""
        reply = await self._call(method, path, **options)
        return _json(reply) if reply.status_code == 200 else None

    async def close(self) -> None:
        if self._client:
            try:
                await self._send(self._client, "DELETE", "/rest/session")
            except DeviceError:
                pass
            await self._drop_client()

    # --- status -------------------------------------------------------------------------------

    @property
    def _major(self) -> int:
        match = re.match(r"\D*(\d+)\.", str(self._info.get("softwareVersion") or ""))
        return int(match.group(1)) if match else 0

    async def _read_details(self) -> None:
        # Kept values change only after a reply, because an action may read them at the same time.
        self._info = await self._read("/rest/system") or {}
        devices = await self._read("/rest/devicemanagement/devices", "POST", json={})
        if devices is None:
            # Reported by an HP community user on 4.x; HP does not document it for that version.
            devices = await self._read(
                "/rest/current/devicemanagement/devices", "POST", json={"deviceState": "PAIRED"}
            )
        self._paired = [
            Paired(
                name=str(item.get("productName") or item.get("systemName") or "Accessory"),
                state=str(item.get("deviceState") or "").capitalize(),
                ip=str(item.get("ip") or ""),
                serial=str(item.get("serialNumber") or ""),
                firmware=str(item.get("softwareVersion") or ""),
            )
            for item in (devices if isinstance(devices, list) else [])
            if isinstance(item, dict) and item.get("deviceState") not in ("UNPAIRED", "FORGOTTEN")
        ]
        default = await self._read("/rest/security/password/ADMIN/default") if self._major >= 5 else None
        self._password_call = isinstance(default, bool)
        self._default_password = default is True
        self._details_read = True

    async def status(self, full: bool = False) -> Status:
        reply = await self._call("GET", "/rest/system/status")
        areas = _json(reply)
        if reply.status_code != 200 or not isinstance(areas, list):
            raise DeviceError(
                "wrong_type",
                f"This address answered, but not like a Poly VideoOS device (HTTP {reply.status_code}).",
            )
        if full or not self._details_read:
            await self._read_details()

        status = Status(
            state="online",
            capabilities={Capability.REBOOT, Capability.MUTE, Capability.PORTAL},
            model=str(self._info.get("model") or ""),
            serial=str(self._info.get("serialNumber") or ""),
            firmware=str(self._info.get("softwareVersion") or ""),
            paired=self._paired,
        )
        for area in areas:
            name = str(area.get("name", "")).removeprefix("system.status.")
            if name in STATUS_NAMES:
                states = ", ".join(str(item).replace("_", " ") for item in area.get("stateList") or [])
                status.checks.append((STATUS_NAMES[name], states))

        audio = await self._read("/rest/audio")
        if isinstance(audio, dict) and isinstance(audio.get("muted"), bool):
            status.muted = audio["muted"]
        mode = await self._read("/rest/system/mode")
        reported = _platform(str(mode.get("app") or "")) if isinstance(mode, dict) else ""
        status.platform = reported or self.target.platform
        partner = status.platform in PARTNER_APPS
        if partner:
            status.notes["mute"] = MUTE_NOTE

        volume = await self._call("GET", "/rest/audio/volume")
        level = _json(volume)
        if volume.status_code == 200 and isinstance(level, int):
            status.volume = level
            status.capabilities.add(Capability.VOLUME)
            if partner:
                status.notes["volume"] = VOLUME_NOTE
        else:
            status.unavailable["Volume"] = (
                "The device does not allow this while Zoom, Google Meet or Teams is active."
                " Use the touch controller or the meeting service's portal."
                if volume.status_code == 400
                else f"The device did not report its volume (HTTP {volume.status_code})."
            )

        status.in_call = await self._in_call()
        if self._major >= 5:
            if any(item.state == "Connected" for item in self._paired):
                status.capabilities.add(Capability.REBOOT_PAIRED)
        if self._password_call:
            status.capabilities.add(Capability.PASSWORD)
        else:
            status.unavailable["Change admin password"] = LENS_ROUTE
        if self._default_password:
            status.warnings.append("This device still uses its default admin password.")
        return status

    async def _in_call(self) -> bool | None:
        apps = await self._read("/rest/system/apps/state")
        if isinstance(apps, list):
            return any(app.get("inMeeting") or app.get("inPhoneCall") for app in apps if isinstance(app, dict))
        calls = await self._read("/rest/conferences")
        # An empty list on 4.x says nothing about a Zoom, Meet or Teams meeting.
        return True if calls else None

    # --- actions ------------------------------------------------------------------------------

    async def reboot(self, include_paired: bool = False) -> str:
        body: dict[str, Any] = {"action": "reboot"}
        if self._major >= 5:
            body["restartAll"] = include_paired
        try:
            reply = await self._call("POST", "/rest/system/reboot", json=body)
        except DeviceError as error:
            if error.kind != "no_reply":
                raise
            message = "Reboot sent. The device closed the connection before confirming."
        else:
            self._require(reply, "reboot")
            message = "Reboot accepted by the device."
        async with self._lock:
            await self._drop_client()
        return message

    async def set_mute(self, muted: bool) -> str:
        reply = await self._call("POST", "/rest/audio/muted", json=muted)
        self._require(reply, "change the microphone")
        if await self._read("/rest/audio/muted") is not muted:
            raise DeviceError(
                "failed", "The device accepted the change but its microphone state did not change."
            )
        return "Microphones muted." if muted else "Microphones unmuted."

    async def set_volume(self, level: int) -> str:
        reply = await self._call("POST", "/rest/audio/volume", json=level)
        if reply.status_code == 400:
            raise DeviceError(
                "unsupported",
                "The device refused the volume change. It does this while Zoom, Google Meet"
                " or Teams is active.",
            )
        self._require(reply, "change the volume")
        actual = await self._read("/rest/audio/volume")
        if actual != level:
            raise DeviceError("failed", f"The device accepted the change but reports volume {actual}.")
        return f"Volume set to {level}."

    async def change_password(self, new_password: str) -> None:
        if not self._password_call:
            raise DeviceError("unsupported", LENS_ROUTE)
        reply = await self._call(
            "POST",
            "/rest/security/password/ADMIN",
            json={"oldPassword": self.target.password, "newPassword": new_password},
        )
        body = _json(reply)
        if reply.status_code != 200 or not isinstance(body, dict) or body.get("success") is not True:
            reason = str(body.get("reason") or "") if isinstance(body, dict) else ""
            for secret in (self.target.password, new_password):
                reason = reason.replace(secret, "***")
            raise DeviceError("failed", f"The device refused the new password. {reason[:200]}".strip())

    async def portal_login(self) -> PortalLogin:
        client = await self._sign_in()
        client.headers.pop("Referer", None)
        return PortalLogin(
            client=client,
            ssl_context=client.tls,
            csrf_cookie=XSRF_COOKIE,
            csrf_header=XSRF_HEADER,
            logout=("DELETE", "/rest/session"),
        )

    @staticmethod
    def _require(reply: httpx.Response, what: str) -> None:
        if reply.status_code not in (200, 204):
            raise DeviceError("failed", f"The device refused to {what} (HTTP {reply.status_code}).")


def _platform(app: str) -> str:
    """Map the app name the device reports. HP does not publish the exact values."""
    app = app.lower()
    for word, platform in (
        ("zoom", "zoom"), ("meet", "meet"), ("google", "meet"), ("teams", "teams"), ("device", "device"),
        ("poly", "poly"),
    ):
        if word in app:
            return platform
    return ""


def _json(reply: httpx.Response) -> Any:
    try:
        return reply.json()
    except ValueError:
        return None
