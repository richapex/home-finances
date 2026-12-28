"""Local web server for the browser UI.

The server listens only on 127.0.0.1, on a port the operating system picks.
JSON endpoints live under /api; everything else is served from the `static`
folder next to this module.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import webbrowser
from importlib import resources
from pathlib import Path
from typing import Callable, Iterator

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import db, identity, ledger

HOST = "127.0.0.1"


class TransactionPatch(BaseModel):
    """Fields typed into one register row; omitted fields are unchanged."""
    account_id: int
    date: str | None = None
    check_number: str | None = None
    payee: str | None = None
    memo: str | None = None
    category: str | None = None
    payment: str | None = None
    deposit: str | None = None
    cleared: str | None = None


class NewTransaction(BaseModel):
    """What was typed into the blank row at the end of a register."""
    date: str
    check_number: str = ""
    payee: str = ""
    memo: str = ""
    category: str = ""
    payment: str = ""
    deposit: str = ""
    cleared: str = "uncleared"


class TransactionMove(BaseModel):
    """Move account_id's side of a transaction to to_account_id."""
    account_id: int
    to_account_id: int


def require_json(request: Request) -> None:
    """Refuse a POST that is not application/json.

    A page on another site can send a plain form POST without the browser
    asking first. It cannot send application/json without a CORS preflight,
    which this server never approves. Use this on a POST that takes no body.
    """
    content_type = request.headers.get("content-type", "")
    if content_type.split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")


def create_app(db_path: str | Path, api_docs: bool = False) -> FastAPI:
    """Build the application for the database at db_path.

    The database is created if the file does not exist. Each request opens
    its own connection; SQLite connections are not shared between threads.

    The interactive API pages (/docs, /redoc) load their scripts from a public
    CDN, so they are off unless asked for.
    """
    db_path = Path(db_path)
    conn = db.connect(db_path)
    try:
        ident = identity.establish(conn)
    finally:
        conn.close()

    app = FastAPI(title="Household Finance",
                  docs_url="/docs" if api_docs else None,
                  redoc_url="/redoc" if api_docs else None,
                  openapi_url="/openapi.json" if api_docs else None)

    # A web page on another site could point its own host name at 127.0.0.1
    # (DNS rebinding). Its requests carry that other host name, so accepting
    # only our own names keeps those pages out. The port is not checked.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    # Set by run() once the server exists; asks it to stop.
    app.state.shutdown: Callable[[], None] | None = None

    @app.middleware("http")
    async def no_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def get_conn() -> Iterator[sqlite3.Connection]:
        # FastAPI may open the connection on one worker thread and run the
        # endpoint on another. Only this request uses it, one step at a time.
        conn = db.connect(db_path, create=False, check_same_thread=False)
        try:
            yield conn
        finally:
            conn.close()

    @app.get("/api/status")
    def status() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/shutdown", dependencies=[Depends(require_json)])
    def shutdown() -> dict[str, bool]:
        if app.state.shutdown is None:
            raise HTTPException(503, "This server cannot be stopped from the browser.")
        app.state.shutdown()
        return {"ok": True}

    @app.get("/api/session")
    def session() -> dict:
        return {"database": db_path.name, "user": ident.user_name,
                "is_primary": ident.is_primary}

    @app.get("/api/accounts")
    def accounts(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        return ledger.list_accounts(conn)

    @app.get("/api/choices")
    def choices(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return ledger.entry_choices(conn)

    @app.get("/api/accounts/{account_id}/register")
    def register(account_id: int, limit: int = Query(500, ge=1, le=100_000),
                 offset: int = Query(0, ge=0),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        try:
            return ledger.register(conn, account_id, limit=limit, offset=offset)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None

    @app.post("/api/accounts/{account_id}/transactions", status_code=201)
    def create_transaction(account_id: int, entry: NewTransaction,
                           conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        try:
            txn_id = ledger.create_transaction(
                conn, account_id, ledger.TransactionChange(**entry.model_dump()), ident)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": txn_id}

    @app.patch("/api/transactions/{txn_id}")
    def update_transaction(txn_id: int, patch: TransactionPatch,
                           conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        fields = patch.model_dump(exclude={"account_id"})
        try:
            ledger.update_transaction(conn, txn_id, patch.account_id,
                                      ledger.TransactionChange(**fields), ident)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    @app.post("/api/transactions/{txn_id}/duplicate", status_code=201,
              dependencies=[Depends(require_json)])
    def duplicate_transaction(txn_id: int,
                              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        try:
            new_id = ledger.duplicate_transaction(conn, txn_id, ident)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": new_id}

    @app.post("/api/transactions/{txn_id}/move")
    def move_transaction(txn_id: int, move: TransactionMove,
                         conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        try:
            ledger.move_transaction(conn, txn_id, move.account_id, move.to_account_id, ident)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    @app.delete("/api/transactions/{txn_id}")
    def delete_transaction(txn_id: int,
                           conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        try:
            ledger.delete_transaction(conn, txn_id, ident)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    # Mounted last so the /api routes above take precedence.
    static_dir = str(resources.files("household_finance.web").joinpath("static"))
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


def bind_socket(port: int = 0) -> socket.socket:
    """Listen on 127.0.0.1. Port 0 lets the operating system pick an unused port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((HOST, port))
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


def run(db_path: str | Path, port: int = 0, open_browser: bool = True,
        api_docs: bool = False) -> None:
    app = create_app(db_path, api_docs)
    sock = bind_socket(port)
    url = f"http://{HOST}:{sock.getsockname()[1]}/"
    print(f"Database: {Path(db_path).resolve()}")
    print(f"Household Finance is running at {url}")
    if api_docs:
        print(f"API documentation: {url}docs")
    print("Press Ctrl+C to stop.")
    if open_browser:
        # The socket is already listening, so the browser's request waits in
        # the queue until uvicorn starts accepting connections.
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    # On shutdown, requests already running are allowed to finish; connections
    # still open after a few seconds are dropped.
    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)

    def request_shutdown() -> None:
        print("Close was chosen in the browser.")
        server.should_exit = True

    app.state.shutdown = request_shutdown
    try:
        server.run(sockets=[sock])
    finally:
        sock.close()
    print("Stopped.")
