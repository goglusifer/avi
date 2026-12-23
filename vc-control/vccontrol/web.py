"""The app's own pages: sign-in, devices, groups, users and audit log."""

from __future__ import annotations

import asyncio
import csv
import io
import re
import secrets
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates
from starlette.types import Receive, Scope, Send

from .adapters import ADAPTERS, PLATFORMS, DeviceError
from .config import Settings
from .crypto import Vault, hash_password, token_hash, verify_password
from .db import Database
from .manager import STATE_LABELS, Job, Manager, Outcome
from .portal import ENTER, PortalGateway
from .tls import read_fingerprint

HERE = Path(__file__).parent
COOKIE = "vccontrol_session"
RANK = {"viewer": 0, "operator": 1, "admin": 2}
MIN_PASSWORD = 10
MAX_CSV_BYTES = 1_000_000
MAX_CSV_ROWS = 500
CSV_COLUMNS = ("name", "ip", "type", "username", "password", "port", "room", "app", "groups")
BULK_ACTIONS = {"mute": "Mute", "unmute": "Unmute", "volume": "Set volume", "reboot": "Reboot"}
HOST_HEADER = re.compile(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\]")


@dataclass
class User:
    id: int
    username: str
    role: str
    csrf: str
    session: str
    source: str

    def can(self, role: str) -> bool:
        return RANK[self.role] >= RANK[role]


@dataclass
class ImportRow:
    line: int
    values: dict[str, str]
    error: str = ""


@dataclass
class ImportPlan:
    user_id: int
    created: float
    rows: list[ImportRow]


@dataclass
class PendingDevice:
    """A tested device waiting for the Admin to confirm. Keeps its password out of the page."""

    user_id: int
    created: float
    name: str
    room: str
    groups: list[str]
    connection: dict
    fingerprint: str | None


@dataclass
class State:
    settings: Settings
    db: Database
    vault: Vault
    manager: Manager
    gateway: PortalGateway
    templates: Jinja2Templates
    flashes: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    failures: dict[str, deque[float]] = field(default_factory=dict)
    imports: dict[str, ImportPlan] = field(default_factory=dict)
    pending: dict[str, PendingDevice] = field(default_factory=dict)
    stop: Callable[[], None] | None = None


# --- helpers ------------------------------------------------------------------------------------


def ago(moment: float | None) -> str:
    if not moment:
        return "never"
    seconds = max(0, int(time.time() - moment))
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {name}{'s' if count != 1 else ''} ago"
    return "just now"


def host_name(request: Request) -> str:
    match = HOST_HEADER.match(request.headers.get("host", ""))
    return match.group(0) if match else "127.0.0.1"


def current_user(request: Request) -> User | None:
    state: State = request.app.state.vcc
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    now = time.time()
    row = state.db.one(
        "SELECT s.*, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.token_hash = ? AND u.disabled = 0",
        token_hash(token),
    )
    if row is None:
        return None
    if (
        now - row["created"] > state.settings.session_max_seconds
        or now - row["last_seen"] > state.settings.session_idle_seconds
    ):
        state.db.run("DELETE FROM sessions WHERE token_hash = ?", row["token_hash"])
        return None
    # The status refresh runs on its own and must not keep an unattended session alive.
    if now - row["last_seen"] > 30 and not request.url.path.startswith("/api/"):
        state.db.run("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", now, row["token_hash"])
    source = request.client.host if request.client else ""
    return User(row["user_id"], row["username"], row["role"], row["csrf"], row["token_hash"], source)


def requires(role: str):
    """Check sign-in, role and, for changes, that the request came from this app's own page."""

    def decorate(handler):
        @wraps(handler)
        async def wrapped(request: Request) -> Response:
            user = current_user(request)
            if user is None:
                if request.url.path.startswith("/api/"):
                    return JSONResponse({"error": "signed out"}, 401)
                return RedirectResponse("/login", 303)
            request.state.user = user
            if not user.can(role):
                return page(request, "message.html", 403, title="Not allowed",
                            text=f"Your role is {user.role}. This needs the {role} role.")
            if request.method == "POST":
                form = await request.form(max_files=1, max_fields=2000)
                sent = str(form.get("csrf", ""))
                if not own_origin(request) or not secrets.compare_digest(sent.encode(), user.csrf.encode()):
                    return page(request, "message.html", 403, title="Request refused",
                                text="This page was out of date. Go back, reload it and try again.")
            return await handler(request)

        return wrapped

    return decorate


def own_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    return origin is None or origin == f"{request.url.scheme}://{request.headers.get('host', '')}"


def page(request: Request, name: str, code: int = 200, **values) -> Response:
    state: State = request.app.state.vcc
    user: User | None = getattr(request.state, "user", None)
    values.update(
        user=user,
        flashes=state.flashes.pop(user.session, []) if user else [],
        ago=ago,
        adapters=ADAPTERS,
        platforms=PLATFORMS,
        labels=STATE_LABELS,
        min_password=MIN_PASSWORD,
        can_stop=bool(user and user.can("admin") and state.stop),
    )
    response = state.templates.TemplateResponse(request, name, values, status_code=code)
    # Opening a device page posts to this app, which then redirects the new tab to a portal port.
    host = host_name(request)
    portals = " ".join(f"{state.settings.scheme}://{host}:{port}" for port in state.settings.portal_ports)
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self' {portals}"
    )
    return response


def flash(request: Request, message: str, kind: str = "ok") -> None:
    state: State = request.app.state.vcc
    state.flashes.setdefault(request.state.user.session, []).append((kind, message))


def audit(request: Request, action: str, target: str = "", result: str = "ok", detail: str = "") -> None:
    user: User = request.state.user
    request.app.state.vcc.db.audit(user.username, user.source, action, target, result, detail)


def find_device(request: Request) -> sqlite3.Row | None:
    return request.app.state.vcc.db.device(request.path_params["id"])


def not_found(request: Request) -> Response:
    return page(request, "message.html", 404, title="Not found", text="This item no longer exists.")


def drop_expired(items: dict) -> None:
    """These hold device passwords in memory, so they are not kept longer than needed."""
    for key in [key for key, item in items.items() if time.time() - item.created > 600]:
        del items[key]


def split_groups(text: str) -> list[str]:
    return [name.strip()[:60] for name in re.split(r"[,;]", text) if name.strip()]


def clean_connection(settings: Settings, values: dict[str, str]) -> dict:
    """Check the fields that decide where the app connects. Raises ValueError with a clear message."""
    kind = values.get("kind", "").strip()
    if kind not in ADAPTERS:
        raise ValueError(f"Unknown device type. Use one of: {', '.join(ADAPTERS)}.")
    adapter = ADAPTERS[kind]
    scheme = values.get("scheme", "").strip() or adapter.default_scheme
    if scheme not in ("https", "http", "none"):
        raise ValueError("The web page setting must be https, http or none.")
    if adapter.needs_login and scheme != "https":
        raise ValueError("This device type needs https, because the app sends it a password.")
    port_text = values.get("port", "").strip() or str(adapter.default_port)
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ValueError("The port must be a number from 1 to 65535.")
    platform = values.get("platform", "").strip().lower()
    if platform and platform not in PLATFORMS:
        raise ValueError(f"Unknown meeting app. Use one of: {', '.join(PLATFORMS)}.")
    result = {
        "kind": kind,
        "scheme": scheme,
        "host": settings.check_address(values.get("host", "")),
        "port": int(port_text),
        "platform": platform,
        "username": values.get("username", "").strip() if adapter.needs_login else "",
        "password": values.get("password", "") if adapter.needs_login else "",
    }
    if adapter.needs_login and not (result["username"] and result["password"]):
        raise ValueError("Enter the device's admin username and password.")
    return result


def save_device(state: State, name: str, room: str, connection: dict, fingerprint: str | None,
                groups: list[str]) -> int:
    values = {key: connection[key] for key in ("kind", "scheme", "host", "port", "platform", "username")}
    device_id = state.db.run(
        "INSERT INTO devices (name, room, kind, scheme, host, port, platform, username, fingerprint)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        name[:100], room[:100], *values.values(), fingerprint,
    )
    if connection["password"]:
        state.db.update_device(device_id, secret=state.vault.encrypt(device_id, connection["password"]))
    state.db.set_device_groups(device_id, groups)
    return device_id


# --- sign-in ------------------------------------------------------------------------------------


def too_many_failures(state: State, source: str) -> bool:
    recent = state.failures.setdefault(source, deque(maxlen=20))
    while recent and time.time() - recent[0] > 300:
        recent.popleft()
    if len(state.failures) > 1000:
        state.failures = {key: value for key, value in state.failures.items() if value}
    return len(recent) >= 5


async def login(request: Request) -> Response:
    state: State = request.app.state.vcc
    if request.method == "GET":
        return RedirectResponse("/", 303) if current_user(request) else page(request, "login.html", error="")
    source = request.client.host if request.client else ""
    if not own_origin(request):
        return page(request, "login.html", 403, error="Reload this page and try again.")
    if too_many_failures(state, source):
        return page(request, "login.html", 429, error="Too many attempts. Wait five minutes, then try again.")
    form = await request.form()
    username = str(form.get("username", "")).strip()[:100]
    row = state.db.one("SELECT * FROM users WHERE username = ? AND disabled = 0", username)
    # Checking a dummy hash keeps the reply time the same for names that do not exist.
    stored = row["password_hash"] if row else DUMMY_HASH
    valid = await asyncio.to_thread(verify_password, str(form.get("password", "")), stored)
    if row is None or not valid:
        state.failures[source].append(time.time())
        state.db.audit(username, source, "sign_in", result="failed")
        return page(request, "login.html", 401, error="Wrong username or password.")
    state.failures.pop(source, None)
    token = secrets.token_urlsafe(32)
    now = time.time()
    state.db.run("DELETE FROM sessions WHERE created < ?", now - state.settings.session_max_seconds)
    state.db.run(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        token_hash(token), row["id"], secrets.token_urlsafe(32), now, now,
    )
    state.db.audit(row["username"], source, "sign_in")
    response = RedirectResponse("/", 303)
    response.set_cookie(COOKIE, token, httponly=True, secure=state.settings.lan, samesite="strict")
    return response


DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


@requires("viewer")
async def logout(request: Request) -> Response:
    state: State = request.app.state.vcc
    user: User = request.state.user
    state.db.run("DELETE FROM sessions WHERE token_hash = ?", user.session)
    await state.gateway.close_where("signed out of the app", app_session=user.session)
    audit(request, "sign_out")
    response = RedirectResponse("/login", 303)
    response.delete_cookie(COOKIE)
    return response


# --- devices ------------------------------------------------------------------------------------


@requires("viewer")
async def home(request: Request) -> Response:
    state: State = request.app.state.vcc
    group = request.query_params.get("group", "")
    group_id = int(group) if group.isdigit() else None
    rows = state.db.devices(group_id)
    return page(
        request, "devices.html", devices=rows, groups=state.db.groups(), group_id=group_id,
        memberships=state.db.groups_by_device(), live={row["id"]: summary(state, row) for row in rows},
        bulk_actions=BULK_ACTIONS,
    )


def summary(state: State, row: sqlite3.Row) -> dict:
    live = state.manager.state(row["id"])
    shown = state.manager.shown_state(row["id"])
    status = live.status if shown not in ("checking", "restarting") else None
    platform = (status.platform if status else "") or row["platform"]
    return {
        "id": row["id"],
        "state": shown,
        "label": STATE_LABELS[shown],
        "message": live.message if shown == live.state else "",
        "muted": status.muted if status else None,
        "volume": status.volume if status else None,
        "in_call": status.in_call if status else None,
        "app": PLATFORMS[platform].label if platform else "",
        "seen": ago(row["last_seen"]),
        "checked": ago(live.checked),
    }


@requires("viewer")
async def api_devices(request: Request) -> Response:
    state: State = request.app.state.vcc
    return JSONResponse([summary(state, row) for row in state.db.devices()])


@requires("admin")
async def device_new(request: Request) -> Response:
    """Two steps: test the connection, then save what was tested."""
    state: State = request.app.state.vcc
    groups = state.db.groups()
    if request.method == "GET":
        kind = request.query_params.get("kind", "poly")
        kind = kind if kind in ADAPTERS else "poly"
        return page(request, "device_new.html", values={"kind": kind}, error="", trial=None, groups=groups)
    form = await request.form()
    drop_expired(state.pending)
    if token := str(form.get("pending", "")):
        return await save_pending(request, state, state.pending.pop(token, None))
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    name = values.get("name", "").strip()
    target = name
    try:
        connection = clean_connection(state.settings, values)
        target = f"{name} ({connection['host']}:{connection['port']})"
        if not name:
            raise ValueError("Enter a name for this device.")
        if state.db.one("SELECT 1 FROM devices WHERE host = ? AND port = ?", connection["host"],
                        connection["port"]):
            raise ValueError("A device with this IP address and port is already in the list.")
        trial = await state.manager.test(**connection)
    except (ValueError, DeviceError) as error:
        if isinstance(error, DeviceError):
            audit(request, "device_test", target, "failed", str(error))
        shown = {key: value for key, value in values.items() if key not in ("csrf", "password")}
        return page(request, "device_new.html", 400, values=shown, error=str(error), trial=None, groups=groups)
    audit(request, "device_test", target)
    token = secrets.token_urlsafe(16)
    state.pending[token] = PendingDevice(
        request.state.user.id, time.time(), name, values.get("room", "").strip(),
        split_groups(values.get("groups", "")), connection, trial.fingerprint,
    )
    return page(request, "device_confirm.html", pending=state.pending[token], token=token, trial=trial)


async def save_pending(request: Request, state: State, pending: PendingDevice | None) -> Response:
    if pending is None or pending.user_id != request.state.user.id:
        flash(request, "This test result has expired. Enter the device again.", "error")
        return RedirectResponse("/devices/new", 303)
    try:
        device_id = save_device(state, pending.name, pending.room, pending.connection, pending.fingerprint,
                                pending.groups)
    except sqlite3.IntegrityError:
        flash(request, "A device with this IP address and port is already in the list.", "error")
        return RedirectResponse("/", 303)
    audit(request, "device_add", f"{pending.name} ({pending.connection['host']}:{pending.connection['port']})")
    await state.manager.refresh(device_id, full=True)
    flash(request, f"{pending.name} was added.")
    return RedirectResponse(f"/devices/{device_id}", 303)


@requires("viewer")
async def device_page(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    state: State = request.app.state.vcc
    live = state.manager.state(row["id"])
    if live.checked is None:
        live = await state.manager.refresh(row["id"], full=True)
        row = find_device(request)
    overview = summary(state, row)
    platform = PLATFORMS.get((live.status.platform if live.status else "") or row["platform"])
    adapter = ADAPTERS[row["kind"]]
    return page(
        request, "device.html", device=row, live=live, overview=overview, adapter=adapter, platform=platform,
        status=live.status if overview["state"] in ("online", "reachable") else None,
        groups=state.db.groups_by_device().get(row["id"], []),
        direct_url="" if row["scheme"] == "none" else state.manager.target(row).origin + "/",
        portals=[p for p in state.gateway.open.values() if p.device_id == row["id"]],
    )


@requires("operator")
async def device_retry(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    await request.app.state.vcc.manager.retry(row["id"])
    return RedirectResponse(f"/devices/{row['id']}", 303)


@requires("operator")
async def device_action(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    form = await request.form()
    action = str(form.get("action", ""))
    back = RedirectResponse(f"/devices/{row['id']}", 303)
    try:
        value = read_action(action, str(form.get("value", "")), single=True)
    except ValueError as error:
        flash(request, str(error), "error")
        return back
    detail = f"volume {value}" if action == "volume" else ""
    try:
        message = await request.app.state.vcc.manager.act(row["id"], action, value)
    except DeviceError as error:
        audit(request, action, row["name"], "failed", str(error))
        flash(request, str(error), "error")
    else:
        audit(request, action, row["name"], "ok", detail or message)
        flash(request, message)
    return back


def read_action(action: str, value: str, single: bool = False) -> int | None:
    if action not in BULK_ACTIONS and not (single and action == "reboot_paired"):
        raise ValueError("Choose an action.")
    if action != "volume":
        return None
    if not value.isdigit() or int(value) > 100:
        raise ValueError("The volume must be a number from 0 to 100.")
    return int(value)


@requires("operator")
async def bulk(request: Request) -> Response:
    state: State = request.app.state.vcc
    form = await request.form()
    action = str(form.get("action", ""))
    group = str(form.get("group", ""))
    if form.get("scope") == "group" and group.isdigit():
        rows = state.db.devices(int(group))
    else:
        chosen = {str(item) for item in form.getlist("device")}
        rows = [row for row in state.db.devices() if str(row["id"]) in chosen]
    try:
        value = read_action(action, str(form.get("value", "")))
        if not rows:
            raise ValueError("Select at least one device.")
    except ValueError as error:
        flash(request, str(error), "error")
        return RedirectResponse(f"/?group={group}" if group.isdigit() else "/", 303)
    title = BULK_ACTIONS[action] + (f" to {value}" if action == "volume" else "")
    if action == "reboot" and form.get("confirmed") != "yes":
        return page(request, "confirm_bulk.html", title=title, action=action, devices=rows, group=group)
    user: User = request.state.user

    def record(outcome: Outcome) -> None:
        state.db.audit(user.username, user.source, f"bulk_{action}", outcome.device, outcome.result,
                       outcome.message)

    job_id = state.manager.start_job(title, user.id, [row["id"] for row in rows], action, value, record)
    return RedirectResponse(f"/jobs/{job_id}", 303)


@requires("operator")
async def job_page(request: Request) -> Response:
    job: Job | None = request.app.state.vcc.manager.jobs.get(request.path_params["id"])
    if job is None or job.user_id != request.state.user.id:
        return not_found(request)
    return page(request, "job.html", job=job)


@requires("admin")
async def device_edit(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    state: State = request.app.state.vcc
    groups = state.db.groups_by_device().get(row["id"], [])
    if request.method == "GET":
        return page(request, "device_edit.html", device=row, groups=groups, all_groups=state.db.groups(),
                    adapter=ADAPTERS[row["kind"]])
    form = await request.form()
    back = RedirectResponse(f"/devices/{row['id']}", 303)
    if form.get("part") == "details":
        name = str(form.get("name", "")).strip()[:100] or row["name"]
        platform = str(form.get("platform", ""))
        state.db.update_device(row["id"], name=name, room=str(form.get("room", "")).strip()[:100],
                               platform=platform if platform in PLATFORMS else "")
        state.db.set_device_groups(row["id"], split_groups(str(form.get("groups", ""))))
        audit(request, "device_edit", name)
        if platform != row["platform"]:
            await state.manager.retry(row["id"])
        flash(request, "Saved.")
        return back
    # The password must be typed again, so an address change cannot send the stored one elsewhere.
    values = {key: str(form.get(key, "")) for key in ("host", "port", "username", "password")}
    values |= {"kind": row["kind"], "scheme": row["scheme"], "platform": row["platform"]}
    try:
        connection = clean_connection(state.settings, values)
        moved = (connection["host"], connection["port"]) != (row["host"], row["port"])
        trial = await state.manager.test(**connection, fingerprint=None if moved else row["fingerprint"])
        state.db.update_device(
            row["id"], host=connection["host"], port=connection["port"], username=connection["username"],
            fingerprint=trial.fingerprint, pending_secret=None,
            secret=state.vault.encrypt(row["id"], connection["password"]) if connection["password"] else None,
        )
    except (ValueError, DeviceError) as error:
        flash(request, f"Not changed. {error}", "error")
        return RedirectResponse(f"/devices/{row['id']}/edit", 303)
    except sqlite3.IntegrityError:
        flash(request, "Not changed. Another device already uses this address and port.", "error")
        return RedirectResponse(f"/devices/{row['id']}/edit", 303)
    await state.gateway.close_where("connection changed", device_id=row["id"])
    audit(request, "device_connection", row["name"], detail=f"{connection['host']}:{connection['port']}")
    await state.manager.retry(row["id"])
    flash(request, "Connection tested and saved.")
    return back


@requires("admin")
async def device_delete(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    state: State = request.app.state.vcc
    await state.gateway.close_where("device removed", device_id=row["id"])
    await state.manager.forget(row["id"])
    state.db.run("DELETE FROM devices WHERE id = ?", row["id"])
    audit(request, "device_delete", row["name"])
    flash(request, f"{row['name']} was removed.")
    return RedirectResponse("/", 303)


@requires("admin")
async def device_trust(request: Request) -> Response:
    """Approve a changed certificate. The new one is shown first and must still be the one presented."""
    row = find_device(request)
    if row is None or not ADAPTERS[row["kind"]].needs_login:
        return not_found(request)
    state: State = request.app.state.vcc
    try:
        presented = await read_fingerprint(row["host"], row["port"])
    except (OSError, TimeoutError):
        flash(request, "The device does not answer, so its certificate cannot be read.", "error")
        return RedirectResponse(f"/devices/{row['id']}", 303)
    form = await request.form()
    if form.get("fingerprint") != presented:
        return page(request, "trust.html", device=row, presented=presented)
    state.db.update_device(row["id"], fingerprint=presented)
    audit(request, "certificate_approve", row["name"], detail=presented)
    await state.manager.retry(row["id"])
    flash(request, "New certificate approved.")
    return RedirectResponse(f"/devices/{row['id']}", 303)


@requires("admin")
async def device_password(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    state: State = request.app.state.vcc
    form = await request.form()
    back = RedirectResponse(f"/devices/{row['id']}", 303)
    try:
        if form.get("step") == "check":
            action, message = "password_check", await state.manager.resolve_password(row["id"])
        else:
            action = "password_change"
            new = str(form.get("new", ""))
            if len(new) < 8:
                raise ValueError("The new device password must have at least 8 characters.")
            if new != str(form.get("repeat", "")):
                raise ValueError("The two passwords are not the same.")
            await state.gateway.close_where("password change", device_id=row["id"])
            message = await state.manager.change_password(row["id"], new)
    except ValueError as error:
        flash(request, str(error), "error")
        return back
    except DeviceError as error:
        audit(request, action, row["name"], "failed", str(error))
        flash(request, str(error), "error")
        return back
    audit(request, action, row["name"])
    flash(request, message)
    return back


@requires("admin")
async def portal_open(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    state: State = request.app.state.vcc
    user: User = request.state.user
    try:
        port, ticket = await state.gateway.start(
            row["id"], {"id": user.id, "username": user.username}, user.session, user.source
        )
    except DeviceError as error:
        audit(request, "portal_open", row["name"], "failed", str(error))
        return page(request, "message.html", 502, title="The device page could not be opened", text=str(error))
    audit(request, "portal_open", row["name"])
    return RedirectResponse(
        f"{state.settings.scheme}://{host_name(request)}:{port}{ENTER}?ticket={ticket}", 303
    )


@requires("admin")
async def portal_close(request: Request) -> Response:
    row = find_device(request)
    if row is None:
        return not_found(request)
    form = await request.form()
    try:
        port = int(str(form.get("port", "")))
    except ValueError:
        return not_found(request)
    await request.app.state.vcc.gateway.close_where("closed in the app", device_id=row["id"], port=port)
    flash(request, "Device page closed.")
    return RedirectResponse(f"/devices/{row['id']}", 303)


# --- CSV import ---------------------------------------------------------------------------------


def parse_csv(state: State, text: str) -> list[ImportRow]:
    reader = csv.DictReader(io.StringIO(text))
    header = [str(name or "").strip().lower() for name in (reader.fieldnames or [])]
    missing = {"name", "ip"} - set(header)
    if missing:
        raise ValueError(f"The first line must name the columns. Missing: {', '.join(sorted(missing))}.")
    if unknown := [name for name in header if name not in CSV_COLUMNS]:
        raise ValueError(f"Unknown column: {', '.join(unknown)}. Allowed: {', '.join(CSV_COLUMNS)}.")
    reader.fieldnames = header
    taken = {(row["host"], row["port"]) for row in state.db.devices()}
    rows: list[ImportRow] = []
    for raw in reader:
        if len(rows) >= MAX_CSV_ROWS:
            raise ValueError(f"The file has more than {MAX_CSV_ROWS} devices. Split it.")
        extra = raw.pop(None, None)
        values = {key: (value or "") if key == "password" else (value or "").strip() for key, value in raw.items()}
        if not any(values.values()):
            continue
        row = ImportRow(reader.line_num, values)
        try:
            if extra:
                raise ValueError("This line has more values than columns. Put quotes around commas.")
            if not values["name"]:
                raise ValueError("The name is empty.")
            connection = clean_connection(state.settings, csv_connection(values))
            place = (connection["host"], connection["port"])
            if place in taken:
                raise ValueError("This address is already in the list or in an earlier line.")
            taken.add(place)
        except ValueError as error:
            row.error = str(error)
        rows.append(row)
    if not rows:
        raise ValueError("The file has no devices.")
    return rows


def csv_connection(values: dict[str, str]) -> dict[str, str]:
    return {
        "kind": values.get("type") or "poly",
        "host": values.get("ip", ""),
        "port": values.get("port", ""),
        "platform": values.get("app", ""),
        "username": values.get("username", ""),
        "password": values.get("password", ""),
    }


@requires("admin")
async def import_page(request: Request) -> Response:
    state: State = request.app.state.vcc
    if request.method == "GET":
        return page(request, "import.html", error="", rows=None, columns=CSV_COLUMNS)
    form = await request.form()
    drop_expired(state.imports)
    if token := str(form.get("plan", "")):
        plan = state.imports.pop(token, None)
        if plan is None or plan.user_id != request.state.user.id:
            return page(request, "import.html", 400, rows=None, columns=CSV_COLUMNS,
                        error="This preview has expired. Upload the file again.")
        return await run_import(request, state, plan)
    upload = form.get("file")
    try:
        if not hasattr(upload, "read"):
            raise ValueError("Choose a CSV file.")
        data = await upload.read(MAX_CSV_BYTES + 1)
        if len(data) > MAX_CSV_BYTES:
            raise ValueError("The file is larger than 1 MB.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("Save the file as CSV UTF-8 and upload it again.") from None
        rows = parse_csv(state, text)
    except (ValueError, csv.Error) as error:
        return page(request, "import.html", 400, error=str(error), rows=None, columns=CSV_COLUMNS)
    token = secrets.token_urlsafe(16)
    state.imports[token] = ImportPlan(request.state.user.id, time.time(), rows)
    return page(request, "import.html", error="", rows=rows, plan=token, columns=CSV_COLUMNS)


async def run_import(request: Request, state: State, plan: ImportPlan) -> Response:
    limit = asyncio.Semaphore(5)

    async def add(row: ImportRow) -> tuple[ImportRow, str, str]:
        connection = clean_connection(state.settings, csv_connection(row.values))
        name = row.values["name"]
        try:
            async with limit:
                trial = await state.manager.test(**connection)
            device_id = save_device(state, name, row.values.get("room", ""), connection, trial.fingerprint,
                                    split_groups(row.values.get("groups", "")))
        except (DeviceError, sqlite3.IntegrityError) as error:
            message = str(error) if isinstance(error, DeviceError) else "This address is already in the list."
            audit(request, "device_import", name, "failed", message)
            return row, "failed", message
        audit(request, "device_import", name)
        state.manager.spawn(state.manager.refresh(device_id, True))
        return row, "ok", "Tested and added."

    results = await asyncio.gather(*(add(row) for row in plan.rows if not row.error))
    results += [(row, "skipped", row.error) for row in plan.rows if row.error]
    return page(request, "import_done.html", results=sorted(results, key=lambda item: item[0].line))


# --- groups, users, audit, account --------------------------------------------------------------


@requires("viewer")
async def groups_page(request: Request) -> Response:
    state: State = request.app.state.vcc
    if request.method == "POST":
        if not request.state.user.can("admin"):
            return page(request, "message.html", 403, title="Not allowed", text="This needs the admin role.")
        form = await request.form()
        group_id, name = str(form.get("id", "")), str(form.get("name", "")).strip()[:60]
        try:
            if form.get("action") == "delete" and group_id.isdigit():
                row = state.db.one("SELECT name FROM groups WHERE id = ?", int(group_id))
                state.db.run("DELETE FROM groups WHERE id = ?", int(group_id))
                audit(request, "group_delete", row["name"] if row else "")
            elif not name:
                flash(request, "Enter a group name.", "error")
            elif group_id.isdigit():
                state.db.run("UPDATE groups SET name = ? WHERE id = ?", name, int(group_id))
                audit(request, "group_rename", name)
            else:
                state.db.run("INSERT INTO groups (name) VALUES (?)", name)
                audit(request, "group_add", name)
        except sqlite3.IntegrityError:
            flash(request, "A group with this name already exists.", "error")
        return RedirectResponse("/groups", 303)
    return page(request, "groups.html", groups=state.db.groups())


@requires("admin")
async def users_page(request: Request) -> Response:
    state: State = request.app.state.vcc
    if request.method == "GET":
        return page(request, "users.html", users=state.db.all("SELECT * FROM users ORDER BY username"))
    form = await request.form()
    action, role = str(form.get("action", "")), str(form.get("role", ""))
    password = str(form.get("password", ""))
    back = RedirectResponse("/users", 303)
    if (action == "add" or password) and len(password) < MIN_PASSWORD:
        flash(request, f"The password must have at least {MIN_PASSWORD} characters.", "error")
        return back
    if role not in RANK:
        flash(request, "Choose a role.", "error")
        return back
    if action == "add":
        username = str(form.get("username", "")).strip()[:60]
        if not username:
            flash(request, "Enter a username.", "error")
            return back
        try:
            state.db.run("INSERT INTO users (username, role, password_hash) VALUES (?, ?, ?)",
                         username, role, hash_password(password))
        except sqlite3.IntegrityError:
            flash(request, "This username is already in use.", "error")
            return back
        audit(request, "user_add", username, detail=role)
        flash(request, f"{username} was added.")
        return back
    identifier = str(form.get("id", ""))
    row = state.db.one("SELECT * FROM users WHERE id = ?", int(identifier) if identifier.isdigit() else 0)
    if row is None:
        return not_found(request)
    disabled = int(form.get("disabled") == "1")
    others = state.db.one(
        "SELECT 1 FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?", row["id"]
    )
    if (role != "admin" or disabled) and not others:
        flash(request, "At least one active admin is needed.", "error")
        return back
    state.db.run("UPDATE users SET role = ?, disabled = ? WHERE id = ?", role, disabled, row["id"])
    if password:
        state.db.run("UPDATE users SET password_hash = ? WHERE id = ?", hash_password(password), row["id"])
    if password or disabled or role != row["role"]:
        state.db.run("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", row["id"],
                     request.state.user.session)
        await state.gateway.close_where("user changed", user_id=row["id"])
    changes = [role, "disabled" if disabled else "active"] + (["password reset"] if password else [])
    audit(request, "user_edit", row["username"], detail=", ".join(changes))
    flash(request, "Saved.")
    return back


@requires("admin")
async def audit_page(request: Request) -> Response:
    before = request.query_params.get("before", "")
    last = int(before) if before.isdigit() else 2**62
    rows = request.app.state.vcc.db.all(
        "SELECT * FROM audit WHERE id < ? ORDER BY id DESC LIMIT 100", last
    )
    return page(request, "audit.html", rows=rows, stamp=lambda at: time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(at)))


@requires("viewer")
async def account_page(request: Request) -> Response:
    if request.method == "GET":
        return page(request, "account.html")
    state: State = request.app.state.vcc
    user: User = request.state.user
    form = await request.form()
    row = state.db.one("SELECT * FROM users WHERE id = ?", user.id)
    new = str(form.get("new", ""))
    if too_many_failures(state, user.source):
        flash(request, "Too many attempts. Wait five minutes, then try again.", "error")
    elif not await asyncio.to_thread(verify_password, str(form.get("current", "")), row["password_hash"]):
        state.failures[user.source].append(time.time())
        flash(request, "Your current password is wrong.", "error")
    elif len(new) < MIN_PASSWORD:
        flash(request, f"The new password must have at least {MIN_PASSWORD} characters.", "error")
    elif new != str(form.get("repeat", "")):
        flash(request, "The two passwords are not the same.", "error")
    else:
        state.db.run("UPDATE users SET password_hash = ? WHERE id = ?", hash_password(new), user.id)
        state.db.run("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", user.id, user.session)
        audit(request, "own_password")
        flash(request, "Password changed.")
    return RedirectResponse("/account", 303)


@requires("admin")
async def stop_app(request: Request) -> Response:
    state: State = request.app.state.vcc
    if state.stop is None:
        return not_found(request)
    audit(request, "app_stop")
    response = page(request, "stopped.html")
    asyncio.get_running_loop().call_later(0.5, state.stop)
    return response


async def health(request: Request) -> Response:
    return PlainTextResponse("vccontrol")


# --- app ----------------------------------------------------------------------------------------

ROUTES = [
    Route("/", home),
    Route("/health", health),
    Route("/login", login, methods=["GET", "POST"]),
    Route("/logout", logout, methods=["POST"]),
    Route("/stop", stop_app, methods=["POST"]),
    Route("/api/devices", api_devices),
    Route("/devices/new", device_new, methods=["GET", "POST"]),
    Route("/devices/import", import_page, methods=["GET", "POST"]),
    Route("/devices/{id:int}", device_page),
    Route("/devices/{id:int}/retry", device_retry, methods=["POST"]),
    Route("/devices/{id:int}/action", device_action, methods=["POST"]),
    Route("/devices/{id:int}/edit", device_edit, methods=["GET", "POST"]),
    Route("/devices/{id:int}/delete", device_delete, methods=["POST"]),
    Route("/devices/{id:int}/trust", device_trust, methods=["POST"]),
    Route("/devices/{id:int}/password", device_password, methods=["POST"]),
    Route("/devices/{id:int}/portal", portal_open, methods=["POST"]),
    Route("/devices/{id:int}/portal/close", portal_close, methods=["POST"]),
    Route("/bulk", bulk, methods=["POST"]),
    Route("/jobs/{id}", job_page),
    Route("/groups", groups_page, methods=["GET", "POST"]),
    Route("/users", users_page, methods=["GET", "POST"]),
    Route("/audit", audit_page),
    Route("/account", account_page, methods=["GET", "POST"]),
    Mount("/static", StaticFiles(directory=HERE / "static")),
]


class SecurityHeaders:
    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self.settings.lan:
            # Without this, a web site could point its own name at 127.0.0.1 and talk to the app.
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1").rpartition(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                await PlainTextResponse("Open this app at http://127.0.0.1", 421)(scope, receive, send)
                return

        async def add_headers(message):
            if message["type"] == "http.response.start":
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                    (b"cross-origin-opener-policy", b"same-origin"),
                ]
                if not scope["path"].startswith("/static/"):
                    extra.append((b"cache-control", b"no-store"))
                message["headers"] = [*message["headers"], *extra]
            await send(message)

        await self.app(scope, receive, add_headers)


class Dispatcher:
    """One server, several ports: the app on its own port, device pages on the portal ports."""

    def __init__(self, main: Starlette, gateway: PortalGateway, settings: Settings):
        self.main = SecurityHeaders(main, settings)
        self.state: State = main.state.vcc
        self.gateway = gateway
        self.portal_ports = set(settings.portal_ports)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan" and scope["server"][1] in self.portal_ports:
            await self.gateway(scope, receive, send)
        else:
            await self.main(scope, receive, send)


def create_app(settings: Settings) -> Dispatcher:
    db = Database(settings.db_file)
    vault = Vault.from_file(settings.key_file)
    manager = Manager(settings, db, vault)
    gateway = PortalGateway(settings, db, manager)

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        manager.spawn(gateway.reap_forever())
        yield
        await gateway.stop()
        await manager.stop()
        db.close()

    app = Starlette(routes=ROUTES, lifespan=lifespan)
    app.state.vcc = State(
        settings, db, vault, manager, gateway, Jinja2Templates(directory=HERE / "templates")
    )
    return Dispatcher(app, gateway, settings)
