"""Budget vs. actual (reports.py) and its API."""

import pytest
from fastapi.testclient import TestClient

from household_finance import budget, db, reports
from household_finance.budget import ENTRY, EntryChange, LineChange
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
