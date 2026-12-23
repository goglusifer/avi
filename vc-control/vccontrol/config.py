"""Settings, read from environment variables so no file with secrets is needed."""

from __future__ import annotations

import ipaddress
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

Network = ipaddress.IPv4Network | ipaddress.IPv6Network

PRIVATE_NETWORKS = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"


def _ports(text: str) -> list[int]:
    ports: list[int] = []
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        ports.extend(range(int(first), int(last or first) + 1))
    return ports


def _networks(text: str) -> list[Network]:
    return [ipaddress.ip_network(part.strip()) for part in text.split(",") if part.strip()]


def default_data_dir() -> Path:
    """A per-user folder, so no admin rights are needed and replacing the program keeps the data."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "VCControl"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "VCControl"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "vccontrol"


@dataclass
class Settings:
    data_dir: Path = field(default_factory=default_data_dir)
    key_file: Path | None = None
    cert_file: Path | None = None
    cert_key_file: Path | None = None
    lan: bool = False
    port: int = 8443
    portal_ports: list[int] = field(default_factory=lambda: list(range(8444, 8452)))
    allowed_networks: list[Network] = field(default_factory=lambda: _networks(PRIVATE_NETWORKS))
    allow_loopback: bool = False
    poll_seconds: float = 30.0
    portal_idle_seconds: int = 15 * 60
    portal_max_seconds: int = 60 * 60
    session_idle_seconds: int = 60 * 60
    session_max_seconds: int = 12 * 60 * 60

    def __post_init__(self) -> None:
        if bool(self.cert_file) != bool(self.cert_key_file):
            raise ValueError("Set VCC_CERT_FILE and VCC_CERT_KEY_FILE together, or neither.")
        self.data_dir = Path(self.data_dir)
        self.key_file = Path(self.key_file or self.data_dir / "secret.key")
        self.cert_file = Path(self.cert_file or self.data_dir / "app-cert.pem")
        self.cert_key_file = Path(self.cert_key_file or self.data_dir / "app-key.pem")
        if self.port in self.portal_ports:
            raise ValueError("VCC_PORT must not be one of VCC_PORTAL_PORTS")

    @property
    def bind(self) -> str:
        """Only this computer, unless the person who starts the app asks for network access."""
        return "0.0.0.0" if self.lan else "127.0.0.1"

    @property
    def scheme(self) -> str:
        """HTTPS whenever traffic leaves this computer. Loopback traffic never does."""
        return "https" if self.lan else "http"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "vccontrol.db"

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            data_dir=Path(env.get("VCC_DATA_DIR") or default_data_dir()),
            key_file=Path(env["VCC_KEY_FILE"]) if env.get("VCC_KEY_FILE") else None,
            cert_file=Path(env["VCC_CERT_FILE"]) if env.get("VCC_CERT_FILE") else None,
            cert_key_file=Path(env["VCC_CERT_KEY_FILE"]) if env.get("VCC_CERT_KEY_FILE") else None,
            lan=env.get("VCC_LAN", "") == "1",
            port=int(env.get("VCC_PORT", "8443")),
            portal_ports=_ports(env.get("VCC_PORTAL_PORTS", "8444-8451")),
            allowed_networks=_networks(env.get("VCC_ALLOWED_NETWORKS", PRIVATE_NETWORKS)),
            allow_loopback=env.get("VCC_ALLOW_LOOPBACK", "") == "1",
            poll_seconds=float(env.get("VCC_POLL_SECONDS", "30")),
        )

    def check_address(self, text: str) -> str:
        """Return a normalised device address, or raise ValueError with a message for the user.

        Only IP addresses are accepted: a host name could later point somewhere else and
        receive a stored device password.
        """
        try:
            address = ipaddress.ip_address(text.strip().strip("[]"))
        except ValueError:
            raise ValueError("Enter an IP address, for example 192.168.1.20.") from None
        if address.is_loopback:
            if self.allow_loopback:
                return str(address)
            raise ValueError("This address points to the app's own computer.")
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise ValueError("This address cannot belong to a device on your network.")
        if not any(address in network for network in self.allowed_networks):
            raise ValueError("This address is outside the networks allowed in VCC_ALLOWED_NETWORKS.")
        return str(address)
