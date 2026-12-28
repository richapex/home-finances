import pytest
from fastapi.testclient import TestClient

from household_finance import db
from household_finance.web.server import HOST, bind_socket, create_app

from test_ledger import Books


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "books.sqlite"


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path), base_url=f"http://{HOST}:8123")


@pytest.fixture
def books(db_path):
    conn = db.connect(db_path)
    yield Books(conn)
    conn.close()


def test_bind_socket_uses_localhost_and_an_unused_port():
    sock = bind_socket()
    try:
        host, port = sock.getsockname()
        assert host == "127.0.0.1"
        assert port != 0
    finally:
        sock.close()


def test_serves_index_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "<title>Household Finance</title>" in resp.text
    assert resp.headers["cache-control"] == "no-store"


def test_api_status(client):
    resp = client.get("/api/status")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_localhost_name_is_accepted(client):
    resp = client.get("/", headers={"Host": "localhost:8123"})
    assert resp.status_code == 200


def test_other_host_names_are_refused(client):
    resp = client.get("/", headers={"Host": "evil.example:8123"})
    assert resp.status_code == 400


def test_missing_file_is_404(client):
    assert client.get("/no-such-file.html").status_code == 404


def test_api_docs_are_off_by_default(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_api_docs_can_be_turned_on(db_path):
    client = TestClient(create_app(db_path, api_docs=True), base_url=f"http://{HOST}")
    assert client.get("/docs").status_code == 200


def test_new_database_is_created_with_a_user(client, db_path):
    assert db_path.exists()
    session = client.get("/api/session").json()
    assert session["database"] == "books.sqlite"
    assert session["is_primary"] is True
    assert session["user"]


def test_ui_files_are_served(client):
    assert client.get("/app.js").status_code == 200
    assert client.get("/app.css").status_code == 200


def test_accounts_register_and_choices(books, client):
    accounts = client.get("/api/accounts").json()
    assert [a["path"] for a in accounts] == ["Checking", "Visa"]
    reg = client.get(f"/api/accounts/{books.checking}/register?limit=2").json()
    assert reg["total"] == 3 and len(reg["rows"]) == 2
    assert "Groceries" in client.get("/api/choices").json()["categories"]
    assert client.get("/api/accounts/9999/register").status_code == 404


def test_patch_transaction(books, client):
    resp = client.patch(f"/api/transactions/{books.food}",
                        json={"account_id": books.checking, "payment": "12.34"})
    assert resp.status_code == 200
    assert books.splits(books.food)[books.checking] == (-1234, "uncleared")


def test_patch_that_breaks_a_rule_is_a_conflict(books, client):
    resp = client.patch(f"/api/transactions/{books.paycheck}",
                        json={"account_id": books.checking, "date": "1/2/2026"})
    assert resp.status_code == 409
    assert "reconciled" in resp.json()["detail"]
    resp = client.patch(f"/api/transactions/{books.food}",
                        json={"account_id": books.visa, "memo": "x"})
    assert resp.status_code == 404


def test_delete_transaction(books, client):
    assert client.delete(f"/api/transactions/{books.food}").status_code == 200
    assert books.splits(books.food) == {}
    assert client.delete(f"/api/transactions/{books.food}").status_code == 404
    resp = client.delete(f"/api/transactions/{books.paycheck}")
    assert resp.status_code == 409
    assert "reconciled" in resp.json()["detail"]


def test_duplicate_and_move_transaction(books, client):
    resp = client.post(f"/api/transactions/{books.food}/duplicate", json={})
    assert resp.status_code == 201
    copy = resp.json()["id"]
    assert books.splits(copy)[books.checking] == (-5000, "uncleared")
    resp = client.post(f"/api/transactions/{copy}/move",
                       json={"account_id": books.checking, "to_account_id": books.visa})
    assert resp.status_code == 200
    assert books.visa in books.splits(copy)
    resp = client.post(f"/api/transactions/{books.paycheck}/move",
                       json={"account_id": books.checking, "to_account_id": books.visa})
    assert resp.status_code == 409


def test_duplicate_refuses_a_plain_form_post(books, client):
    resp = client.post(f"/api/transactions/{books.food}/duplicate", data={"x": "1"})
    assert resp.status_code == 415


def test_move_refuses_a_body_that_is_not_json(books, client):
    resp = client.post(f"/api/transactions/{books.food}/move",
                       content=f'{{"account_id": {books.checking}, "to_account_id": {books.visa}}}',
                       headers={"Content-Type": "text/plain"})
    assert resp.status_code == 422
    assert books.checking in books.splits(books.food)


def test_shutdown_calls_the_servers_stop_hook(db_path):
    app = create_app(db_path)
    calls = []
    app.state.shutdown = lambda: calls.append(True)
    client = TestClient(app, base_url=f"http://{HOST}:8123")
    resp = client.post("/api/shutdown", json={})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert calls == [True]


def test_shutdown_refuses_a_plain_form_post(db_path):
    # Another site's page can send this without a CORS preflight.
    app = create_app(db_path)
    calls = []
    app.state.shutdown = lambda: calls.append(True)
    client = TestClient(app, base_url=f"http://{HOST}:8123")
    resp = client.post("/api/shutdown", data={"x": "1"})
    assert resp.status_code == 415
    assert calls == []


def test_shutdown_without_a_running_server_is_503(client):
    resp = client.post("/api/shutdown", json={})
    assert resp.status_code == 503


def test_post_new_transaction(books, client):
    resp = client.post(f"/api/accounts/{books.checking}/transactions",
                       json={"date": "2/3/2026", "payee": "Market", "payment": "7.50",
                             "category": "Groceries"})
    assert resp.status_code == 201
    txn = resp.json()["id"]
    assert books.splits(txn) == {books.checking: (-750, "uncleared"),
                                 books.groceries: (750, "uncleared")}
    resp = client.post(f"/api/accounts/{books.checking}/transactions",
                       json={"date": "2/3/2026", "category": "Nope"})
    assert resp.status_code == 409 and "Nope" in resp.json()["detail"]
    resp = client.post("/api/accounts/9999/transactions", json={"date": "2/3/2026"})
    assert resp.status_code == 404


# The client comes first in these tests, so the server's installation is the
# primary (the first one in the database) and may change the budget.

def test_budget_entries_api(client, books):
    resp = client.post("/api/budget/entries",
                       json={"date": "1/31/2026", "kind": "allocation", "memo": "January",
                             "category": "Groceries", "amount": "410"})
    assert resp.status_code == 201
    entry = resp.json()["id"]
    resp = client.post(f"/api/budget/entries/{entry}/lines",
                       json={"category": "Salary", "amount": "5000"})
    assert resp.status_code == 201
    line = resp.json()["id"]
    assert client.patch(f"/api/budget/entry-lines/{line}",
                        json={"amount": "4,000"}).status_code == 200
    assert client.patch(f"/api/budget/entries/{entry}",
                        json={"memo": "Jan"}).status_code == 200
    page = client.get("/api/budget/entries").json()
    assert page["total"] == 1
    row = page["rows"][0]
    assert (row["memo"], row["income"], row["spending"]) == ("Jan", 400000, 41000)
    resp = client.post(f"/api/budget/entries/{entry}/duplicate", json={})
    assert resp.status_code == 201
    copy = resp.json()["id"]
    assert client.delete(f"/api/budget/entry-lines/{line}").status_code == 200
    resp = client.delete(f"/api/budget/entry-lines/{row['lines'][0]['id']}")
    assert resp.status_code == 409 and "only line" in resp.json()["detail"]
    assert client.delete(f"/api/budget/entries/{copy}").status_code == 200
    assert client.delete(f"/api/budget/entries/{copy}").status_code == 404
    resp = client.post("/api/budget/entries", json={"date": "1/31/2026", "category": "Checking",
                                                    "amount": "1"})
    assert resp.status_code == 409
    cats = client.get("/api/choices").json()["budget_categories"]
    assert {"path": "Salary", "kind": "income"} in cats


def test_budget_schedules_api(client, books):
    entry = client.post("/api/budget/entries",
                        json={"date": "1/31/2026", "category": "Groceries",
                              "amount": "410"}).json()["id"]
    resp = client.post("/api/budget/schedules",
                       json={"name": "Monthly budget", "next_due_date": "2/28/2026",
                             "from_entry_id": entry})
    assert resp.status_code == 201
    sched = resp.json()["id"]
    resp = client.post(f"/api/budget/schedules/{sched}/lines",
                       json={"category": "Auto", "amount": "100"})
    assert resp.status_code == 201
    resp = client.post(f"/api/budget/schedules/{sched}/lines",
                       json={"category": "Auto", "amount": "1"})
    assert resp.status_code == 409
    assert client.patch(f"/api/budget/schedules/{sched}",
                        json={"auto_enter": False, "frequency": "annually"}).status_code == 200
    [s] = client.get("/api/budget/schedules").json()
    assert (s["frequency"], s["auto_enter"]) == ("annually", False)
    assert [ln["category"] for ln in s["lines"]] == ["Groceries", "Auto"]
    assert client.patch(f"/api/budget/schedule-lines/{s['lines'][1]['id']}",
                        json={"amount": "90"}).status_code == 200
    assert client.delete(f"/api/budget/schedule-lines/{s['lines'][1]['id']}").status_code == 200
    assert client.delete(f"/api/budget/schedules/{sched}").status_code == 200
    assert client.get("/api/budget/schedules").json() == []


def test_budget_duplicate_refuses_a_plain_form_post(client, books):
    resp = client.post("/api/budget/entries/1/duplicate", data={"x": "1"})
    assert resp.status_code == 415


def test_satellite_cannot_change_the_budget(books, client):
    # books came first, so its installation is the primary and the server's is not.
    resp = client.post("/api/budget/entries",
                       json={"date": "1/31/2026", "category": "Groceries", "amount": "1"})
    assert resp.status_code == 409 and "primary" in resp.json()["detail"]


def test_split_editor_api(books, client):
    resp = client.post(f"/api/transactions/{books.food}/splits",
                       json={"account_id": books.checking, "category": "Auto", "payment": "20"})
    assert resp.status_code == 201
    split = resp.json()["id"]
    assert books.splits(books.food)[books.checking] == (-7000, "uncleared")
    assert client.patch(f"/api/splits/{split}",
                        json={"account_id": books.checking, "payment": "30"}).status_code == 200
    assert books.splits(books.food)[books.checking] == (-8000, "uncleared")
    assert client.delete(f"/api/splits/{split}?account_id={books.checking}").status_code == 200
    assert books.splits(books.food)[books.checking] == (-5000, "uncleared")
    resp = client.patch(f"/api/splits/{split}", json={"account_id": books.checking, "memo": "x"})
    assert resp.status_code == 404
    resp = client.post(f"/api/accounts/{books.checking}/transactions",
                       json={"date": "2/3/2026", "splits": [
                           {"category": "Groceries", "payment": "10"},
                           {"category": "Auto", "payment": "5", "memo": "oil"}]})
    assert resp.status_code == 201
    assert books.splits(resp.json()["id"])[books.checking] == (-1500, "uncleared")


def test_due_budget_schedules_run_when_the_program_starts(db_path, monkeypatch):
    from household_finance import budget, identity
    from household_finance.budget import SCHEDULE, LineChange, ScheduleChange
    conn = db.connect(db_path)
    b = Books(conn)
    s = budget.create_schedule(conn, ScheduleChange(name="Monthly budget",
                                                    next_due_date="1/31/2026"), b.ident)["id"]
    budget.add_line(conn, SCHEDULE, s, LineChange("Groceries", "410", ""), b.ident)
    conn.close()
    # Start as the primary installation Books made.
    monkeypatch.setattr(identity, "windows_user", lambda: "rich")
    monkeypatch.setattr(identity, "computer_name", lambda: "DEN-PC")
    client = TestClient(create_app(db_path), base_url=f"http://{HOST}:8123")
    added = client.get("/api/session").json()["budget_added"]
    assert added and added[0] == {"schedule": "Monthly budget", "date": "2026-01-31",
                                  "entry_id": added[0]["entry_id"], "skipped": []}
    assert client.get("/api/budget/entries").json()["total"] == len(added)
    # Reported once, not on every reload.
    assert client.get("/api/session").json()["budget_added"] == []
