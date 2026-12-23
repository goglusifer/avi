"""Signed-in access to a device's own web page, without giving the browser the password.

Each open device page gets its own port, so it has a different web origin from the app and from
other devices. The server signs in to the device, keeps the device's cookies to itself and passes
requests through. The browser holds only a random cookie that is useless outside this gateway.
"""

from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field

import httpx
import websockets
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from .adapters import DeviceError, PortalLogin, Target
from .config import Settings
from .crypto import token_hash
from .db import Database
from .manager import Manager

ENTER = "/__vccontrol/enter"
TICKET_SECONDS = 60
MAX_REWRITE = 16 * 1024 * 1024

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
    "trailer", "transfer-encoding", "upgrade",
}
DROP_REQUEST = HOP_BY_HOP | {
    "host", "cookie", "origin", "referer", "forwarded", "x-forwarded-for", "x-forwarded-host",
    "x-forwarded-proto", "x-xsrf-token", "accept-encoding",
}
# Strict-Transport-Security would apply to this app's whole host name, not just this port.
DROP_RESPONSE = HOP_BY_HOP | {
    "set-cookie", "strict-transport-security", "public-key-pins", "clear-site-data", "alt-svc",
    "cache-control", "expires", "access-control-allow-origin", "access-control-allow-credentials",
    "service-worker-allowed",
}
REWRITE_TYPES = ("text/html", "text/css", "text/javascript", "application/javascript", "application/x-javascript")


@dataclass
class Portal:
    port: int
    device_id: int
    device_name: str
    user_id: int
    username: str
    source: str
    app_session: str
    target: Target
    login: PortalLogin
    ticket: str | None
    cookie: str = ""
    created: float = field(default_factory=time.time)
    used: float = field(default_factory=time.time)
    sockets: set[asyncio.Task] = field(default_factory=set)

    @property
    def cookie_name(self) -> str:
        return f"vccontrol_portal_{self.port}"


class PortalGateway:
    """ASGI app that serves every portal port."""

    def __init__(self, settings: Settings, db: Database, manager: Manager):
        self.settings = settings
        self.db = db
        self.manager = manager
        self.open: dict[int, Portal] = {}
        self._last_port: dict[int, int] = {}
        self._opening = asyncio.Lock()

    async def start(self, device_id: int, user, app_session: str, source: str) -> tuple[int, str]:
        """Sign in to the device and reserve a port. Returns the port and a single-use ticket."""
        row = self.db.device(device_id)
        if row is None:
            raise DeviceError("failed", "This device no longer exists.")
        async with self._opening:
            for portal in list(self.open.values()):
                if portal.device_id == device_id and portal.app_session == app_session:
                    await self.close(portal, "opened again")
            free = [port for port in self.settings.portal_ports if port not in self.open]
            if not free:
                raise DeviceError("failed", "All device page slots are in use. Close one and try again.")
            # Reusing a port for another device could mix up what the browser stored for it.
            previous = self._last_port.get(device_id)
            others = {port for key, port in self._last_port.items() if key != device_id}
            port = previous if previous in free else next((p for p in free if p not in others), free[0])
            login = await self.manager.adapter(row).portal_login()
            ticket = secrets.token_urlsafe(32)
            self._last_port[device_id] = port
            self.open[port] = Portal(
                port=port,
                device_id=device_id,
                device_name=row["name"],
                user_id=user["id"],
                username=user["username"],
                source=source,
                app_session=app_session,
                target=self.manager.target(row),
                login=login,
                ticket=token_hash(ticket),
            )
        return port, ticket

    async def close(self, portal: Portal, reason: str) -> None:
        if self.open.get(portal.port) is not portal:
            return
        del self.open[portal.port]
        for task in list(portal.sockets):
            task.cancel()
        if portal.login.logout:
            method, path = portal.login.logout
            try:
                await portal.login.client.request(
                    method, path, headers=self._csrf(portal), timeout=httpx.Timeout(4.0)
                )
            except httpx.HTTPError:
                pass
        await portal.login.client.aclose()
        self.db.audit(portal.username, portal.source, "portal_close", portal.device_name, detail=reason)

    async def close_where(self, reason: str, **match) -> None:
        for portal in list(self.open.values()):
            if all(getattr(portal, key) == value for key, value in match.items()):
                await self.close(portal, reason)

    async def reap_forever(self) -> None:
        while True:
            await asyncio.sleep(5)
            for portal in list(self.open.values()):
                if reason := self._ended(portal):
                    await self.close(portal, reason)

    async def stop(self) -> None:
        for portal in list(self.open.values()):
            await self.close(portal, "app stopped")

    def _ended(self, portal: Portal) -> str:
        """Why this portal may no longer be used, or an empty string."""
        now = time.time()
        if now - portal.created > self.settings.portal_max_seconds:
            return "time limit"
        if now - portal.used > self.settings.portal_idle_seconds:
            return "not used"
        if portal.ticket and now - portal.created > TICKET_SECONDS:
            return "never opened"
        allowed = self.db.one(
            "SELECT 1 FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND u.role = 'admin' AND u.disabled = 0",
            portal.app_session,
        )
        return "" if allowed else "signed out of the app"

    # --- requests -----------------------------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        portal = self.open.get(scope["server"][1])
        if scope["type"] == "websocket":
            await self._websocket(WebSocket(scope, receive, send), portal)
            return
        request = Request(scope, receive)
        response = await self._respond(request, portal)
        await response(scope, receive, send)

    async def _respond(self, request: Request, portal: Portal | None) -> Response:
        if portal and (reason := self._ended(portal)):
            await self.close(portal, reason)
            portal = None
        if portal is None:
            return _notice("This device page is closed", "Open it again from VC Control.")
        if request.url.path == ENTER:
            return self._enter(request, portal)
        if not self._has_cookie(request.cookies, portal):
            return _notice("This device page belongs to another session", "Open it again from VC Control.")
        if not _same_origin(request):
            return _notice("Request refused", "It did not come from this device page.")
        if request.headers.get("service-worker") == "script":
            return Response(status_code=403)
        return await self._forward(request, portal)

    def _enter(self, request: Request, portal: Portal) -> Response:
        ticket = token_hash(request.query_params.get("ticket", ""))
        if not portal.ticket or not hmac.compare_digest(ticket, portal.ticket):
            return _notice("This link was already used", "Open the device page again from VC Control.")
        portal.ticket = None
        cookie = secrets.token_urlsafe(32)
        portal.cookie = token_hash(cookie)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            portal.cookie_name, cookie, httponly=True, secure=request.url.scheme == "https", samesite="strict"
        )
        response.headers["Clear-Site-Data"] = '"cache", "storage"'
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @staticmethod
    def _has_cookie(cookies: dict[str, str], portal: Portal) -> bool:
        value = cookies.get(portal.cookie_name, "")
        return bool(portal.cookie) and hmac.compare_digest(token_hash(value), portal.cookie)

    @staticmethod
    def _csrf(portal: Portal) -> dict[str, str]:
        if portal.login.csrf_cookie and portal.login.csrf_header:
            token = portal.login.client.cookies.get(portal.login.csrf_cookie)
            if token:
                return {portal.login.csrf_header: token}
        return {}

    async def _forward(self, request: Request, portal: Portal) -> Response:
        portal.used = time.time()
        client = portal.login.client
        own_origin = f"{request.url.scheme}://{request.headers['host']}"
        headers = {
            name: value
            for name, value in request.headers.items()
            if name not in DROP_REQUEST and not name.startswith("sec-")
        }
        headers["origin"] = portal.target.origin
        headers["referer"] = portal.target.origin + "/"
        headers["accept-encoding"] = "gzip"
        headers |= self._csrf(portal)
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        path = request.scope.get("raw_path", request.url.path.encode()).decode("ascii")
        query = request.scope["query_string"].decode("ascii")
        try:
            reply = await client.send(
                client.build_request(
                    request.method,
                    httpx.URL(portal.target.origin + path + (f"?{query}" if query else "")),
                    headers=headers,
                    content=request.stream() if has_body else None,
                    timeout=httpx.Timeout(60.0, connect=5.0),
                ),
                stream=True,
            )
        except httpx.HTTPError:
            return _notice("The device does not answer", "It may be restarting. Try again in a few minutes.", 502)

        response_headers = {}
        for name, value in reply.headers.items():
            if name not in DROP_RESPONSE:
                response_headers[name] = _rewrite(value, portal.target, own_origin)
        response_headers["cache-control"] = "no-store"

        kind = reply.headers.get("content-type", "").partition(";")[0].strip().lower()
        size = int(reply.headers.get("content-length") or 0)
        if kind in REWRITE_TYPES and size <= MAX_REWRITE and request.method != "HEAD":
            try:
                await reply.aread()
            except httpx.HTTPError:
                return _notice("The device stopped answering", "Try again in a few minutes.", 502)
            finally:
                await reply.aclose()
            for name in ("content-encoding", "content-length", "etag"):
                response_headers.pop(name, None)
            encoding = reply.charset_encoding or "utf-8"
            text = _rewrite(reply.content.decode(encoding, "surrogateescape"), portal.target, own_origin)
            return Response(text.encode(encoding, "surrogateescape"), reply.status_code, response_headers)

        async def body():
            try:
                async for chunk in reply.aiter_raw():
                    yield chunk
            finally:
                await reply.aclose()

        return StreamingResponse(body(), reply.status_code, response_headers)

    # --- websockets ---------------------------------------------------------------------------

    async def _websocket(self, browser: WebSocket, portal: Portal | None) -> None:
        own_origin = f"{'https' if browser.url.scheme == 'wss' else 'http'}://{browser.headers.get('host', '')}"
        if (
            portal is None
            or self._ended(portal)
            or not self._has_cookie(browser.cookies, portal)
            or browser.headers.get("origin") != own_origin
        ):
            await browser.close(1008)
            return
        path = browser.scope.get("raw_path", browser.url.path.encode()).decode("ascii")
        query = browser.scope["query_string"].decode("ascii")
        url = "ws" + portal.target.origin.removeprefix("http") + path + (f"?{query}" if query else "")
        cookies = "; ".join(f"{item.name}={item.value}" for item in portal.login.client.cookies.jar)
        try:
            device = await websockets.connect(
                url,
                ssl=portal.login.ssl_context if url.startswith("wss") else None,
                origin=portal.target.origin,
                additional_headers={"Cookie": cookies} if cookies else {},
                subprotocols=browser.scope.get("subprotocols") or None,
                open_timeout=8,
                proxy=None,
            )
        except (OSError, TimeoutError, websockets.WebSocketException):
            await browser.close(1011)
            return
        await browser.accept(device.subprotocol)

        async def upstream() -> None:
            while True:
                message = await browser.receive()
                if message["type"] == "websocket.disconnect":
                    return
                portal.used = time.time()
                await device.send(message["text"] if message.get("text") is not None else message["bytes"])

        async def downstream() -> None:
            async for message in device:
                await (browser.send_text(message) if isinstance(message, str) else browser.send_bytes(message))

        tasks = {asyncio.ensure_future(upstream()), asyncio.ensure_future(downstream())}
        portal.sockets |= tasks
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            portal.sockets -= tasks
            await device.close()
            try:
                await browser.close()
            except (RuntimeError, WebSocketDisconnect):
                pass


def _same_origin(request: Request) -> bool:
    """Refuse requests started by other pages, including other ports on this host."""
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.headers.get('host', '')}":
        return False
    if request.method in ("GET", "HEAD", "OPTIONS"):
        site = request.headers.get("sec-fetch-site", "same-origin")
        return site in ("same-origin", "none") or request.headers.get("sec-fetch-mode") == "navigate"
    return origin is not None


def _rewrite(text: str, target: Target, own_origin: str) -> str:
    """Point absolute links to the device back to this gateway."""
    host = f"[{target.host}]" if ":" in target.host else target.host
    own_socket = "ws" + own_origin.removeprefix("http")
    standard = target.port in (80, 443)
    for scheme, port, replacement in (
        ("https", 443, own_origin), ("wss", 443, own_socket), ("http", 80, own_origin), ("ws", 80, own_socket),
    ):
        # A link without a port means the standard one. The end check keeps 192.168.1.2 out of 192.168.1.20.
        pattern = f"(?::{target.port}|:{port})?" if standard else f":{target.port}"
        text = re.sub(rf"{scheme}://{re.escape(host)}{pattern}(?![\w:-]|\.\w)", replacement, text)
    return text


def _notice(title: str, message: str, status: int = 403) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><title>{title}</title>"
        f"<body style='font:16px system-ui;max-width:32rem;margin:20vh auto;padding:0 1rem'>"
        f"<h1 style='font-size:1.3rem'>{title}</h1><p>{message}</p>",
        status,
        {"Cache-Control": "no-store"},
    )
