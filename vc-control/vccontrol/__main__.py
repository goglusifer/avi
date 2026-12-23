"""Start the app. The first start also creates the encryption key and the first admin."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import webbrowser

import httpx
import uvicorn

from .config import Settings
from .crypto import create_key, hash_password
from .db import Database
from .tls import certificate_expires_soon, create_certificate, local_names
from .web import MIN_PASSWORD, create_app


def ask_password() -> str:
    if password := os.environ.pop("VCC_ADMIN_PASSWORD", ""):
        if len(password) < MIN_PASSWORD:
            sys.exit(f"VCC_ADMIN_PASSWORD must have at least {MIN_PASSWORD} characters.")
        return password
    if not sys.stdin.isatty():
        sys.exit("No admin exists yet. Start the app once in a terminal, or set VCC_ADMIN_PASSWORD.")
    while True:
        password = getpass.getpass(f"Choose a password, at least {MIN_PASSWORD} characters (typing stays hidden): ")
        if len(password) < MIN_PASSWORD:
            print("Too short. Try again.")
        elif password != getpass.getpass("Type it again: "):
            print("The two passwords are not the same. Try again.")
        else:
            return password


def prepare(settings: Settings, reset_admin: bool = False) -> None:
    has_key = settings.key_file.exists()
    db = Database(settings.db_file)
    try:
        if not has_key:
            if db.one("SELECT 1 FROM devices WHERE secret IS NOT NULL"):
                sys.exit(
                    f"The key file {settings.key_file} is missing, so the saved device passwords cannot be read."
                    " Restore it from your backup."
                )
            create_key(settings.key_file)
        first = db.one("SELECT 1 FROM users WHERE role = 'admin' AND disabled = 0") is None
        if first or reset_admin:
            print("Create the first admin login for VC Control." if first else "Reset an admin login.")
            asks = sys.stdin.isatty() and "VCC_ADMIN_PASSWORD" not in os.environ
            name = os.environ.get("VCC_ADMIN_USER") or (asks and input("Username [admin]: ").strip()) or "admin"
            db.run(
                "INSERT INTO users (username, role, password_hash) VALUES (?, 'admin', ?) ON CONFLICT (username)"
                " DO UPDATE SET role = 'admin', disabled = 0, password_hash = excluded.password_hash",
                name, hash_password(ask_password()),
            )
            db.run("DELETE FROM sessions")
            db.audit("(this computer)", "", "admin_reset" if reset_admin else "setup", name)
    finally:
        db.close()


def prepare_certificate(settings: Settings) -> None:
    if settings.cert_file != settings.data_dir / "app-cert.pem":
        return  # The person who runs the app supplies this certificate.
    if settings.cert_file.exists() and not certificate_expires_soon(settings.cert_file):
        return
    settings.cert_file.unlink(missing_ok=True)
    settings.cert_key_file.unlink(missing_ok=True)
    create_certificate(settings.cert_file, settings.cert_key_file, local_names(), "VC Control")


def running_scheme(settings: Settings) -> str:
    """How to reach a copy of this app that already runs, or an empty string."""
    for scheme in ("http", "https"):
        try:
            # Only asks this computer whether the port is this app, so the certificate is not checked.
            reply = httpx.get(f"{scheme}://127.0.0.1:{settings.port}/health", verify=False, timeout=3,
                              trust_env=False)
            if reply.text == "vccontrol":
                return scheme
        except httpx.HTTPError:
            pass
    return ""


def open_sockets(settings: Settings) -> list[socket.socket]:
    sockets = []
    for port in (settings.port, *settings.portal_ports):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # On Windows this option would let another program take over the port.
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((settings.bind, port))
        except OSError:
            sys.exit(f"Port {port} is in use by another program. Set VCC_PORT or VCC_PORTAL_PORTS (see README).")
        sockets.append(listener)
    return sockets


def open_browser(url: str) -> None:
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", url], check=False)
    else:
        webbrowser.open(url)


def serve(settings: Settings, browser: bool) -> None:
    if running := running_scheme(settings):
        url = f"{running}://127.0.0.1:{settings.port}"
        print(f"VC Control is already running: {url}")
        if running != settings.scheme:
            print("To change who can open it, stop it first. Then start it again.")
        if browser:
            open_browser(url)
        return
    url = f"{settings.scheme}://127.0.0.1:{settings.port}"
    prepare(settings)
    sockets = open_sockets(settings)
    options = {}
    if settings.lan:
        prepare_certificate(settings)
        options = {"ssl_certfile": str(settings.cert_file), "ssl_keyfile": str(settings.cert_key_file)}
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="warning", access_log=False, server_header=False, proxy_headers=False,
            timeout_graceful_shutdown=3, **options,
        )
    )

    def stop(*_) -> None:
        server.should_exit = True

    app.state.stop = stop
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, stop)  # Sent when the terminal window closes.
    print(f"\nVC Control is running: {url}")
    if settings.lan:
        for name in local_names():
            print(f"  From other computers: https://{name}:{settings.port}")
    else:
        print("Only this computer can open it.")
    print(f"Data folder: {settings.data_dir.resolve()}")
    print("To stop it, click Stop VC Control in the page, or close this window.\n", flush=True)
    if browser:
        threading.Timer(1.5, open_browser, (url,)).start()
    try:
        server.run(sockets=sockets)
    except KeyboardInterrupt:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(prog="vccontrol", description="Manage meeting-room video devices.")
    parser.add_argument("--lan", action="store_true", help="let other computers on the network open it (HTTPS)")
    parser.add_argument("--open", action="store_true", help="open the web browser")
    parser.add_argument("--reset-admin", action="store_true", help="set a new admin password and exit")
    options = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except ValueError as error:
        sys.exit(f"Wrong setting: {error}")
    settings.lan = settings.lan or options.lan
    if options.reset_admin:
        prepare(settings, reset_admin=True)
        print("Done.")
    else:
        serve(settings, options.open)


if __name__ == "__main__":
    main()
