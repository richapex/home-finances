"""The budget reports (reports.py) and their API."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from household_finance import budget, db, reports
from household_finance.budget import ENTRY, SCHEDULE, EntryChange, LineChange, ScheduleChange
from household_finance.ledger import LedgerError
from household_finance.web.server import HOST, create_app

from test_ledger import Books, add_transaction, u


@pytest.fixture
def books():
    conn = db.connect(":memory:")
    yield Books(conn)
    conn.close()


def allocate(b, date, *lines):
    """A budget entry with (category, amount) lines, amounts as shown."""
    (cat, amount), *rest = lines
    e = budget.create_entry(b.conn, EntryChange(date, "allocation", ""),
                            LineChange(cat, amount, ""), b.ident)
    for cat, amount in rest:
        budget.add_line(b.conn, ENTRY, e, LineChange(cat, amount, ""), b.ident)
    return e


def child(conn, parent, name, kind="expense", archived=False):
    return conn.execute(
        "INSERT INTO accounts (uuid, parent_id, name, name_key, kind, subtype, is_archived,"
        " archived_at) VALUES (?, ?, ?, ?, ?, 'category', ?, ?)",
        (u(), parent, name, name.lower(), kind, int(archived),
         "2026-01-01 00:00:00" if archived else None)).lastrowid


def by_path(report):
    return {r["path"]: r for s in report["sections"] for r in s["rows"]}


def test_all_time_budget_vs_actual(books):
    b = books
    allocate(b, "1/1/2026", ("Groceries", "150"), ("Salary", "1,200"), ("Auto", "30"))
    rep = reports.budget_vs_actual(b.conn, date_to="2026-12-31")
    assert rep["from"] is None and rep["to"] == "2026-12-31"
    rows = by_path(rep)
    # Groceries: 50 + 60 + 25 spent against 150 budgeted.
    assert (rows["Groceries"]["budgeted"], rows["Groceries"]["actual"]) == (15000, 13500)
    # Income is shown positive: 1,000 received against 1,200 expected.
    assert (rows["Salary"]["budgeted"], rows["Salary"]["actual"]) == (120000, 100000)
    income, spending = rep["sections"]
    assert [r["path"] for r in income["rows"]] == ["Salary"]
    assert (spending["budgeted"], spending["actual"]) == (18000, 17500)
    assert rep["net"] == {"budgeted": 120000 - 18000, "actual": 100000 - 17500}
    # Uncategorized and other categories are listed even with nothing in them.
    assert rows["Uncategorized"]["actual"] == 0


def test_date_range_is_inclusive(books):
    b = books
    allocate(b, "1/1/2026", ("Groceries", "100"))
    allocate(b, "2/1/2026", ("Groceries", "100"))
    rows = by_path(reports.budget_vs_actual(b.conn, "1/5/2026", "1/7/2026"))
    # The 1/5 and 1/7 groceries; neither allocation.
    assert (rows["Groceries"]["budgeted"], rows["Groceries"]["actual"]) == (0, 11000)
    rows = by_path(reports.budget_vs_actual(b.conn, "2026-02-01", "2026-02-01"))
    assert (rows["Groceries"]["budgeted"], rows["Groceries"]["actual"]) == (10000, 0)
    with pytest.raises(LedgerError, match="after its end"):
        reports.budget_vs_actual(b.conn, "2/1/2026", "1/1/2026")
    with pytest.raises(LedgerError, match="not a date"):
        reports.budget_vs_actual(b.conn, "soon")


def test_parents_include_their_subcategories(books):
    b = books
    fuel = child(b.conn, b.auto, "Fuel")
    add_transaction(b.conn, "2026-01-10", (b.checking, -3000), (fuel, 3000))
    allocate(b, "1/1/2026", ("Auto:Fuel", "50"), ("Auto", "10"))
    rep = reports.budget_vs_actual(b.conn, date_to="2026-12-31")
    rows = by_path(rep)
    auto = rows["Auto"]
    assert auto["has_children"] and not rows["Auto:Fuel"]["has_children"]
    assert (auto["budgeted"], auto["actual"]) == (6000, 7000)
    assert (auto["own_budgeted"], auto["own_actual"]) == (1000, 4000)
    names = [r["path"] for r in rep["sections"][1]["rows"]]
    assert names.index("Auto:Fuel") == names.index("Auto") + 1
    assert rows["Auto:Fuel"]["depth"] == 1
    # Totals count each amount once.
    assert rep["sections"][1]["actual"] == 17500 + 3000


def test_archived_categories_are_left_out_but_counted(books):
    b = books
    add_transaction(b.conn, "2026-01-12", (b.checking, -700), (b.old, 700))
    hobby_sub = child(b.conn, b.groceries, "Old snacks", archived=True)
    add_transaction(b.conn, "2026-01-13", (b.checking, -300), (hobby_sub, 300))
    rep = reports.budget_vs_actual(b.conn, date_to="2026-12-31")
    rows = by_path(rep)
    assert "Old Hobby" not in rows and "Groceries:Old snacks" not in rows
    assert rows["Groceries"]["actual"] == 13500   # without its archived child
    spending = rep["sections"][1]
    assert spending["archived"] == {"count": 2, "budgeted": 0, "actual": 1000}
    # The totals still count them.
    assert spending["actual"] == 13500 + 4000 + 1000
    rep = reports.budget_vs_actual(b.conn, date_to="2026-12-31", include_archived=True)
    rows = by_path(rep)
    assert rows["Old Hobby"]["archived"] and rows["Old Hobby"]["actual"] == 700
    assert rows["Groceries"]["actual"] == 13800
    assert rep["sections"][1]["archived"] == {"count": 0, "budgeted": 0, "actual": 0}
    assert rep["sections"][1]["actual"] == 13500 + 4000 + 1000


def test_budget_report_api(tmp_path):
    path = tmp_path / "books.sqlite"
    conn = db.connect(path)
    b = Books(conn)
    allocate(b, "1/1/2026", ("Groceries", "150"))
    conn.close()
    client = TestClient(create_app(path), base_url=f"http://{HOST}:8123")
    resp = client.get("/api/reports/budget", params={"from": "1/1/2026", "to": "1/31/2026"})
    assert resp.status_code == 200
    rep = resp.json()
    assert (rep["from"], rep["to"]) == ("2026-01-01", "2026-01-31")
    assert by_path(rep)["Groceries"]["budgeted"] == 15000
    assert "Old Hobby" in by_path(client.get("/api/reports/budget?archived=true").json())
    resp = client.get("/api/reports/budget", params={"from": "x"})
    assert resp.status_code == 409 and "not a date" in resp.json()["detail"]


# -- budget status --------------------------------------------------------------

def schedule(b, *lines, **values):
    """A budget schedule with (category, amount) lines, amounts as shown."""
    values = {"name": "Budget", "frequency": "monthly", "next_due_date": "2026-12-31", **values}
    s = budget.create_schedule(b.conn, ScheduleChange(**values), b.ident)["id"]
    for cat, amount in lines:
        budget.add_line(b.conn, SCHEDULE, s, LineChange(cat, amount, ""), b.ident)
    return s


def status_rows(rep):
    return {r["path"]: r for s in rep["sections"] for r in s["rows"]}


TODAY = date(2026, 12, 30)


def test_status_merges_only_unlisted_subcategories(books):
    b = books
    fuel = child(b.conn, b.auto, "Fuel")
    tires = child(b.conn, b.auto, "Tires", archived=True)
    snow = child(b.conn, tires, "Snow")
    add_transaction(b.conn, "2026-01-10", (b.checking, -3000), (fuel, 3000))
    add_transaction(b.conn, "2026-01-11", (b.checking, -500), (tires, 500))
    add_transaction(b.conn, "2026-01-12", (b.checking, -200), (snow, 200))
    allocate(b, "1/1/2026", ("Auto", "100"), ("Auto:Fuel", "20"))
    schedule(b, ("Auto", "100"), ("Auto:Fuel", "20"))
    rep = reports.budget_status(b.conn, TODAY)
    rows = status_rows(rep)
    assert list(rows) == ["Auto", "Auto:Fuel"]   # Groceries has no allocation
    auto = rows["Auto"]
    assert (auto["monthly"], auto["annual"]) == (10000, 120000)
    assert auto["merged"] == ["Auto:Tires", "Auto:Tires:Snow"]
    assert auto["actual"] == 4000 + 500 + 200
    assert auto["remaining"] == 10000 - 4700      # under budget: positive
    assert rows["Auto:Fuel"]["actual"] == 3000
    assert rows["Auto:Fuel"]["remaining"] == -1000   # over budget: negative
    [section] = rep["sections"]
    assert (section["monthly"], section["annual"], section["actual"], section["remaining"]) \
        == (12000, 144000, 7700, 4300)


def test_status_dates(books):
    b = books
    for day, cents in (("2025-12-30", 100), ("2025-12-31", 20), ("2026-12-30", 3),
                       ("2026-12-31", 5000)):
        add_transaction(b.conn, day, (b.checking, -cents), (b.auto, cents))
    schedule(b, ("Auto", "10"))
    rep = reports.budget_status(b.conn, TODAY)
    assert (rep["from"], rep["to"]) == ("2025-12-31", "2026-12-30")
    row = status_rows(rep)["Auto"]
    # The books' own 40.00, and only the 12 months ending today.
    assert row["actual"] == 4000 + 23
    # All time, but nothing after today.
    assert row["remaining"] == -(4000 + 123)


def test_status_uses_only_running_schedules(books):
    b = books
    schedule(b, ("Groceries", "100"))
    schedule(b, ("Groceries", "30"), frequency="quarterly")
    schedule(b, ("Auto", "50"), is_active=False)
    schedule(b, ("Auto", "50"), frequency="once")
    schedule(b, ("Auto", "50"), end_date="2026-11-30")
    schedule(b, ("Salary", "1,000"))
    allocate(b, "1/1/2026", ("Salary", "1,200"))
    rows = status_rows(reports.budget_status(b.conn, TODAY))
    assert set(rows) == {"Groceries", "Salary"}
    assert (rows["Groceries"]["monthly"], rows["Groceries"]["annual"]) == (11000, 132000)
    # Income is shown positive; short of what was expected is negative.
    assert (rows["Salary"]["monthly"], rows["Salary"]["actual"]) == (100000, 100000)
    assert rows["Salary"]["remaining"] == -20000


def test_budget_status_api(tmp_path):
    path = tmp_path / "books.sqlite"
    conn = db.connect(path)
    schedule(Books(conn), ("Groceries", "150"), next_due_date="2099-12-31")
    conn.close()
    client = TestClient(create_app(path), base_url=f"http://{HOST}:8123")
    rep = client.get("/api/reports/budget-status").json()
    assert status_rows(rep)["Groceries"]["monthly"] == 15000
