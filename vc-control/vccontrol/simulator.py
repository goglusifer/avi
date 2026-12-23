"""Simulated Poly devices for development and tests. Not a copy of HP's software.

Each device follows the parts of HP's published API that the app uses. Calls that HP documents only
for VideoOS 5.0 answer 404 on the 4.x profiles. The web page is this project's own test page.

    python -m vccontrol.simulator --profiles x30-zoom,x32-zoom --port 9441
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import secrets
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from .tls import create_certificate

PROFILES = {
    # name: (model, firmware, controller, app)
    "x30-zoom": ("Studio X30", "4.7.2", "TC8", "zoom"),
    "x30-meet": ("Studio X30", "4.7.2", "TC8", "meet"),
    "x30-poly": ("Studio X30", "4.7.2", "TC8", "poly"),
    "x32-zoom": ("Studio X32", "5.1.0", "TC10", "zoom"),
    "x32-meet": ("Studio X32", "4.7.2", "TC10", "meet"),
    "x32-device": ("Studio X32", "5.1.0", "TC10", "device"),
}
APP_NAMES = {"zoom": "Zoom Rooms", "meet": "Google Meet", "poly": "Poly Video", "device": "Device Mode"}
PARTNER = {"zoom", "meet"}


@dataclass
class SimulatedDevice:
    profile: str
    port: int
    password: str = "simulated-admin"
    reboot_seconds: float = 8.0
    folder: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="vcc-sim-")))
    log: Callable[[str], None] = lambda line: None
    muted: bool = False
    volume: int = 40
    in_meeting: bool = False
    reboots: int = 0
    log_ins: int = 0
    failed_log_ins: int = 0
    refuse_mute: bool = False
    sessions: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.model, self.firmware, self.controller, self.app = PROFILES[self.profile]
        self.name = f"{self.model} {self.port}"
        self.modern = self.firmware.startswith("5.")
        self.cert, self.key = self.folder / f"{self.port}.crt", self.folder / f"{self.port}.key"
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        if not self.cert.exists():
            create_certificate(self.cert, self.key, ["127.0.0.1"], f"simulated-{self.port}")

    def replace_certificate(self) -> None:
        self.cert.unlink()
        self.key.unlink()
        create_certificate(self.cert, self.key, ["127.0.0.1"], f"simulated-{self.port}")

    def note(self, text: str) -> None:
        self.log(f"{time.strftime('%H:%M:%S')} [{self.name}] {text}")

    # --- running ------------------------------------------------------------------------------

    def start(self) -> SimulatedDevice:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self.wait_ready()
        return self

    def wait_ready(self) -> None:
        for _ in range(200):
            if self._server and self._server.started:
                return
            time.sleep(0.05)
        raise RuntimeError(f"The simulated device on port {self.port} did not start.")

    def stop(self) -> None:
        self._stop.set()
        self._halt()
        if self._thread:
            self._thread.join(10)

    def _halt(self) -> None:
        if self._server:
            self._server.should_exit = self._server.force_exit = True

    def _run(self) -> None:
        """A reboot really closes the port, drops every session and starts again."""
        while not self._stop.is_set():
            self._restart.clear()
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if sys.platform != "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self.port))
            self._server = uvicorn.Server(
                uvicorn.Config(
                    self.build(), log_level="error", access_log=False, ssl_certfile=str(self.cert),
                    ssl_keyfile=str(self.key), timeout_graceful_shutdown=1,
                )
            )
            asyncio.run(self._server.serve(sockets=[listener]))
            self._server = None
            listener.close()
            self.sessions.clear()
            if self._restart.is_set() and not self._stop.wait(self.reboot_seconds):
                self.note("started again after the reboot")

    # --- API ----------------------------------------------------------------------------------

    def build(self) -> Starlette:
        def api(path: str, handler, *methods: str, modern: bool = False) -> Route:
            async def guarded(request: Request) -> Response:
                if modern and not self.modern:
                    return Response(status_code=404)
                token = self.sessions.get(request.cookies.get("session_id", ""))
                if token is None:
                    return Response(status_code=401)
                if request.method != "GET" and request.headers.get("x-xsrf-token") != token:
                    self.note(f"{request.method} {request.url.path} refused: no X-XSRF-TOKEN")
                    return Response(status_code=403)
                body = await request.body()
                if request.method != "GET":
                    shown = "(hidden)" if "password" in path else body.decode("utf-8", "replace")
                    self.note(f"{request.method} {request.url.path} {shown}".rstrip())
                return handler(request.method, json.loads(body) if body else None)

            return Route(path, guarded, methods=list(methods))

        return Starlette(
            routes=[
                Route("/", self.web_page),
                Route("/app.js", self.script),
                Route("/style.css", self.style),
                WebSocketRoute("/live", self.live),
                Route("/rest/session", self.session, methods=["POST", "DELETE"]),
                api("/rest/system/status", self.system_status, "GET"),
                api("/rest/system", self.system, "GET", modern=True),
                api("/rest/system/mode", lambda *_: JSONResponse({"app": APP_NAMES[self.app]}), "GET", modern=True),
                api("/rest/system/apps/state", self.apps, "GET", modern=True),
                api("/rest/system/reboot", self.reboot, "POST"),
                api("/rest/audio", lambda *_: JSONResponse(
                    {"muteLocked": False, "muted": self.muted, "numOfMicsConnected": 1, "volume": self.volume}
                ), "GET"),
                api("/rest/audio/muted", self.audio_muted, "GET", "POST"),
                api("/rest/audio/volume", self.audio_volume, "GET", "POST"),
                api("/rest/conferences", lambda *_: JSONResponse([]), "GET"),
                api("/rest/devicemanagement/devices", self.devices, "POST", modern=True),
                api("/rest/current/devicemanagement/devices", self.devices, "POST"),
                api("/rest/security/password/ADMIN/default", lambda *_: JSONResponse(False), "GET", modern=True),
                api("/rest/security/password/ADMIN", self.change_password, "POST", modern=True),
            ]
        )

    async def session(self, request: Request) -> Response:
        if request.method == "DELETE":
            self.sessions.pop(request.cookies.get("session_id", ""), None)
            return Response(status_code=204)
        body = await request.json()
        if body.get("user") != "admin" or body.get("password") != self.password:
            self.failed_log_ins += 1
            self.note("sign-in refused")
            return JSONResponse({"success": False, "loginStatus": {"loginResult": "INVALID_CREDENTIALS"}}, 401)
        self.log_ins += 1
        self.note("sign-in accepted")
        session, token = secrets.token_hex(16), secrets.token_hex(16)
        self.sessions[session] = token
        response = JSONResponse({"success": True, "loginStatus": {"loginResult": "NORMAL"}})
        response.set_cookie("session_id", session, secure=True, httponly=True)
        response.set_cookie("XSRF-TOKEN", token, secure=True)
        return response

    def system_status(self, *_) -> Response:
        return JSONResponse(
            [{"name": f"system.status.{name}", "stateList": ["up"]} for name in ("ipnetwork", "microphones")]
        )

    def system(self, *_) -> Response:
        return JSONResponse({
            "systemName": self.name, "model": self.model, "softwareVersion": self.firmware,
            "serialNumber": f"SIM{self.port}", "state": "READY",
        })

    def apps(self, *_) -> Response:
        return JSONResponse([{"appName": APP_NAMES[self.app], "inMeeting": self.in_meeting, "inPhoneCall": False}])

    def devices(self, *_) -> Response:
        return JSONResponse([{
            "productName": self.controller, "deviceState": "CONNECTED", "ip": "192.0.2.10",
            "serialNumber": f"SIMTC{self.port}", "softwareVersion": "7.1.0" if self.modern else "6.7.2",
        }])

    def reboot(self, _method, body) -> Response:
        if not isinstance(body, dict) or body.get("action") != "reboot":
            return Response(status_code=400)
        self.reboots += 1
        self.note(f"REBOOTING (reboot number {self.reboots})")
        self._restart.set()
        threading.Timer(0.3, self._halt).start()
        return JSONResponse({"result": True})

    def audio_muted(self, method, body) -> Response:
        if method == "GET":
            return JSONResponse(self.muted)
        if not self.refuse_mute:
            self.muted = bool(body)
            self.note(f"microphones are now {'MUTED' if self.muted else 'UNMUTED'}")
        return Response(status_code=204)

    def audio_volume(self, method, body) -> Response:
        if self.app in PARTNER:
            return JSONResponse({"reason": "Active provider is a 3rd party provider"}, 400)
        if method == "POST":
            self.volume = int(body)
            return Response(status_code=204)
        return JSONResponse(self.volume)

    def change_password(self, _method, body) -> Response:
        if body.get("oldPassword") != self.password:
            return JSONResponse({"success": False, "reason": "Old password is wrong"})
        self.password = body["newPassword"]
        self.sessions.clear()
        self.note("admin password changed")
        return JSONResponse({"success": True, "reason": ""})

    # --- web page -----------------------------------------------------------------------------

    async def web_page(self, request: Request) -> Response:
        signed_in = request.cookies.get("session_id", "") in self.sessions
        self.note(f"web page opened, {'signed in' if signed_in else 'NOT signed in'}")
        body = DASHBOARD if signed_in else LOGIN
        # Real devices may use full addresses in their pages, so the test page does too.
        origin = f"https://127.0.0.1:{self.port}"
        html = PAGE.replace("{body}", body)
        for key, value in {
            "origin": origin, "model": self.model, "firmware": self.firmware, "app": APP_NAMES[self.app],
            "controller": self.controller,
        }.items():
            html = html.replace("{" + key + "}", value)
        return HTMLResponse(html, headers={"Strict-Transport-Security": "max-age=600"})

    async def script(self, _request) -> Response:
        return Response(SCRIPT, media_type="application/javascript")

    async def style(self, _request) -> Response:
        return Response(STYLE, media_type="text/css")

    async def live(self, socket: WebSocket) -> None:
        if socket.cookies.get("session_id", "") not in self.sessions:
            await socket.close(1008)
            return
        await socket.accept()
        with contextlib.suppress(Exception):
            while True:
                await socket.send_json({"muted": self.muted, "time": time.strftime("%H:%M:%S")})
                await asyncio.sleep(1)


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><title>Simulated {model}</title>
<link rel="stylesheet" href="{origin}/style.css">
<header><b>SIMULATED DEVICE</b> &nbsp; {model} test page, not HP software</header><main>{body}</main>
<script src="{origin}/app.js"></script></html>"""
LOGIN = """<h1>Sign in</h1><form id="login"><label>Username <input name="user" autocomplete="off"></label>
<label>Password <input name="password" type="password"></label><button>Sign in</button>
<p id="error"></p></form>"""
DASHBOARD = """<h1>{model} settings</h1><p id="who">Signed in as <b>admin</b></p>
<table><tr><th>Software<td>{firmware}<tr><th>Meeting app<td>{app}<tr><th>Touch controller<td>{controller}
<tr><th>Microphones<td id="mic">...<tr><th>Live connection<td id="clock">connecting</table>
<button id="mute">Mute or unmute</button>"""
STYLE = """body{margin:0;font:16px system-ui,sans-serif;color:#1b2733;background:#eef1f4}
header{background:#7a3e00;color:#fff;padding:.7rem 1.5rem}main{max-width:40rem;margin:2rem auto;background:#fff;
padding:1.5rem 2rem;border-radius:8px}th{text-align:left;padding:.4rem 2rem .4rem 0;font-weight:500}
label{display:block;margin:.6rem 0}button{margin-top:1rem;padding:.5rem 1rem;font:inherit}"""
SCRIPT = """
const login = document.getElementById('login');
if (login) login.addEventListener('submit', async event => {
  event.preventDefault();
  const reply = await fetch('/rest/session', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(Object.fromEntries(new FormData(login)))});
  if (reply.ok) location.reload(); else document.getElementById('error').textContent = 'Wrong login';
});
const mute = document.getElementById('mute');
if (mute) {
  const mic = document.getElementById('mic');
  const socket = new WebSocket(location.origin.replace('http', 'ws') + '/live');
  socket.onmessage = event => {
    const data = JSON.parse(event.data);
    mic.textContent = data.muted ? 'Muted' : 'On';
    document.getElementById('clock').textContent = 'live at ' + data.time;
  };
  mute.addEventListener('click', () => {
    const cookie = document.cookie.match(/XSRF-TOKEN=([^;]+)/);
    fetch('/rest/audio/muted', {method: 'POST', body: JSON.stringify(mic.textContent !== 'Muted'),
      headers: {'Content-Type': 'application/json', ...(cookie ? {'X-XSRF-TOKEN': cookie[1]} : {})}});
  });
}
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Run simulated Poly devices on this computer.")
    parser.add_argument("--profiles", default="x30-zoom,x30-meet,x32-zoom,x32-meet",
                        help=f"comma-separated, from: {', '.join(PROFILES)}")
    parser.add_argument("--port", type=int, default=9441, help="port of the first device; the next use the next")
    parser.add_argument("--password", default="simulated-admin")
    parser.add_argument("--reboot-seconds", type=float, default=8)
    options = parser.parse_args()
    names = [name.strip() for name in options.profiles.split(",") if name.strip()]
    if unknown := [name for name in names if name not in PROFILES]:
        parser.error(f"unknown profile: {', '.join(unknown)}")

    def log(line: str) -> None:
        print(line, flush=True)

    devices = [
        SimulatedDevice(name, options.port + index, options.password, options.reboot_seconds, log=log)
        for index, name in enumerate(names)
    ]
    for device in devices:
        device.start()
        log(f"{device.name}: https://127.0.0.1:{device.port}  VideoOS {device.firmware}, {APP_NAMES[device.app]}")
    log(f"Simulated devices are ready. Login: admin / {options.password}. Stop with Ctrl+C.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        for device in devices:
            device.stop()


if __name__ == "__main__":
    main()
