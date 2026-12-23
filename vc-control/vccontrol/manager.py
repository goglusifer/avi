"""Keeps one adapter per device, polls them, and runs actions with their safety rules."""

from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .adapters import ADAPTERS, Adapter, Capability, DeviceError, Status, Target, offline_hint
from .config import Settings
from .crypto import Vault
from .db import Database
from .tls import read_fingerprint

log = logging.getLogger("vccontrol")

PARALLEL = 5
DETAILS_EVERY = 10
RESTART_WINDOW = 5 * 60
SLEEP_GAP = 20

STATE_LABELS = {
    "checking": "Checking",
    "online": "Online",
    "reachable": "Answers",
    "unmonitored": "Not monitored",
    "restarting": "Restarting",
    "offline": "Offline",
    "login_refused": "Login refused",
    "cert_changed": "Certificate changed",
    "problem": "Problem",
}


@dataclass
class Live:
    state: str = "checking"
    message: str = ""
    status: Status | None = None
    checked: float | None = None
    restarting_since: float | None = None
    went_away: bool = False
    polls: int = 0

    def current(self, max_age: float) -> str:
        """The state to show. A result from before the computer slept is not shown as current."""
        if self.checked is not None and time.time() - self.checked > max_age:
            return "checking"
        return self.state

    def can(self, capability: str) -> bool:
        return self.status is not None and capability in self.status.capabilities


@dataclass
class Outcome:
    device_id: int
    device: str
    result: str  # ok, failed, skipped
    message: str


@dataclass
class Job:
    title: str
    user_id: int
    total: int
    outcomes: list[Outcome] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return len(self.outcomes) >= self.total


@dataclass
class Trial:
    """The result of testing a device before it is saved."""

    fingerprint: str | None
    status: Status


class Manager:
    def __init__(self, settings: Settings, db: Database, vault: Vault):
        self.settings = settings
        self.db = db
        self.vault = vault
        self.live: dict[int, Live] = {}
        self.jobs: dict[str, Job] = {}
        self._adapters: dict[int, Adapter] = {}
        self._changing: set[int] = set()
        self._limit = asyncio.Semaphore(PARALLEL)
        self._tasks: set[asyncio.Task] = set()

    # --- lifecycle ----------------------------------------------------------------------------

    def start(self) -> None:
        self.spawn(self._poll_forever())

    def spawn(self, work: Awaitable) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.gather(*(adapter.close() for adapter in self._adapters.values()), return_exceptions=True)

    @property
    def max_age(self) -> float:
        return self.settings.poll_seconds * 3 + 15

    def shown_state(self, device_id: int) -> str:
        return self.state(device_id).current(self.max_age)

    async def _poll_forever(self) -> None:
        quick_rounds = 0
        while True:
            await self.refresh_all()
            # The network often needs a few seconds after the computer wakes up.
            wait = min(5.0, self.settings.poll_seconds) if quick_rounds else self.settings.poll_seconds
            quick_rounds = max(0, quick_rounds - 1)
            finished = last = time.time()
            while time.time() - finished < wait:
                await asyncio.sleep(min(2.0, wait))
                now = time.time()
                if now - last > SLEEP_GAP:
                    log.info("The computer was asleep. Checking every device again.")
                    self.after_sleep()
                    quick_rounds = 3
                    break
                last = now

    def after_sleep(self) -> None:
        """Old results and device sessions cannot be trusted after the computer slept."""
        for device_id in set(self.live) - self._changing:
            del self.live[device_id]
            if adapter := self._adapters.pop(device_id, None):
                self.spawn(adapter.close())

    async def refresh_all(self) -> None:
        await asyncio.gather(*(self._limited(self.refresh, row["id"]) for row in self.db.devices()))

    async def _limited(self, work: Callable, *args):
        async with self._limit:
            return await work(*args)

    # --- adapters -----------------------------------------------------------------------------

    def target(self, row: sqlite3.Row, secret_column: str = "secret") -> Target:
        blob = row[secret_column]
        return Target(
            host=row["host"],
            port=row["port"],
            scheme=row["scheme"],
            username=row["username"],
            password=self.vault.decrypt(row["id"], blob) if blob else "",
            fingerprint=row["fingerprint"],
            platform=row["platform"],
        )

    def adapter(self, row: sqlite3.Row) -> Adapter:
        if row["id"] not in self._adapters:
            self._adapters[row["id"]] = ADAPTERS[row["kind"]](self.target(row))
        return self._adapters[row["id"]]

    async def forget(self, device_id: int) -> None:
        """Drop the live session, for example after the address or password changed."""
        adapter = self._adapters.pop(device_id, None)
        self.live.pop(device_id, None)
        if adapter:
            await adapter.close()

    def state(self, device_id: int) -> Live:
        return self.live.setdefault(device_id, Live())

    # --- status -------------------------------------------------------------------------------

    async def refresh(self, device_id: int, full: bool = False) -> Live:
        row = self.db.device(device_id)
        live = self.state(device_id)
        if row is None or device_id in self._changing:
            return live
        if row["scheme"] == "none":
            live.state, live.status, live.checked = "unmonitored", None, time.time()
            return live
        try:
            status = await self.adapter(row).status(full or live.polls % DETAILS_EVERY == 0)
        except DeviceError as error:
            self._note_failure(live, error)
        except Exception:
            log.exception("Unexpected reply from device %s", device_id)
            live.state, live.message, live.status = "problem", "The device sent an unexpected reply.", None
        else:
            live.polls += 1
            live.state, live.message, live.status = status.state, "", status
            if live.restarting_since and not live.went_away and time.time() - live.restarting_since < 60:
                live.state = "restarting"
            else:
                live.restarting_since, live.went_away = None, False
            known = {
                key: value
                for key in ("model", "serial", "firmware")
                if (value := getattr(status, key)) and value != row[key]
            }
            self.db.update_device(device_id, last_seen=time.time(), **known)
        live.checked = time.time()
        return live

    @staticmethod
    def _note_failure(live: Live, error: DeviceError) -> None:
        live.message, live.status, live.polls = str(error), None, 0
        if error.kind in ("offline", "no_reply"):
            live.state = "offline"
            if live.restarting_since and time.time() - live.restarting_since < RESTART_WINDOW:
                live.state, live.went_away = "restarting", True
        elif error.kind in ("login_refused", "cert_changed"):
            live.state = error.kind
        else:
            live.state = "problem"

    async def retry(self, device_id: int) -> Live:
        """A person asked for a new attempt, so one more sign-in is allowed after a refusal."""
        if device_id not in self._changing:
            await self.forget(device_id)
        return await self.refresh(device_id, full=True)

    async def test(self, kind: str, host: str, port: int, scheme: str, username: str, password: str,
                   platform: str = "", fingerprint: str | None = None) -> Trial:
        """Try a device without saving it. Without a fingerprint, the presented certificate is used."""
        if scheme == "none":
            return Trial(None, Status(state="unmonitored"))
        needs_login = ADAPTERS[kind].needs_login
        if needs_login and not fingerprint:
            try:
                fingerprint = await read_fingerprint(host, port)
            except (OSError, TimeoutError) as error:
                raise DeviceError(
                    "offline", f"No secure answer from {host} on port {port}." + offline_hint(error)
                ) from None
        adapter = ADAPTERS[kind](Target(host, port, scheme, username, password, fingerprint, platform))
        try:
            return Trial(fingerprint if needs_login else None, await adapter.status(full=True))
        finally:
            await adapter.close()

    # --- actions ------------------------------------------------------------------------------

    async def act(self, device_id: int, action: str, value: int | None = None, skip_in_call: bool = False) -> str:
        row = self.db.device(device_id)
        if row is None:
            raise DeviceError("failed", "This device no longer exists.")
        if device_id in self._changing:
            raise DeviceError("failed", "A password change is running on this device. Try again shortly.")
        live = self.state(device_id)
        if live.status is None or skip_in_call or self.shown_state(device_id) == "checking":
            live = await self.refresh(device_id)
        if live.status is None:
            raise DeviceError("offline", live.message or "The device is not available.")
        needed = {"unmute": "mute"}.get(action, action)
        if not live.can(needed):
            raise DeviceError("unsupported", "This device does not support that action right now.")
        if skip_in_call and live.status.in_call:
            raise DeviceError("in_call", "Skipped because the device is in a call.")

        adapter = self.adapter(row)
        if action in ("reboot", "reboot_paired"):
            message = await adapter.reboot(include_paired=action == "reboot_paired")
            live.state, live.status = "restarting", None
            live.restarting_since, live.went_away = time.time(), False
            return message
        if action in ("mute", "unmute"):
            message = await adapter.set_mute(action == "mute")
        else:
            message = await adapter.set_volume(int(value or 0))
        await self.refresh(device_id)
        return message

    def start_job(self, title: str, user_id: int, device_ids: list[int], action: str, value: int | None,
                  record: Callable[[Outcome], None]) -> str:
        job = Job(title, user_id, len(device_ids))
        job_id = secrets.token_urlsafe(12)
        self.jobs[job_id] = job
        for old in list(self.jobs)[:-50]:
            if self.jobs[old].done:
                del self.jobs[old]

        async def one(device_id: int) -> None:
            row = self.db.device(device_id)
            name = row["name"] if row else f"Device {device_id}"
            try:
                message = await self.act(device_id, action, value, skip_in_call=action.startswith("reboot"))
                outcome = Outcome(device_id, name, "ok", message)
            except DeviceError as error:
                skipped = error.kind in ("in_call", "unsupported")
                outcome = Outcome(device_id, name, "skipped" if skipped else "failed", str(error))
            except Exception:
                log.exception("Bulk action failed on device %s", device_id)
                outcome = Outcome(device_id, name, "failed", "Unexpected error. See the app log.")
            record(outcome)
            job.outcomes.append(outcome)

        for device_id in device_ids:
            self.spawn(self._limited(one, device_id))
        return job_id

    async def change_password(self, device_id: int, new_password: str) -> str:
        """Change a known password without ever losing track of which one works.

        The new password is stored next to the old one before it is sent, and replaces it only after
        the device has accepted a sign-in with it.
        """
        row = self.db.device(device_id)
        if row is None or not self.state(device_id).can(Capability.PASSWORD):
            raise DeviceError("unsupported", "This device does not support a password change from this app.")
        if row["pending_secret"]:
            raise DeviceError("failed", "An earlier password change is unresolved. Check it first.")
        if device_id in self._changing:
            raise DeviceError("failed", "A password change is already running on this device.")
        self._changing.add(device_id)
        try:
            self.db.update_device(device_id, pending_secret=self.vault.encrypt(device_id, new_password))
            failure: DeviceError | None = None
            try:
                await self.adapter(row).change_password(new_password)
            except DeviceError as error:
                failure = error
            outcome = await self._settle_password(device_id)
        finally:
            self._changing.discard(device_id)
        await self.retry(device_id)
        if outcome == "new":
            return "Password changed and checked with a new sign-in."
        if outcome == "old":
            raise DeviceError("failed", str(failure or "The device kept its old password."))
        raise DeviceError(
            "failed",
            "The device did not confirm which password is active. Both are kept. Use Check password later.",
        )

    async def resolve_password(self, device_id: int) -> str:
        if device_id in self._changing:
            raise DeviceError("failed", "A password change is already running on this device.")
        self._changing.add(device_id)
        try:
            outcome = await self._settle_password(device_id)
        finally:
            self._changing.discard(device_id)
        await self.retry(device_id)
        if outcome == "unknown":
            raise DeviceError("failed", "The device did not accept or did not answer. Both passwords are kept.")
        return f"The device accepts the {outcome} password. It is now the saved one."

    async def _settle_password(self, device_id: int) -> str:
        """Find out which password works: at most one sign-in with each."""
        for column, name in (("pending_secret", "new"), ("secret", "old")):
            row = self.db.device(device_id)
            if not row[column]:
                continue
            probe = ADAPTERS[row["kind"]](self.target(row, column))
            try:
                await probe.status()
            except DeviceError as error:
                if error.kind != "login_refused":
                    return "unknown"
            else:
                self.db.update_device(device_id, secret=row[column], pending_secret=None)
                return name
            finally:
                await probe.close()
        return "unknown"
