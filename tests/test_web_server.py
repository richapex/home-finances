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
