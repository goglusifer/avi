"""SQLite storage. All access happens on the event-loop thread."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
  password_hash TEXT NOT NULL,
  disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf TEXT NOT NULL,
  created REAL NOT NULL,
  last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  room TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  host TEXT NOT NULL,
  port INTEGER NOT NULL,
  scheme TEXT NOT NULL DEFAULT 'https' CHECK (scheme IN ('https', 'http', 'none')),
  username TEXT NOT NULL DEFAULT '',
  secret BLOB,
  pending_secret BLOB,
  fingerprint TEXT,
  model TEXT NOT NULL DEFAULT '',
  serial TEXT NOT NULL DEFAULT '',
  firmware TEXT NOT NULL DEFAULT '',
  last_seen REAL,
  UNIQUE (host, port)
);
CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS device_groups (
  device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  PRIMARY KEY (device_id, group_id)
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY,
  at REAL NOT NULL,
  username TEXT NOT NULL,
  source TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT NOT NULL,
  result TEXT NOT NULL,
  detail TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # SQLite gives its extra files the same permissions as this one.
        path.touch(mode=0o600)
        path.chmod(0o600)
        # The app uses it only from its event loop, which may run in another thread than the one opening it.
        self.connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)

    def close(self) -> None:
        self.connection.close()

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.connection.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.connection.execute(sql, args).fetchone()

    def run(self, sql: str, *args) -> int:
        return self.connection.execute(sql, args).lastrowid

    def device(self, device_id: int) -> sqlite3.Row | None:
        return self.one("SELECT * FROM devices WHERE id = ?", device_id)

    def devices(self, group_id: int | None = None) -> list[sqlite3.Row]:
        if group_id is None:
            return self.all("SELECT * FROM devices ORDER BY room, name, id")
        return self.all(
            "SELECT d.* FROM devices d JOIN device_groups g ON g.device_id = d.id"
            " WHERE g.group_id = ? ORDER BY d.room, d.name, d.id",
            group_id,
        )

    def update_device(self, device_id: int, **values) -> None:
        columns = ", ".join(f"{name} = ?" for name in values)
        self.run(f"UPDATE devices SET {columns} WHERE id = ?", *values.values(), device_id)

    def groups(self) -> list[sqlite3.Row]:
        return self.all(
            "SELECT g.id, g.name, COUNT(d.device_id) AS size FROM groups g"
            " LEFT JOIN device_groups d ON d.group_id = g.id GROUP BY g.id ORDER BY g.name"
        )

    def groups_by_device(self) -> dict[int, list[str]]:
        result: dict[int, list[str]] = {}
        for row in self.all(
            "SELECT d.device_id, g.name FROM device_groups d JOIN groups g ON g.id = d.group_id ORDER BY g.name"
        ):
            result.setdefault(row["device_id"], []).append(row["name"])
        return result

    def set_device_groups(self, device_id: int, names: Iterable[str]) -> None:
        self.run("DELETE FROM device_groups WHERE device_id = ?", device_id)
        for name in {name.strip() for name in names if name.strip()}:
            self.run("INSERT OR IGNORE INTO groups (name) VALUES (?)", name)
            self.run(
                "INSERT OR IGNORE INTO device_groups SELECT ?, id FROM groups WHERE name = ?", device_id, name
            )

    def audit(
        self, username: str, source: str, action: str, target: str = "", result: str = "ok", detail: str = ""
    ) -> None:
        self.run(
            "INSERT INTO audit (at, username, source, action, target, result, detail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            time.time(), username, source, action, target, result, detail,
        )
