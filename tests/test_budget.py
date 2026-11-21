import sqlite3
import uuid

import pytest

from household_finance import db
from household_finance.qif import build_plan, read_qif_file
from household_finance.qif.writer import import_plan, rollback_batch

from test_db_import import FIXTURE


def u():
    return uuid.uuid4().bytes


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def add_account(conn, name, kind, subtype="category"):
    return conn.execute(
        "INSERT INTO accounts (uuid, name, name_key, kind, subtype) VALUES (?, ?, ?, ?, ?)",
        (u(), name, name.lower(), kind, subtype)).lastrowid


def add_transaction(conn, date, *splits):
    txn = conn.execute("INSERT INTO transactions (uuid, txn_date) VALUES (?, ?)",
                       (u(), date)).lastrowid
    for account_id, amount in splits:
        conn.execute("INSERT INTO splits (uuid, transaction_id, account_id, txn_date, amount)"
                     " VALUES (?, ?, ?, ?, ?)", (u(), txn, account_id, date, amount))


def add_budget_entry(conn, date, kind, *lines):
    entry = conn.execute("INSERT INTO budget_entries (uuid, entry_date, kind) VALUES (?, ?, ?)",
                         (u(), date, kind)).lastrowid
    for account_id, amount in lines:
        conn.execute("INSERT INTO budget_entry_lines (uuid, budget_entry_id, account_id, amount)"
                     " VALUES (?, ?, ?, ?)", (u(), entry, account_id, amount))
    return entry


def budget_vs_actual(conn, date_from, date_to):
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT account_id, SUM(budgeted), SUM(actual) FROM v_budget_activity"
        " WHERE activity_date BETWEEN ? AND ? GROUP BY account_id", (date_from, date_to))}


@pytest.fixture
def books(conn):
    ids = {
        "checking": add_account(conn, "Checking", "asset", "checking"),
        "groceries": add_account(conn, "Groceries", "expense"),
        "vacation": add_account(conn, "Vacation", "expense"),
        "salary": add_account(conn, "Salary", "income"),
    }
    g, v, s, c = ids["groceries"], ids["vacation"], ids["salary"], ids["checking"]
    for month in ("2026-09", "2026-10"):
        add_budget_entry(conn, f"{month}-30", "allocation", (g, 41000), (v, 33000), (s, -500000))
    add_transaction(conn, "2026-09-15", (c, -45000), (g, 45000))
    add_transaction(conn, "2026-10-15", (c, -30000), (g, 30000))
    add_transaction(conn, "2026-10-29", (c, 500000), (s, -500000))
    return ids


def test_budget_vs_actual_for_any_range(conn, books):
    g, v, s, c = books["groceries"], books["vacation"], books["salary"], books["checking"]
    both_months = budget_vs_actual(conn, "2026-09-01", "2026-10-31")
    assert both_months[g] == (82000, 75000)      # $70 under budget overall
    assert both_months[v] == (66000, 0)          # unspent budget carries forward
    assert both_months[s] == (-1000000, -500000)  # one paycheck short
    assert c not in both_months                  # real accounts are not budget activity
    assert budget_vs_actual(conn, "2026-09-01", "2026-09-30")[g] == (41000, 45000)


def test_budget_entries_leave_the_books_alone(conn, books):
    balances = dict(conn.execute("SELECT account_id, balance FROM v_account_balances"))
    assert balances[books["groceries"]] == 75000
    assert balances[books["vacation"]] == 0
    assert conn.execute("SELECT count(*) FROM v_unbalanced_transactions").fetchone()[0] == 0


def test_adjustments_change_all_time_over_under(conn, books):
    g, v = books["groceries"], books["vacation"]
    all_time = lambda: budget_vs_actual(conn, "0000-01-01", "9999-12-31")  # noqa: E731
    assert all_time()[g] == (82000, 75000)
    # Move $100 of Vacation budget to Groceries (nets to zero) ...
    add_budget_entry(conn, "2026-11-01", "adjustment", (v, -10000), (g, 10000))
    # ... then zero Vacation's all-time over/under, removing budget overall.
    actual_minus_budgeted = all_time()[v][1] - all_time()[v][0]
    add_budget_entry(conn, "2026-11-02", "adjustment", (v, actual_minus_budgeted))
    assert all_time()[g] == (92000, 75000)
    assert all_time()[v] == (0, 0)


def test_budget_constraints(conn, books):
    with pytest.raises(sqlite3.IntegrityError):  # unknown kind
        add_budget_entry(conn, "2026-11-01", "reset")
    with pytest.raises(sqlite3.IntegrityError):  # budget history protects the category
        conn.execute("DELETE FROM accounts WHERE id = ?", (books["vacation"],))
    schedule = conn.execute(
        "INSERT INTO budget_schedules (uuid, name, frequency, next_due_date)"
        " VALUES (?, 'Monthly budget', 'monthly', '2026-11-30')", (u(),)).lastrowid
    line = ("INSERT INTO budget_schedule_lines (budget_schedule_id, account_id, amount)"
            " VALUES (?, ?, 41000)")
    conn.execute(line, (schedule, books["groceries"]))
    with pytest.raises(sqlite3.IntegrityError):  # one line per category per schedule
        conn.execute(line, (schedule, books["groceries"]))


def test_rollback_keeps_categories_with_budget_entries(conn):
    result = import_plan(conn, build_plan(read_qif_file(FIXTURE)), file_name="sample.qif")
    groceries = conn.execute("SELECT id FROM accounts WHERE name = 'Groceries'").fetchone()[0]
    add_budget_entry(conn, "2026-03-31", "allocation", (groceries, 41000))
    assert "account 'Groceries'" in rollback_batch(conn, result.batch_id).kept
