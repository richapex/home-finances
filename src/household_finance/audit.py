"""audit_log rows and the JSON snapshots stored in them.

Every insert, update or delete of user data writes one audit_log row. The
row's old_values / new_values hold the record as JSON, money as strings.
"""

from __future__ import annotations

import json
import sqlite3
import uuid

from .money import format_money, from_cents


def new_uuid() -> bytes:
    return uuid.uuid4().bytes


def write_audit(conn: sqlite3.Connection, *, context: str, table: str, row_id: int,
                row_uuid: bytes | None, action: str, user_id: int | None,
                installation_id: int | None, batch_id: int | None = None,
                old: dict | None = None, new: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (user_id, installation_id, context, import_batch_id,"
        " table_name, row_id, row_uuid, action, old_values, new_values)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, installation_id, context, batch_id, table, row_id, row_uuid, action,
         json.dumps(old) if old is not None else None,
         json.dumps(new) if new is not None else None))


def row_snapshot(conn: sqlite3.Connection, table: str, row_id: int) -> dict:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    return {k: (str(uuid.UUID(bytes=row[k])) if k == "uuid" else row[k]) for k in row.keys()}


def account_path_map(conn: sqlite3.Connection) -> dict[int, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT id, path FROM v_account_paths")}


def transaction_snapshot(conn: sqlite3.Connection, txn_id: int,
                         paths: dict[int, str] | None = None) -> dict:
    """A transaction and its splits as JSON-ready data, money as strings.
    paths is account_path_map(); pass it in when snapshotting many
    transactions so the recursive view is not re-evaluated for each one."""
    if paths is None:
        paths = account_path_map(conn)
    t = conn.execute(
        "SELECT t.*, p.name AS payee_name FROM transactions t"
        " LEFT JOIN payees p ON p.id = t.payee_id WHERE t.id = ?", (txn_id,)).fetchone()
    splits = conn.execute(
        "SELECT s.* FROM splits s WHERE s.transaction_id = ? ORDER BY s.sort_order, s.id",
        (txn_id,)).fetchall()
    out = []
    for s in splits:
        tags = [r[0] for r in conn.execute(
            "SELECT tg.name FROM split_tags st JOIN tags tg ON tg.id = st.tag_id"
            " WHERE st.split_id = ? ORDER BY tg.name_key", (s["id"],))]
        out.append({
            "id": s["id"], "uuid": str(uuid.UUID(bytes=s["uuid"])),
            "account_id": s["account_id"], "account": paths[s["account_id"]],
            "amount": format_money(from_cents(s["amount"])), "cleared": s["cleared"],
            "reconciliation_id": s["reconciliation_id"], "memo": s["memo"], "tags": tags,
        })
    return {
        "id": t["id"], "uuid": str(uuid.UUID(bytes=t["uuid"])), "date": t["txn_date"],
        "payee_id": t["payee_id"], "payee": t["payee_name"],
        "check_number": t["check_number"], "memo": t["memo"],
        "origin_installation_id": t["origin_installation_id"],
        "import_batch_id": t["import_batch_id"], "source_ref": t["source_ref"],
        "splits": out,
    }


def _budget_lines(conn: sqlite3.Connection, sql: str, parent_id: int,
                  paths: dict[int, str]) -> list[dict]:
    return [{"account_id": r["account_id"], "account": paths[r["account_id"]],
             "amount": format_money(from_cents(r["amount"])), "memo": r["memo"]}
            for r in conn.execute(sql, (parent_id,))]


def budget_entry_snapshot(conn: sqlite3.Connection, entry_id: int,
                          paths: dict[int, str]) -> dict:
    snap = row_snapshot(conn, "budget_entries", entry_id)
    snap["lines"] = _budget_lines(
        conn, "SELECT * FROM budget_entry_lines WHERE budget_entry_id = ?"
              " ORDER BY sort_order, id", entry_id, paths)
    return snap


def budget_schedule_snapshot(conn: sqlite3.Connection, schedule_id: int,
                             paths: dict[int, str]) -> dict:
    snap = row_snapshot(conn, "budget_schedules", schedule_id)
    snap["lines"] = _budget_lines(
        conn, "SELECT * FROM budget_schedule_lines WHERE budget_schedule_id = ?"
              " ORDER BY sort_order, id", schedule_id, paths)
    return snap
