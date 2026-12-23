import re
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from vccontrol.__main__ import open_sockets, prepare, prepare_certificate
from vccontrol.config import Settings
from vccontrol.simulator import SimulatedDevice
from vccontrol.web import create_app

PASSWORD = "test-only-password"


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    for item in sockets:
        item.bind(("127.0.0.1", 0))
    ports = [item.getsockname()[1] for item in sockets]
    for item in sockets:
        item.close()
    return ports


def wait_for(check, seconds: float = 20):
    end = time.time() + seconds
    while time.time() < end:
        if result := check():
            return result
        time.sleep(0.1)
    raise AssertionError("The expected state was not reached in time.")


class RunningApp:
    def __init__(self, tmp_path, lan: bool = False):
        port, *portals = free_ports(4)
        self.settings = Settings(
            data_dir=tmp_path / "data", port=port, portal_ports=tuple(portals), poll_seconds=1,
            allow_loopback=True, lan=lan,
        )
        prepare(self.settings)
        options = {}
        if lan:
            prepare_certificate(self.settings)
            options = {
                "ssl_certfile": str(self.settings.cert_file), "ssl_keyfile": str(self.settings.cert_key_file),
            }
        self.app = create_app(self.settings)
        self.state = self.app.state
        self.server = uvicorn.Server(
            uvicorn.Config(self.app, log_level="warning", timeout_graceful_shutdown=1, **options)
        )
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": open_sockets(self.settings)}, daemon=True
        )
        self.thread.start()
        wait_for(lambda: self.server.started)
        self.url = f"{self.settings.scheme}://127.0.0.1:{port}"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(15)

    def client(self, username="admin", password=PASSWORD):
        return Client(self, username, password)


class Client:
    """A person using the pages: reads the CSRF token from the page and posts forms."""

    def __init__(self, app: RunningApp, username: str, password: str):
        self.app = app
        self.http = httpx.Client(base_url=app.url, follow_redirects=True, verify=False, timeout=30, trust_env=False)
        self.login = self.http.post("/login", data={"username": username, "password": password})
        found = re.search(r'name="csrf" value="([^"]+)"', self.login.text)
        self.csrf = found.group(1) if found else ""

    def get(self, path):
        return self.http.get(path)

    def post(self, path, **data):
        return self.http.post(path, data={"csrf": self.csrf} | data)

    def add(self, device: SimulatedDevice, name="Board room", **extra):
        reply = self.post(
            "/devices/new", kind="poly", name=name, host="127.0.0.1", port=str(device.port), username="admin",
            password=device.password, **extra,
        )
        assert "Save device" in reply.text, reply.text
        assert device.password not in reply.text
        token = re.search(r'name="pending" value="([^"]+)"', reply.text).group(1)
        return self.post("/devices/new", pending=token)

    def device(self, device_id=1):
        return next(item for item in self.get("/api/devices").json() if item["id"] == device_id)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("VCC_ADMIN_PASSWORD", PASSWORD)
    running = RunningApp(tmp_path)
    yield running
    running.stop()


@pytest.fixture
def admin(app):
    return app.client()


@pytest.fixture
def simulate(tmp_path):
    devices = []

    def start(profile="x32-zoom", **options):
        device = SimulatedDevice(
            profile, free_ports(1)[0], folder=tmp_path, reboot_seconds=6, **options
        ).start()
        devices.append(device)
        return device

    yield start
    for device in devices:
        device.stop()
