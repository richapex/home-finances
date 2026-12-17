"""Which installation and which user the running program is.

See docs/design-notes.md, "Which installation am I?". The installation row
and the default user are found by matching the current Windows user name and
computer name. Missing rows are created without prompting:

* No installation row matches: add one. It is the primary when the table is
  empty (a new database, or one built only by the QIF importer).
* No user matches and there are no users at all: add the first user, named
  after the Windows account. If other users exist, none is chosen; the person
  will pick one in the UI (not written yet).
"""

from __future__ import annotations

import getpass
import os
import platform
import sqlite3
from dataclasses import dataclass

from .audit import new_uuid, row_snapshot, write_audit
from .db import transaction


@dataclass(frozen=True)
class Identity:
    installation_id: int
    is_primary: bool
    user_id: int | None
    user_name: str | None


def windows_user() -> str:
    return getpass.getuser()


def computer_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "unknown"


def _find_installation(conn: sqlite3.Connection, user: str, computer: str):
    return conn.execute(
        "SELECT id, is_primary FROM installations"
        " WHERE windows_username = ? AND computer_name = ?", (user, computer)).fetchone()


def _find_user(conn: sqlite3.Connection, user: str, computer: str):
    # A user tied to this computer wins over one that matches on any computer.
    return conn.execute(
        "SELECT id, display_name FROM users"
        " WHERE is_active = 1 AND windows_username = ? COLLATE NOCASE"
        "   AND (computer_name IS NULL OR computer_name = ? COLLATE NOCASE)"
        " ORDER BY computer_name IS NULL, id LIMIT 1", (user, computer)).fetchone()


def establish(conn: sqlite3.Connection, user: str | None = None,
              computer: str | None = None) -> Identity:
    """Find, or create, this installation's row and the default user."""
    user = user or windows_user()
    computer = computer or computer_name()
    inst = _find_installation(conn, user, computer)
    usr = _find_user(conn, user, computer)
    no_users = conn.execute("SELECT NOT EXISTS (SELECT 1 FROM users)").fetchone()[0]
    if inst is None or (usr is None and no_users):
        with transaction(conn):
            inst = _find_installation(conn, user, computer)
            if inst is None:
                first = conn.execute(
                    "SELECT NOT EXISTS (SELECT 1 FROM installations)").fetchone()[0]
                row_uuid = new_uuid()
                cur = conn.execute(
                    "INSERT INTO installations (uuid, name, windows_username, computer_name,"
                    " is_primary) VALUES (?, ?, ?, ?, ?)",
                    (row_uuid, f"{user} on {computer}", user, computer, 1 if first else 0))
                write_audit(conn, context="system", table="installations",
                            row_id=cur.lastrowid, row_uuid=row_uuid, action="insert",
                            user_id=None, installation_id=cur.lastrowid,
                            new=row_snapshot(conn, "installations", cur.lastrowid))
                inst = _find_installation(conn, user, computer)
            usr = _find_user(conn, user, computer)
            if usr is None and conn.execute(
                    "SELECT NOT EXISTS (SELECT 1 FROM users)").fetchone()[0]:
                row_uuid = new_uuid()
                cur = conn.execute(
                    "INSERT INTO users (uuid, display_name, windows_username) VALUES (?, ?, ?)",
                    (row_uuid, user, user))
                write_audit(conn, context="system", table="users", row_id=cur.lastrowid,
                            row_uuid=row_uuid, action="insert", user_id=cur.lastrowid,
                            installation_id=inst["id"],
                            new=row_snapshot(conn, "users", cur.lastrowid))
                usr = _find_user(conn, user, computer)
    return Identity(installation_id=inst["id"], is_primary=bool(inst["is_primary"]),
                    user_id=usr["id"] if usr else None,
                    user_name=usr["display_name"] if usr else None)
