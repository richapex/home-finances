import sqlite3
import uuid
from datetime import date
from decimal import Decimal

import pytest

from household_finance import db
from household_finance.qif import build_plan, read_qif_file
from household_finance.qif.__main__ import main
from household_finance.qif.budget import BudgetOptionError, BudgetOptions, next_month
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


# -- QIF budget conversion ---------------------------------------------------------

BUDGET_FIXTURE = FIXTURE.parent / "budget.qif"
OPTIONS = BudgetOptions("Budget", "Budget offset", ("Budget Distribution",), ("Retired",),
                        monthly_schedule=True)
D = Decimal


@pytest.fixture(scope="module")
def budget_plan():
    return build_plan(read_qif_file(BUDGET_FIXTURE), budget=OPTIONS)


def entry_lines(entry):
    return {ln.account: ln.amount for ln in entry.lines}


def test_budget_entries_from_budget_account(budget_plan):
    entries = [(e.date, e.kind, e.memo, entry_lines(e)) for e in budget_plan.budget_entries]
    assert entries == [
        (date(2026, 1, 1), "adjustment", "Opening Categories", {"Old Hobby": D("100.00")}),
        (date(2026, 1, 31), "allocation", "Budget Distribution 1; Budget Distribution 2",
         {"Groceries": D("500.00"), "CarSav": D("200.00")}),
        (date(2026, 2, 28), "allocation", "Budget Distribution 1; Budget Distribution 2",
         {"Groceries": D("520.00"), "CarSav": D("200.00")}),
        (date(2026, 3, 1), "adjustment", "Zero Unused Category totals",
         {"Old Hobby": D("-100.00")}),
        (date(2026, 3, 5), "adjustment", "Category Reallocation",
         {"Groceries": D("-50.00"), "CarSav": D("50.00")}),
        (date(2026, 3, 20), "adjustment", "Stock Donation",
         {"Charity": D("-250.00"), "CarSav": D("250.00")}),
    ]


def test_real_transactions_through_budget_account(budget_plan):
    real = {t.date: (t.payee, {s.account: s.amount for s in t.splits})
            for t in budget_plan.transactions if t.date >= date(2026, 3, 1)}
    # Clearing pair merged into one real donation; mixed one keeps its real part.
    assert real == {
        date(2026, 3, 10): ("Church", {"Stock": D("-300.00"), "Charity": D("300.00")}),
        date(2026, 3, 20): ("Stock Donation", {"Stock": D("-400.00"), "Salary": D("400.00")}),
    }
    assert not any(s.account in ("Budget", "Budget offset")
                   for t in budget_plan.transactions for s in t.splits)
    assert len(budget_plan.budget_review) == 3  # dropped opening, merge, split-off


def test_accounts_after_budget_conversion(budget_plan):
    accounts = {a.path: a.archived for a in budget_plan.accounts.values()}
    assert "Budget" not in accounts and "Budget offset" not in accounts
    assert "Retired" not in accounts
    assert accounts["Old Hobby"] is True
    assert accounts["Groceries"] is False


def test_budget_schedule_from_latest_allocation(budget_plan):
    s = budget_plan.budget_schedule
    assert (s.name, s.frequency, s.next_due_date) == ("Monthly budget", "monthly",
                                                      date(2026, 3, 31))
    assert entry_lines(s) == {"Groceries": D("520.00"), "CarSav": D("200.00")}
    assert next_month(date(2026, 1, 31)) == date(2026, 2, 28)
    assert next_month(date(2026, 1, 15)) == date(2026, 2, 15)
    assert next_month(date(2026, 12, 31)) == date(2027, 1, 31)


def test_bad_budget_options():
    qif = read_qif_file(BUDGET_FIXTURE)
    for opts in (BudgetOptions("Nope"), BudgetOptions("Groceries"),
                 BudgetOptions("Budget", "Checking"),
                 BudgetOptions("Budget", archive_parents=("Nope",))):
        with pytest.raises(BudgetOptionError):
            build_plan(qif, budget=opts)


def test_budget_import_and_rollback(conn, budget_plan):
    result = import_plan(conn, budget_plan, file_name="budget.qif")
    assert (result.budget_entries_inserted, result.budget_schedules_created) == (6, 1)
    all_time = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT ap.path, SUM(budgeted), SUM(actual) FROM v_budget_activity v"
        " JOIN v_account_paths ap ON ap.id = v.account_id GROUP BY ap.path")}
    assert all_time["Groceries"] == (97000, 21000)
    assert all_time["CarSav"] == (70000, 0)
    assert all_time["Old Hobby"] == (0, 0)
    archived = conn.execute("SELECT is_archived, parent_id FROM accounts"
                            " WHERE name = 'Old Hobby'").fetchone()
    assert tuple(archived) == (1, None)
    sched = conn.execute("SELECT next_due_date, (SELECT SUM(amount) FROM"
                         " budget_schedule_lines) FROM budget_schedules").fetchone()
    assert tuple(sched) == ("2026-03-31", 72000)
    assert conn.execute("SELECT count(*) FROM audit_log WHERE table_name IN"
                        " ('budget_entries', 'budget_schedules')").fetchone()[0] == 7

    rb = rollback_batch(conn, result.batch_id)
    assert (rb.budget_entries_deleted, rb.budget_schedules_deleted) == (6, 1)
    for table in ("budget_entries", "budget_entry_lines", "budget_schedules",
                  "budget_schedule_lines", "transactions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 2  # seed only


def test_cli_budget_options(tmp_path, capsys):
    args = ["report", str(BUDGET_FIXTURE), "--budget-account", "Budget",
            "--budget-offset", "Budget offset", "--allocation-payee", "Budget Distribution",
            "--archive-parent", "Retired", "--budget-schedule"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "BUDGET CONVERSION" in out and "allocation entries:          2" in out
    assert main(["report", str(BUDGET_FIXTURE), "--archive-parent", "Retired"]) == 1
    assert "need --budget-account" in capsys.readouterr().err
