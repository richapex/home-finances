import pytest
from fastapi.testclient import TestClient

from household_finance.web.server import HOST, bind_socket, create_app


@pytest.fixture
def client():
    return TestClient(create_app(), base_url=f"http://{HOST}:8123")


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


def test_api_docs_can_be_turned_on():
    client = TestClient(create_app(api_docs=True), base_url=f"http://{HOST}")
    assert client.get("/docs").status_code == 200
