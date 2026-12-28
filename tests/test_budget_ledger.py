"""The budget ledger and budget schedules as the UI changes them (budget.py)."""

import json
from dataclasses import replace

import pytest

from household_finance import budget, db
from household_finance.budget import ENTRY, SCHEDULE, EntryChange, LineChange, ScheduleChange
from household_finance.ledger import LedgerError, NotFound

from test_ledger import Books


@pytest.fixture
def books():
    conn = db.connect(":memory:")
    yield Books(conn)
    conn.close()


def stored_lines(conn, entry_id):
    return [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT account_id, amount, memo FROM budget_entry_lines WHERE budget_entry_id = ?"
        " ORDER BY sort_order, id", (entry_id,))]


def audit_rows(conn, table):
    return conn.execute("SELECT action, old_values, new_values FROM audit_log"
                        " WHERE table_name = ? ORDER BY id", (table,)).fetchall()


def new_entry(b, date="1/31/2026", kind="allocation", category="Groceries", amount="410"):
    return budget.create_entry(b.conn, EntryChange(date, kind, "January"),
                               LineChange(category, amount, ""), b.ident)


def test_amounts_are_shown_as_budgeted(books):
    b = books
    e = new_entry(b)
    budget.add_line(b.conn, ENTRY, e, LineChange("Salary", "5,000", "pay"), b.ident)
    # Stored with the sign of the actual amounts: expense +, income -.
    assert stored_lines(b.conn, e) == [(b.groceries, 41000, ""), (b.salary, -500000, "pay")]
    row = budget.list_entries(b.conn)["rows"][0]
    assert [(ln["category"], ln["amount"]) for ln in row["lines"]] == [
        ("Groceries", 41000), ("Salary", 500000)]
    assert (row["income"], row["spending"]) == (500000, 41000)
    assert (row["date"], row["kind"], row["memo"]) == ("2026-01-31", "allocation", "January")


def test_entry_changes_and_audit(books):
    b = books
    e = new_entry(b)
    budget.update_entry(b.conn, e, EntryChange(date="2/28/2026", kind="adjustment",
                                               memo=" Moved "), b.ident)
    row = budget.list_entries(b.conn)["rows"][0]
    assert (row["date"], row["kind"], row["memo"]) == ("2026-02-28", "adjustment", "Moved")
    actions = [r["action"] for r in audit_rows(b.conn, "budget_entries")]
    assert actions == ["insert", "update"]
    # Nothing changed: no audit row.
    budget.update_entry(b.conn, e, EntryChange(memo="Moved"), b.ident)
    assert len(audit_rows(b.conn, "budget_entries")) == 2
    with pytest.raises(LedgerError, match="allocation or an adjustment"):
        budget.update_entry(b.conn, e, EntryChange(kind="other"), b.ident)
    with pytest.raises(NotFound):
        budget.update_entry(b.conn, 999, EntryChange(memo="x"), b.ident)


def test_line_changes(books):
    b = books
    e = new_entry(b)
    line = budget.list_entries(b.conn)["rows"][0]["lines"][0]["id"]
    budget.update_line(b.conn, ENTRY, line, LineChange(amount="-50"), b.ident)
    assert stored_lines(b.conn, e) == [(b.groceries, -5000, "")]
    # A new category keeps the shown amount, so the stored sign follows its kind.
    budget.update_line(b.conn, ENTRY, line, LineChange(category="salary", memo="m"), b.ident)
    assert stored_lines(b.conn, e) == [(b.salary, 5000, "m")]
    old, new = (json.loads(v) for v in audit_rows(b.conn, "budget_entries")[-1][1:])
    assert old["lines"][0]["account"] == "Groceries" and new["lines"][0]["account"] == "Salary"


def test_categories_only_and_archived_kept(books):
    b = books
    with pytest.raises(LedgerError, match="is an account"):
        new_entry(b, category="Checking")
    with pytest.raises(LedgerError, match="no category named"):
        new_entry(b, category="Nothing")
    with pytest.raises(LedgerError, match="archived"):
        new_entry(b, category="Old Hobby")
    with pytest.raises(LedgerError, match="needs a category"):
        new_entry(b, category="")
    e = new_entry(b)
    # A line already on an archived category keeps it, and can still change.
    b.conn.execute("INSERT INTO budget_entry_lines (uuid, budget_entry_id, account_id, amount)"
                   " VALUES (randomblob(16), ?, ?, 100)", (e, b.old))
    line = b.conn.execute("SELECT id FROM budget_entry_lines WHERE account_id = ?",
                          (b.old,)).fetchone()[0]
    budget.update_line(b.conn, ENTRY, line, LineChange(category="Old Hobby", amount="2"),
                       b.ident)
    assert stored_lines(b.conn, e)[-1] == (b.old, 200, "")
    with pytest.raises(LedgerError, match="archived"):
        budget.duplicate_entry(b.conn, e, b.ident)
    assert budget.list_entries(b.conn)["rows"][0]["lines"][-1]["archived"] is True
    assert "Old Hobby" not in [c["path"] for c in budget.budget_categories(b.conn)]
    assert "Checking" not in [c["path"] for c in budget.budget_categories(b.conn)]


def test_delete_lines_and_entries(books):
    b = books
    e = new_entry(b)
    second = budget.add_line(b.conn, ENTRY, e, LineChange("Auto", "20", ""), b.ident)
    budget.delete_line(b.conn, ENTRY, second, b.ident)
    only = budget.list_entries(b.conn)["rows"][0]["lines"][0]["id"]
    with pytest.raises(LedgerError, match="only line"):
        budget.delete_line(b.conn, ENTRY, only, b.ident)
    budget.delete_entry(b.conn, e, b.ident)
    assert budget.list_entries(b.conn)["total"] == 0
    assert b.conn.execute("SELECT count(*) FROM budget_entry_lines").fetchone()[0] == 0
    assert audit_rows(b.conn, "budget_entries")[-1]["action"] == "delete"


def test_duplicate_entry(books):
    b = books
    e = new_entry(b)
    budget.add_line(b.conn, ENTRY, e, LineChange("Auto", "20", "x"), b.ident)
    copy = budget.duplicate_entry(b.conn, e, b.ident)
    assert stored_lines(b.conn, copy) == stored_lines(b.conn, e)
    rows = budget.list_entries(b.conn)["rows"]
    assert [r["id"] for r in rows] == [e, copy]


def test_entries_page_newest_last(books):
    b = books
    ids = [new_entry(b, date=f"{m}/1/2026") for m in (3, 1, 2)]
    page = budget.list_entries(b.conn, limit=2)
    assert page["total"] == 3
    assert [r["date"] for r in page["rows"]] == ["2026-02-01", "2026-03-01"]
    assert [r["id"] for r in budget.list_entries(b.conn, limit=2, offset=2)["rows"]] == [ids[1]]


def test_satellite_cannot_change_the_budget(books):
    b = books
    e = new_entry(b)
    satellite = replace(b.ident, is_primary=False)
    with pytest.raises(LedgerError, match="primary"):
        budget.update_entry(b.conn, e, EntryChange(memo="x"), satellite)
    with pytest.raises(LedgerError, match="primary"):
        budget.create_schedule(b.conn, ScheduleChange(name="s", next_due_date="1/1/2027"),
                               satellite)


def test_schedules(books):
    b = books
    e = new_entry(b)
    budget.add_line(b.conn, ENTRY, e, LineChange("Groceries", "15", ""), b.ident)
    budget.add_line(b.conn, ENTRY, e, LineChange("Salary", "1000", ""), b.ident)
    b.conn.execute("INSERT INTO budget_entry_lines (uuid, budget_entry_id, account_id, amount)"
                   " VALUES (randomblob(16), ?, ?, 100)", (e, b.old))
    made = budget.create_schedule(
        b.conn, ScheduleChange(name="Monthly budget", next_due_date="2/28/2026"), b.ident,
        from_entry_id=e)
    assert made["skipped"] == ["Old Hobby"]
    [s] = budget.list_schedules(b.conn)
    assert (s["name"], s["frequency"], s["next_due_date"], s["auto_enter"]) == (
        "Monthly budget", "monthly", "2026-02-28", True)
    # Two Groceries lines became one.
    assert [(ln["category"], ln["amount"]) for ln in s["lines"]] == [
        ("Groceries", 42500), ("Salary", 100000)]
    with pytest.raises(LedgerError, match="already has a line"):
        budget.add_line(b.conn, SCHEDULE, s["id"], LineChange("groceries", "1", ""), b.ident)
    salary_line = s["lines"][1]["id"]
    with pytest.raises(LedgerError, match="already has a line"):
        budget.update_line(b.conn, SCHEDULE, salary_line, LineChange("Groceries"), b.ident)
    budget.update_schedule(b.conn, s["id"], ScheduleChange(
        frequency="quarterly", interval_count=2, end_date="12/31/2027", auto_enter=False,
        is_active=False, memo="m"), b.ident)
    [s] = budget.list_schedules(b.conn)
    assert (s["frequency"], s["interval_count"], s["end_date"], s["auto_enter"],
            s["is_active"], s["memo"]) == ("quarterly", 2, "2027-12-31", False, False, "m")
    budget.update_schedule(b.conn, s["id"], ScheduleChange(end_date=""), b.ident)
    assert budget.list_schedules(b.conn)[0]["end_date"] is None
    with pytest.raises(LedgerError, match="frequency"):
        budget.update_schedule(b.conn, s["id"], ScheduleChange(frequency="hourly"), b.ident)
    with pytest.raises(LedgerError, match="name"):
        budget.update_schedule(b.conn, s["id"], ScheduleChange(name=" "), b.ident)
    # A schedule may lose all its lines.
    for ln in s["lines"]:
        budget.delete_line(b.conn, SCHEDULE, ln["id"], b.ident)
    budget.delete_schedule(b.conn, s["id"], b.ident)
    assert budget.list_schedules(b.conn) == []
    # Created; settings; end date; two lines deleted; deleted. Refused changes
    # leave no audit row.
    assert [r["action"] for r in audit_rows(b.conn, "budget_schedules")] == [
        "insert", "update", "update", "update", "update", "delete"]


def test_new_schedule_needs_name_and_date(books):
    b = books
    with pytest.raises(LedgerError, match="next due date"):
        budget.create_schedule(b.conn, ScheduleChange(name="x"), b.ident)
    with pytest.raises(LedgerError, match="name"):
        budget.create_schedule(b.conn, ScheduleChange(next_due_date="1/1/2027"), b.ident)


# -- running schedules -----------------------------------------------------------

from datetime import date

from household_finance.identity import Identity


def monthly(b, due="1/31/2026", **kw):
    s = budget.create_schedule(b.conn, ScheduleChange(name="Monthly budget", memo="Budget",
                                                      next_due_date=due, **kw), b.ident)["id"]
    budget.add_line(b.conn, SCHEDULE, s, LineChange("Groceries", "410", "food"), b.ident)
    budget.add_line(b.conn, SCHEDULE, s, LineChange("Salary", "5000", ""), b.ident)
    return s


def schedule_row(b, s):
    return b.conn.execute("SELECT next_due_date, is_active FROM budget_schedules WHERE id = ?",
                          (s,)).fetchone()


@pytest.mark.parametrize("start, freq, n, expected", [
    ("2026-01-31", "monthly", 1, ["2026-02-28", "2026-03-31", "2026-04-30"]),
    ("2026-01-30", "monthly", 1, ["2026-02-28", "2026-03-31", "2026-04-30"]),
    ("2026-01-15", "monthly", 1, ["2026-02-15", "2026-03-15", "2026-04-15"]),
    ("2026-11-30", "quarterly", 1, ["2027-02-28", "2027-05-31", "2027-08-31"]),
    ("2026-01-31", "monthly", 2, ["2026-03-31", "2026-05-31", "2026-07-31"]),
    ("2026-02-10", "semimonthly", 1, ["2026-02-15", "2026-02-28", "2026-03-15"]),
    ("2026-01-01", "biweekly", 1, ["2026-01-15", "2026-01-29", "2026-02-12"]),
    ("2024-02-29", "annually", 1, ["2025-02-28", "2026-02-28", "2027-02-28"]),
])
def test_next_due(start, freq, n, expected):
    d, got = date.fromisoformat(start), []
    for _ in expected:
        d = budget.next_due(d, freq, n)
        got.append(d.isoformat())
    assert got == expected
    assert budget.next_due(d, "once") is None


def test_due_schedule_makes_entries_for_each_missed_month(books):
    b = books
    s = monthly(b)
    # Opened Apr 29: Jan 31, Feb 28 and Mar 31 have come due; Apr 30 has not.
    made = budget.run_due_schedules(b.conn, b.ident, date(2026, 4, 29))
    assert [m["date"] for m in made] == ["2026-01-31", "2026-02-28", "2026-03-31"]
    assert tuple(schedule_row(b, s)) == ("2026-04-30", 1)
    rows = budget.list_entries(b.conn)["rows"]
    assert [(r["date"], r["kind"], r["memo"], r["schedule"]) for r in rows] == [
        (d, "allocation", "Budget", "Monthly budget")
        for d in ("2026-01-31", "2026-02-28", "2026-03-31")]
    assert stored_lines(b.conn, rows[0]["id"]) == [(b.groceries, 41000, "food"),
                                                   (b.salary, -500000, "")]
    # Opened again the same day: nothing more.
    assert budget.run_due_schedules(b.conn, b.ident, date(2026, 4, 29)) == []
    # Opened on the last day of the month: that month's entry is made.
    made = budget.run_due_schedules(b.conn, b.ident, date(2026, 4, 30))
    assert [m["date"] for m in made] == ["2026-04-30"]
    assert schedule_row(b, s)[0] == "2026-05-31"
    ctx = b.conn.execute("SELECT DISTINCT context FROM audit_log"
                         " WHERE table_name = 'budget_entries'").fetchall()
    assert [r[0] for r in ctx] == ["scheduler"]
    old, new = (json.loads(v) for v in audit_rows(b.conn, "budget_schedules")[-1][1:])
    assert (old["next_due_date"], new["next_due_date"]) == ("2026-04-30", "2026-05-31")


def test_schedules_not_run(books):
    b = books
    inactive = monthly(b, is_active=False)
    manual = budget.create_schedule(b.conn, ScheduleChange(
        name="Remind", next_due_date="1/31/2026", auto_enter=False), b.ident)["id"]
    budget.add_line(b.conn, SCHEDULE, manual, LineChange("Auto", "10", ""), b.ident)
    assert budget.run_due_schedules(b.conn, b.ident, date(2026, 6, 1)) == []
    assert schedule_row(b, inactive)[0] == "2026-01-31"
    assert schedule_row(b, manual)[0] == "2026-01-31"
    # Satellites never run schedules.
    s = monthly(b)
    satellite = Identity(b.ident.installation_id, False, b.ident.user_id, b.ident.user_name)
    assert budget.run_due_schedules(b.conn, satellite, date(2026, 6, 1)) == []
    assert schedule_row(b, s)[0] == "2026-01-31"


def test_end_date_and_once(books):
    b = books
    s = monthly(b, end_date="3/15/2026")
    once = budget.create_schedule(b.conn, ScheduleChange(
        name="Bonus", next_due_date="2/1/2026", frequency="once"), b.ident)["id"]
    budget.add_line(b.conn, SCHEDULE, once, LineChange("Auto", "10", ""), b.ident)
    made = budget.run_due_schedules(b.conn, b.ident, date(2026, 6, 1))
    assert sorted((m["schedule"], m["date"]) for m in made) == [
        ("Bonus", "2026-02-01"), ("Monthly budget", "2026-01-31"),
        ("Monthly budget", "2026-02-28")]
    assert tuple(schedule_row(b, s)) == ("2026-03-31", 0)
    assert tuple(schedule_row(b, once)) == ("2026-02-01", 0)
    assert budget.run_due_schedules(b.conn, b.ident, date(2026, 7, 1)) == []


def test_archived_category_lines_are_left_out(books):
    b = books
    s = monthly(b)
    b.conn.execute("UPDATE accounts SET is_archived = 1, archived_at = CURRENT_TIMESTAMP WHERE id = ?", (b.groceries,))
    made = budget.run_due_schedules(b.conn, b.ident, date(2026, 1, 31))
    assert made[0]["skipped"] == ["Groceries"]
    assert stored_lines(b.conn, made[0]["entry_id"]) == [(b.salary, -500000, "")]
    # Nothing left to allocate: no entry, but the schedule still moves on.
    b.conn.execute("UPDATE accounts SET is_archived = 1, archived_at = CURRENT_TIMESTAMP WHERE id = ?", (b.salary,))
    made = budget.run_due_schedules(b.conn, b.ident, date(2026, 2, 28))
    assert made[0]["entry_id"] is None
    assert schedule_row(b, s)[0] == "2026-03-31"
    assert budget.list_entries(b.conn)["total"] == 1
