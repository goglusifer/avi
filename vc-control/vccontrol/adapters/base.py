"""The contract every vendor adapter follows.

An adapter object belongs to one device and may keep a signed-in session. It reports what the
device supports right now, and the app shows and allows only those actions.
"""

from __future__ import annotations

import errno
import ssl
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum

import httpx


class Capability(StrEnum):
    REBOOT = "reboot"
    REBOOT_PAIRED = "reboot_paired"
    MUTE = "mute"
    VOLUME = "volume"
    PASSWORD = "password"
    PORTAL = "portal"


LOCAL_NETWORK_HINT = (
    " If other devices fail too, this Mac may be blocking local network access. Start the app with"
    " start-mac.command, or allow it in System Settings > Privacy & Security > Local Network."
)


def offline_hint(error: BaseException | None) -> str:
    """macOS reports a blocked local network as "no route to host", the same as a device that is off."""
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        if sys.platform == "darwin" and isinstance(error, OSError) and error.errno == errno.EHOSTUNREACH:
            return LOCAL_NETWORK_HINT
        seen.append(error)
        error = error.__cause__ or error.__context__
    return ""


class DeviceError(Exception):
    """A failure with a message that is safe to show. `kind` drives how the app reacts."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Platform:
    """The meeting app a room runs, and where that service manages its rooms."""

    label: str
    portal_name: str = ""
    portal_url: str = ""
    portal_help: str = ""


PLATFORMS = {
    "zoom": Platform(
        "Zoom Rooms",
        "Zoom Device Management",
        "https://zoom.us/signin",
        "Restart, app and firmware upgrades, factory reset. Needs an account with Zoom Rooms.",
    ),
    "meet": Platform(
        "Google Meet",
        "Google Admin console",
        "https://admin.google.com",
        "Mute, hang up, connect to a meeting, reboot now or when idle, default volume."
        " Needs a Google Meet hardware licence for the device.",
    ),
    "teams": Platform(
        "Microsoft Teams Rooms",
        "Teams Rooms Pro Management",
        "https://portal.rooms.microsoft.com",
        "Inventory and updates. Other actions depend on the Teams Rooms licence.",
    ),
    "poly": Platform("Poly Video"),
    "device": Platform("Poly Device Mode"),
}


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    scheme: str = "https"
    username: str = ""
    password: str = field(default="", repr=False)
    fingerprint: str | None = None
    platform: str = ""

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        default = {"https": 443, "http": 80}.get(self.scheme)
        return f"{self.scheme}://{host}" + ("" if self.port == default else f":{self.port}")


@dataclass
class Paired:
    """A touch controller or other accessory that the main device reports."""

    name: str
    state: str
    ip: str = ""
    serial: str = ""
    firmware: str = ""


@dataclass
class Status:
    state: str  # "online": signed in and answering. "reachable": the address answers, nothing more is known.
    capabilities: set[Capability] = field(default_factory=set)
    unavailable: dict[str, str] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    platform: str = ""
    model: str = ""
    serial: str = ""
    firmware: str = ""
    in_call: bool | None = None
    muted: bool | None = None
    volume: int | None = None
    paired: list[Paired] = field(default_factory=list)
    checks: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class PortalLogin:
    """A signed-in HTTP client for the device's own web page. It never leaves the server."""

    client: httpx.AsyncClient
    ssl_context: ssl.SSLContext | None
    csrf_cookie: str | None = None
    csrf_header: str | None = None
    logout: tuple[str, str] | None = None


class Adapter(ABC):
    key: str
    label: str
    needs_login: bool = False
    default_port: int = 443
    default_scheme: str = "https"
    password_help: str = ""
    portal_note: str = ""
    cloud_link: tuple[str, str] | None = None

    def __init__(self, target: Target):
        self.target = target

    @abstractmethod
    async def status(self, full: bool = False) -> Status:
        """Read the current state. `full` also re-reads details that rarely change."""

    async def reboot(self, include_paired: bool = False) -> str:
        raise self._unsupported()

    async def set_mute(self, muted: bool) -> str:
        raise self._unsupported()

    async def set_volume(self, level: int) -> str:
        raise self._unsupported()

    async def change_password(self, new_password: str) -> None:
        raise self._unsupported()

    async def portal_login(self) -> PortalLogin:
        raise self._unsupported()

    async def close(self) -> None:
        return None

    @staticmethod
    def _unsupported() -> DeviceError:
        return DeviceError("unsupported", "This device type does not support that action.")
