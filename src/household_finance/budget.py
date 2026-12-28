"""The budget ledger and budget schedules, as the UI reads and changes them.

See schema.sql ("Budget") and docs/design-notes.md, section 7.

Amounts. The database keeps a budget line with the sign of the actual
amounts it is compared with: +41000 budgets $410 of Groceries, -500000
expects $5,000 of salary. The UI shows and types amounts as "how much is
budgeted": 410.00 for Groceries, 5,000.00 for the salary. So for an income
category the shown amount is the stored amount with its sign flipped, and a
negative shown amount takes budget away. Every amount this module returns or
accepts is a shown amount; the conversion happens here and nowhere else.

Rules:

* Budget entries and schedules are changed only on the primary installation
  (satellites receive them with the full database refresh).
* A line's category is an income or expense category, never a real account.
  A new line, or a line moved to another category, cannot use an archived
  category; a line that already uses one keeps it.
* An entry always has at least one line: it is created with its first line,
  and its last line cannot be deleted (delete the entry instead). A schedule
  may have none for a while, as when it has just been created.
* A schedule has at most one line per category (schema.sql UNIQUE).
* Every change writes an audit_log row for the entry or schedule, with its
  lines, before and after.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from .audit import (account_path_map, budget_entry_snapshot, budget_schedule_snapshot,
                    new_uuid, write_audit)
from .db import transaction, utc_now
from .identity import Identity
from .ledger import LedgerError, NotFound, _find_category, parse_amount, parse_date

KINDS = ("allocation", "adjustment")
FREQUENCIES = ("once", "daily", "weekly", "biweekly", "semimonthly", "monthly", "quarterly",
               "semiannually", "annually")


def shown(amount: int, kind: str) -> int:
    """Stored cents -> the amount the UI shows (how much is budgeted)."""
    return -amount if kind == "income" else amount


def stored(amount: int, kind: str) -> int:
    """Shown cents -> stored cents."""
    return -amount if kind == "income" else amount


@dataclass(frozen=True)
class Owner:
    """Entries and schedules both own lines; this says which tables."""
    table: str
    lines: str
    fk: str
    what: str
    line_uuid: bool
    snapshot: object


ENTRY = Owner("budget_entries", "budget_entry_lines", "budget_entry_id", "budget entry",
               True, budget_entry_snapshot)
SCHEDULE = Owner("budget_schedules", "budget_schedule_lines", "budget_schedule_id",
                  "budget schedule", False, budget_schedule_snapshot)


def _need_primary(ident: Identity) -> None:
    if not ident.is_primary:
        raise LedgerError("the budget can be changed only on the primary installation")


# -- reading ---------------------------------------------------------------------

def _lines_by_owner(conn: sqlite3.Connection, owner: Owner, ids: list[int]) -> dict:
    out: dict[int, list[dict]] = {i: [] for i in ids}
    for r in conn.execute(
            f"SELECT l.id, l.{owner.fk} AS owner_id, l.account_id, l.amount, l.memo,"
            "       p.path, p.kind, p.is_archived"
            f"  FROM {owner.lines} l JOIN v_account_paths p ON p.id = l.account_id"
            f" WHERE l.{owner.fk} IN (SELECT value FROM json_each(?))"
            " ORDER BY l.sort_order, l.id", (json.dumps(ids),)):
        out[r["owner_id"]].append({
            "id": r["id"], "category": r["path"], "category_kind": r["kind"],
            "archived": bool(r["is_archived"]), "amount": shown(r["amount"], r["kind"]),
            "memo": r["memo"]})
    return out


def _totals(lines: list[dict]) -> dict:
    return {"income": sum(ln["amount"] for ln in lines if ln["category_kind"] == "income"),
            "spending": sum(ln["amount"] for ln in lines if ln["category_kind"] != "income")}


def list_entries(conn: sqlite3.Connection, limit: int = 200, offset: int = 0) -> dict:
    """One page of the budget ledger, oldest first, each entry with its lines.

    offset counts back from the newest entry, so offset 0 is the latest page.
    """
    total = conn.execute("SELECT count(*) FROM budget_entries").fetchone()[0]
    page = conn.execute(
        "SELECT * FROM ("
        "  SELECT e.id, e.entry_date, e.kind, e.memo, s.name AS schedule"
        "    FROM budget_entries e LEFT JOIN budget_schedules s ON s.id = e.budget_schedule_id"
        "   ORDER BY e.entry_date DESC, e.id DESC LIMIT ? OFFSET ?)"
        " ORDER BY entry_date, id", (limit, offset)).fetchall()
    lines = _lines_by_owner(conn, ENTRY, [r["id"] for r in page])
    rows = [{"id": r["id"], "date": r["entry_date"], "kind": r["kind"], "memo": r["memo"],
             "schedule": r["schedule"], "lines": lines[r["id"]], **_totals(lines[r["id"]])}
            for r in page]
    return {"total": total, "offset": offset, "rows": rows}


def list_schedules(conn: sqlite3.Connection) -> list[dict]:
    """Every budget schedule, active ones first, soonest due first."""
    rows = conn.execute(
        "SELECT * FROM budget_schedules"
        " ORDER BY is_active DESC, next_due_date, name COLLATE NOCASE, id").fetchall()
    lines = _lines_by_owner(conn, SCHEDULE, [r["id"] for r in rows])
    return [{"id": r["id"], "name": r["name"], "memo": r["memo"],
             "frequency": r["frequency"], "interval_count": r["interval_count"],
             "next_due_date": r["next_due_date"], "end_date": r["end_date"],
             "auto_enter": bool(r["auto_enter"]), "is_active": bool(r["is_active"]),
             "lines": lines[r["id"]], **_totals(lines[r["id"]])} for r in rows]


def budget_categories(conn: sqlite3.Connection) -> list[dict]:
    """The categories a new budget line may use: open income and expense ones."""
    return [{"path": r["path"], "kind": r["kind"]} for r in conn.execute(
        "SELECT path, kind FROM v_selectable_accounts WHERE kind IN ('income', 'expense')"
        " ORDER BY path COLLATE NOCASE")]


# -- helpers for changes ---------------------------------------------------------

def _category(conn: sqlite3.Connection, text: str, keep_id: int | None = None) -> sqlite3.Row:
    """The category a line is to use. keep_id: the line's current category,
    which it may keep even if archived."""
    if not text.strip():
        raise LedgerError("a budget line needs a category")
    try:
        cat = _find_category(conn, text)
    except LedgerError:
        raise LedgerError(f"there is no category named '{text.strip()}'") from None
    if cat["kind"] not in ("income", "expense"):
        raise LedgerError(f"'{cat['path']}' is an account; a budget line needs a category")
    if cat["is_archived"] and cat["id"] != keep_id:
        raise LedgerError(f"'{cat['path']}' is archived")
    return cat


def _kind_of(conn: sqlite3.Connection, account_id: int) -> str:
    return conn.execute("SELECT kind FROM accounts WHERE id = ?", (account_id,)).fetchone()[0]


def _owner_row(conn: sqlite3.Connection, owner: Owner, owner_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {owner.table} WHERE id = ?", (owner_id,)).fetchone()
    if row is None:
        raise NotFound(f"no {owner.what} with id {owner_id}")
    return row


def _audit(conn: sqlite3.Connection, owner: Owner, row: sqlite3.Row, action: str,
           ident: Identity, old: dict | None, new: dict | None) -> None:
    write_audit(conn, context="ui", table=owner.table, row_id=row["id"], row_uuid=row["uuid"],
                action=action, user_id=ident.user_id, installation_id=ident.installation_id,
                old=old, new=new)


def _snap(conn: sqlite3.Connection, owner: Owner, owner_id: int) -> dict:
    return owner.snapshot(conn, owner_id, account_path_map(conn))


def _touch(conn: sqlite3.Connection, owner: Owner, row: sqlite3.Row, ident: Identity,
           old: dict) -> None:
    """Record who changed it, and audit, if anything changed."""
    new = _snap(conn, owner, row["id"])
    if new == old:
        return
    conn.execute(f"UPDATE {owner.table} SET updated_by = ?, updated_at = ? WHERE id = ?",
                 (ident.user_id, utc_now(), row["id"]))
    _audit(conn, owner, row, "update", ident, old, _snap(conn, owner, row["id"]))


def _insert_line(conn: sqlite3.Connection, owner: Owner, owner_id: int, account_id: int,
                 amount: int, memo: str) -> int:
    order = conn.execute(f"SELECT COALESCE(MAX(sort_order) + 1, 0) FROM {owner.lines}"
                         f" WHERE {owner.fk} = ?", (owner_id,)).fetchone()[0]
    values = {owner.fk: owner_id, "account_id": account_id, "amount": amount, "memo": memo,
              "sort_order": order}
    if owner.line_uuid:
        values["uuid"] = new_uuid()
    try:
        return conn.execute(
            f"INSERT INTO {owner.lines} ({', '.join(values)})"
            f" VALUES ({', '.join('?' * len(values))})", tuple(values.values())).lastrowid
    except sqlite3.IntegrityError:
        if owner is SCHEDULE:
            raise LedgerError("this schedule already has a line for that category") from None
        raise


# -- lines (entries and schedules alike) -----------------------------------------

@dataclass
class LineChange:
    """What was typed into a line. None means unchanged."""
    category: str | None = None
    amount: str | None = None
    memo: str | None = None


def add_line(conn: sqlite3.Connection, owner: Owner, owner_id: int, line: LineChange,
             ident: Identity) -> int:
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, owner, owner_id)
        old = _snap(conn, owner, owner_id)
        cat = _category(conn, line.category or "")
        amount = parse_amount(line.amount or "")
        line_id = _insert_line(conn, owner, owner_id, cat["id"], stored(amount, cat["kind"]),
                               (line.memo or "").strip())
        _touch(conn, owner, row, ident, old)
    return line_id


def _line_row(conn: sqlite3.Connection, owner: Owner, line_id: int) -> sqlite3.Row:
    line = conn.execute(f"SELECT * FROM {owner.lines} WHERE id = ?", (line_id,)).fetchone()
    if line is None:
        raise NotFound(f"no {owner.what} line with id {line_id}")
    return line


def update_line(conn: sqlite3.Connection, owner: Owner, line_id: int, change: LineChange,
                ident: Identity) -> None:
    """Change a line. A new category keeps the shown amount: 50.00 budgeted
    stays 50.00 budgeted, even if the category is income and the old was not."""
    _need_primary(ident)
    with transaction(conn):
        line = _line_row(conn, owner, line_id)
        row = _owner_row(conn, owner, line[owner.fk])
        old = _snap(conn, owner, row["id"])
        old_kind = _kind_of(conn, line["account_id"])
        amount = shown(line["amount"], old_kind)
        account_id, kind = line["account_id"], old_kind
        if change.category is not None:
            cat = _category(conn, change.category, keep_id=line["account_id"])
            account_id, kind = cat["id"], cat["kind"]
        if change.amount is not None:
            amount = parse_amount(change.amount)
        memo = line["memo"] if change.memo is None else change.memo.strip()
        try:
            conn.execute(f"UPDATE {owner.lines} SET account_id = ?, amount = ?, memo = ?"
                         " WHERE id = ?", (account_id, stored(amount, kind), memo, line_id))
        except sqlite3.IntegrityError:
            raise LedgerError("this schedule already has a line for that category") from None
        _touch(conn, owner, row, ident, old)


def delete_line(conn: sqlite3.Connection, owner: Owner, line_id: int,
                ident: Identity) -> None:
    _need_primary(ident)
    with transaction(conn):
        line = _line_row(conn, owner, line_id)
        row = _owner_row(conn, owner, line[owner.fk])
        if owner is ENTRY and conn.execute(
                "SELECT count(*) FROM budget_entry_lines WHERE budget_entry_id = ?",
                (row["id"],)).fetchone()[0] == 1:
            raise LedgerError("this is the entry's only line; delete the entry instead")
        old = _snap(conn, owner, row["id"])
        conn.execute(f"DELETE FROM {owner.lines} WHERE id = ?", (line_id,))
        _touch(conn, owner, row, ident, old)


# -- entries ---------------------------------------------------------------------

@dataclass
class EntryChange:
    """An entry's own values. None means unchanged."""
    date: str | None = None
    kind: str | None = None
    memo: str | None = None


def _check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise LedgerError("an entry is an allocation or an adjustment")
    return kind


def create_entry(conn: sqlite3.Connection, entry: EntryChange, first_line: LineChange,
                 ident: Identity) -> int:
    """A new entry with its first line. Returns its id."""
    _need_primary(ident)
    with transaction(conn):
        if not (entry.date or "").strip():
            raise LedgerError("a new entry needs a date")
        entry_date = parse_date(entry.date)
        kind = _check_kind(entry.kind or "adjustment")
        cat = _category(conn, first_line.category or "")
        amount = parse_amount(first_line.amount or "")
        row_uuid = new_uuid()
        now = utc_now()
        entry_id = conn.execute(
            "INSERT INTO budget_entries (uuid, entry_date, kind, memo, created_by, created_at,"
            " updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (row_uuid, entry_date, kind, (entry.memo or "").strip(), ident.user_id, now,
             ident.user_id, now)).lastrowid
        _insert_line(conn, ENTRY, entry_id, cat["id"], stored(amount, cat["kind"]),
                     (first_line.memo or "").strip())
        row = _owner_row(conn, ENTRY, entry_id)
        _audit(conn, ENTRY, row, "insert", ident, None, _snap(conn, ENTRY, entry_id))
    return entry_id


def update_entry(conn: sqlite3.Connection, entry_id: int, change: EntryChange,
                 ident: Identity) -> None:
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, ENTRY, entry_id)
        old = _snap(conn, ENTRY, entry_id)
        if change.date is not None:
            conn.execute("UPDATE budget_entries SET entry_date = ? WHERE id = ?",
                         (parse_date(change.date), entry_id))
        if change.kind is not None:
            conn.execute("UPDATE budget_entries SET kind = ? WHERE id = ?",
                         (_check_kind(change.kind), entry_id))
        if change.memo is not None:
            conn.execute("UPDATE budget_entries SET memo = ? WHERE id = ?",
                         (change.memo.strip(), entry_id))
        _touch(conn, ENTRY, row, ident, old)


def delete_entry(conn: sqlite3.Connection, entry_id: int, ident: Identity) -> None:
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, ENTRY, entry_id)
        old = _snap(conn, ENTRY, entry_id)
        conn.execute("DELETE FROM budget_entries WHERE id = ?", (entry_id,))  # lines cascade
        _audit(conn, ENTRY, row, "delete", ident, old, None)


def duplicate_entry(conn: sqlite3.Connection, entry_id: int, ident: Identity) -> int:
    """Copy an entry and its lines, on the same date. Returns the copy's id."""
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, ENTRY, entry_id)
        lines = conn.execute(
            "SELECT l.*, p.path, p.is_archived FROM budget_entry_lines l"
            "  JOIN v_account_paths p ON p.id = l.account_id"
            " WHERE l.budget_entry_id = ? ORDER BY l.sort_order, l.id", (entry_id,)).fetchall()
        archived = [ln["path"] for ln in lines if ln["is_archived"]]
        if archived:
            raise LedgerError(f"'{archived[0]}' is archived; an entry that uses it "
                              "cannot be duplicated")
        row_uuid = new_uuid()
        now = utc_now()
        new_id = conn.execute(
            "INSERT INTO budget_entries (uuid, entry_date, kind, memo, created_by, created_at,"
            " updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (row_uuid, row["entry_date"], row["kind"], row["memo"], ident.user_id, now,
             ident.user_id, now)).lastrowid
        for ln in lines:
            _insert_line(conn, ENTRY, new_id, ln["account_id"], ln["amount"], ln["memo"])
        _audit(conn, ENTRY, _owner_row(conn, ENTRY, new_id), "insert", ident, None,
               _snap(conn, ENTRY, new_id))
    return new_id


# -- schedules -------------------------------------------------------------------

@dataclass
class ScheduleChange:
    """A schedule's own values. None means unchanged; an empty end_date means
    no end."""
    name: str | None = None
    memo: str | None = None
    frequency: str | None = None
    interval_count: int | None = None
    next_due_date: str | None = None
    end_date: str | None = None
    auto_enter: bool | None = None
    is_active: bool | None = None


def _schedule_values(change: ScheduleChange) -> dict:
    """The columns to set, checked."""
    values: dict = {}
    if change.name is not None:
        if not change.name.strip():
            raise LedgerError("a schedule needs a name")
        values["name"] = change.name.strip()
    if change.memo is not None:
        values["memo"] = change.memo.strip()
    if change.frequency is not None:
        if change.frequency not in FREQUENCIES:
            raise LedgerError(f"'{change.frequency}' is not a frequency")
        values["frequency"] = change.frequency
    if change.interval_count is not None:
        if change.interval_count < 1:
            raise LedgerError("a schedule repeats every 1 or more periods")
        values["interval_count"] = change.interval_count
    if change.next_due_date is not None:
        if not change.next_due_date.strip():
            raise LedgerError("a schedule needs a next due date")
        values["next_due_date"] = parse_date(change.next_due_date)
    if change.end_date is not None:
        values["end_date"] = parse_date(change.end_date) if change.end_date.strip() else None
    if change.auto_enter is not None:
        values["auto_enter"] = int(change.auto_enter)
    if change.is_active is not None:
        values["is_active"] = int(change.is_active)
    return values


def create_schedule(conn: sqlite3.Connection, change: ScheduleChange, ident: Identity,
                    from_entry_id: int | None = None) -> dict:
    """A new schedule, empty or with the lines of an entry. Lines on archived
    categories are left out, and lines on one category are added together.
    Returns {"id", "skipped": [archived categories left out]}."""
    _need_primary(ident)
    with transaction(conn):
        values = _schedule_values(change)
        for needed in ("name", "next_due_date"):
            if needed not in values:
                raise LedgerError(f"a new schedule needs a {needed.replace('_', ' ')}")
        values.setdefault("frequency", "monthly")
        row_uuid = new_uuid()
        now = utc_now()
        cols = {"uuid": row_uuid, **values, "created_by": ident.user_id, "created_at": now,
                "updated_by": ident.user_id, "updated_at": now}
        sched_id = conn.execute(
            f"INSERT INTO budget_schedules ({', '.join(cols)})"
            f" VALUES ({', '.join('?' * len(cols))})", tuple(cols.values())).lastrowid
        skipped: list[str] = []
        if from_entry_id is not None:
            _owner_row(conn, ENTRY, from_entry_id)
            sums: dict[int, int] = {}
            memos: dict[int, str] = {}
            for ln in conn.execute(
                    "SELECT l.account_id, l.amount, l.memo, p.path, p.is_archived"
                    "  FROM budget_entry_lines l JOIN v_account_paths p ON p.id = l.account_id"
                    " WHERE l.budget_entry_id = ? ORDER BY l.sort_order, l.id",
                    (from_entry_id,)):
                if ln["is_archived"]:
                    if ln["path"] not in skipped:
                        skipped.append(ln["path"])
                    continue
                sums[ln["account_id"]] = sums.get(ln["account_id"], 0) + ln["amount"]
                memos.setdefault(ln["account_id"], ln["memo"])
            for account_id, amount in sums.items():
                _insert_line(conn, SCHEDULE, sched_id, account_id, amount, memos[account_id])
        _audit(conn, SCHEDULE, _owner_row(conn, SCHEDULE, sched_id), "insert", ident, None,
               _snap(conn, SCHEDULE, sched_id))
    return {"id": sched_id, "skipped": skipped}


def update_schedule(conn: sqlite3.Connection, sched_id: int, change: ScheduleChange,
                    ident: Identity) -> None:
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, SCHEDULE, sched_id)
        old = _snap(conn, SCHEDULE, sched_id)
        values = _schedule_values(change)
        if values:
            conn.execute(f"UPDATE budget_schedules SET {', '.join(f'{k} = ?' for k in values)}"
                         " WHERE id = ?", (*values.values(), sched_id))
        _touch(conn, SCHEDULE, row, ident, old)


def delete_schedule(conn: sqlite3.Connection, sched_id: int, ident: Identity) -> None:
    """Delete a schedule and its lines. Entries made from it stay; they only
    forget which schedule they came from (ON DELETE SET NULL)."""
    _need_primary(ident)
    with transaction(conn):
        row = _owner_row(conn, SCHEDULE, sched_id)
        old = _snap(conn, SCHEDULE, sched_id)
        conn.execute("DELETE FROM budget_schedules WHERE id = ?", (sched_id,))
        _audit(conn, SCHEDULE, row, "delete", ident, old, None)


# -- running schedules -----------------------------------------------------------

def _last_day(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def add_months(d: date, months: int) -> date:
    """Same day, months later. The last day of a month stays the last day
    (Jan 31 -> Feb 28 -> Mar 31); otherwise a day past the end of the shorter
    month becomes its last day."""
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    m += 1
    if d.day == _last_day(d.year, d.month):
        return date(y, m, _last_day(y, m))
    return date(y, m, min(d.day, _last_day(y, m)))


def _semimonthly_step(d: date) -> date:
    """Semimonthly runs on the 15th and on the last day of each month."""
    last = _last_day(d.year, d.month)
    if d.day < 15:
        return d.replace(day=15)
    if d.day < last:
        return d.replace(day=last)
    return add_months(d.replace(day=15), 1)


def next_due(d: date, frequency: str, interval: int = 1) -> date | None:
    """The due date after d, or None for a schedule that runs once."""
    if frequency == "once":
        return None
    days = {"daily": 1, "weekly": 7, "biweekly": 14}
    months = {"monthly": 1, "quarterly": 3, "semiannually": 6, "annually": 12}
    if frequency in days:
        return d + timedelta(days=days[frequency] * interval)
    if frequency in months:
        return add_months(d, months[frequency] * interval)
    if frequency == "semimonthly":
        for _ in range(interval):
            d = _semimonthly_step(d)
        return d
    raise LedgerError(f"'{frequency}' is not a frequency")


def _scheduler_audit(conn: sqlite3.Connection, owner: Owner, row_id: int, row_uuid: bytes,
                     action: str, ident: Identity, old: dict | None, new: dict | None) -> None:
    write_audit(conn, context="scheduler", table=owner.table, row_id=row_id,
                row_uuid=row_uuid, action=action, user_id=ident.user_id,
                installation_id=ident.installation_id, old=old, new=new)


def run_due_schedules(conn: sqlite3.Connection, ident: Identity,
                      today: date | None = None) -> list[dict]:
    """Make the allocation entries of every active, auto-entered schedule
    that has come due, and move each schedule's next due date past today.

    A schedule that has not run for several periods catches up: one entry per
    missed due date, each dated on its due date. Lines on archived categories
    are left out of the entry; if no line is left, no entry is made but the
    schedule still moves on. A schedule past its end date, or a "once"
    schedule that has run, is made inactive. Schedules that do not auto-enter
    are left due (reminders are not written yet).

    Runs only on the primary installation; elsewhere it does nothing.
    Returns one {"schedule", "date", "entry_id", "skipped"} per due date
    (entry_id None when no entry was made).
    """
    if not ident.is_primary:
        return []
    today = today or date.today()
    made: list[dict] = []
    with transaction(conn):
        due = conn.execute(
            "SELECT * FROM budget_schedules WHERE is_active = 1 AND auto_enter = 1"
            " AND next_due_date <= ? ORDER BY next_due_date, id",
            (today.isoformat(),)).fetchall()
        for sched in due:
            old = _snap(conn, SCHEDULE, sched["id"])
            lines = conn.execute(
                "SELECT l.account_id, l.amount, l.memo, p.path, p.is_archived"
                "  FROM budget_schedule_lines l JOIN v_account_paths p ON p.id = l.account_id"
                " WHERE l.budget_schedule_id = ? ORDER BY l.sort_order, l.id",
                (sched["id"],)).fetchall()
            keep = [ln for ln in lines if not ln["is_archived"]]
            skipped = [ln["path"] for ln in lines if ln["is_archived"]]
            end = date.fromisoformat(sched["end_date"]) if sched["end_date"] else None
            when: date | None = date.fromisoformat(sched["next_due_date"])
            active = True
            while when is not None and when <= today:
                if end is not None and when > end:
                    active = False
                    break
                entry_id = None
                if keep:
                    entry_id = _make_scheduled_entry(conn, sched, when, keep, ident)
                made.append({"schedule": sched["name"], "date": when.isoformat(),
                             "entry_id": entry_id, "skipped": skipped})
                nxt = next_due(when, sched["frequency"], sched["interval_count"])
                if nxt is None:
                    active = False
                    break
                when = nxt
            if when is not None and end is not None and when > end:
                active = False
            values = {"is_active": int(active)}
            if when is not None:
                values["next_due_date"] = when.isoformat()
            conn.execute(
                f"UPDATE budget_schedules SET {', '.join(f'{k} = ?' for k in values)},"
                " updated_by = ?, updated_at = ? WHERE id = ?",
                (*values.values(), ident.user_id, utc_now(), sched["id"]))
            new = _snap(conn, SCHEDULE, sched["id"])
            if new != old:
                _scheduler_audit(conn, SCHEDULE, sched["id"], sched["uuid"], "update", ident,
                                 old, new)
    return made


def _make_scheduled_entry(conn: sqlite3.Connection, sched: sqlite3.Row, when: date,
                          lines: list[sqlite3.Row], ident: Identity) -> int:
    row_uuid = new_uuid()
    now = utc_now()
    entry_id = conn.execute(
        "INSERT INTO budget_entries (uuid, entry_date, kind, memo, budget_schedule_id,"
        " created_by, created_at, updated_by, updated_at)"
        " VALUES (?, ?, 'allocation', ?, ?, ?, ?, ?, ?)",
        (row_uuid, when.isoformat(), sched["memo"], sched["id"], ident.user_id, now,
         ident.user_id, now)).lastrowid
    for ln in lines:
        _insert_line(conn, ENTRY, entry_id, ln["account_id"], ln["amount"], ln["memo"])
    _scheduler_audit(conn, ENTRY, entry_id, row_uuid, "insert", ident, None,
                     _snap(conn, ENTRY, entry_id))
    return entry_id
