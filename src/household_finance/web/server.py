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

from .. import budget, db, identity, ledger, reports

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


class SplitLine(BaseModel):
    """A split line; payment and deposit are its effect on the register's
    account. Omitted fields are unchanged."""
    category: str | None = None
    memo: str | None = None
    payment: str | None = None
    deposit: str | None = None


class SplitPatch(SplitLine):
    account_id: int   # whose register the line is seen from


class NewTransaction(BaseModel):
    """What was typed into the blank row at the end of a register. With
    splits, category, payment and deposit are not used."""
    date: str
    check_number: str = ""
    payee: str = ""
    memo: str = ""
    category: str = ""
    payment: str = ""
    deposit: str = ""
    cleared: str = "uncleared"
    splits: list[SplitLine] = []


class TransactionMove(BaseModel):
    """Move account_id's side of a transaction to to_account_id."""
    account_id: int
    to_account_id: int


class BudgetEntryPatch(BaseModel):
    date: str | None = None
    kind: str | None = None
    memo: str | None = None


class NewBudgetEntry(BaseModel):
    """A new entry and its first line."""
    date: str
    kind: str = "adjustment"
    memo: str = ""
    category: str = ""
    amount: str = ""
    line_memo: str = ""


class BudgetLine(BaseModel):
    """A budget line; amounts are as shown (how much is budgeted)."""
    category: str | None = None
    amount: str | None = None
    memo: str | None = None


class BudgetSchedule(BaseModel):
    name: str | None = None
    memo: str | None = None
    frequency: str | None = None
    interval_count: int | None = None
    next_due_date: str | None = None
    end_date: str | None = None
    auto_enter: bool | None = None
    is_active: bool | None = None


class NewBudgetSchedule(BudgetSchedule):
    from_entry_id: int | None = None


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

    On the primary installation, budget schedules that have come due since
    the program last ran make their allocation entries here, once per start;
    the first /api/session call reports what was added.

    The interactive API pages (/docs, /redoc) load their scripts from a public
    CDN, so they are off unless asked for.
    """
    db_path = Path(db_path)
    conn = db.connect(db_path)
    try:
        ident = identity.establish(conn)
        budget_added = budget.run_due_schedules(conn, ident)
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
        # The budget entries made at start are news once, not on every reload.
        added = budget_added[:]
        budget_added.clear()
        return {"database": db_path.name, "user": ident.user_name,
                "is_primary": ident.is_primary, "budget_added": added}

    @app.get("/api/accounts")
    def accounts(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        return ledger.list_accounts(conn)

    @app.get("/api/choices")
    def choices(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return ledger.entry_choices(conn) | {
            "budget_categories": budget.budget_categories(conn)}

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
                conn, account_id,
                ledger.TransactionChange(**entry.model_dump(exclude={"splits"})), ident,
                [ledger.SplitChange(**ln.model_dump()) for ln in entry.splits])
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

    def call(fn, *args):
        """Call a ledger or budget function, turning its errors into HTTP ones."""
        try:
            return fn(*args)
        except ledger.NotFound as e:
            raise HTTPException(404, str(e)) from None
        except ledger.LedgerError as e:
            raise HTTPException(409, str(e)) from None

    # -- split editor ------------------------------------------------------------

    @app.post("/api/transactions/{txn_id}/splits", status_code=201)
    def add_split(txn_id: int, line: SplitPatch,
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return {"id": call(ledger.add_split, conn, txn_id, line.account_id,
                          ledger.SplitChange(**line.model_dump(exclude={"account_id"})),
                          ident)}

    @app.patch("/api/splits/{split_id}")
    def update_split(split_id: int, line: SplitPatch,
                     conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(ledger.update_split, conn, split_id, line.account_id,
            ledger.SplitChange(**line.model_dump(exclude={"account_id"})), ident)
        return {"ok": True}

    @app.delete("/api/splits/{split_id}")
    def delete_split(split_id: int, account_id: int,
                     conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(ledger.delete_split, conn, split_id, account_id, ident)
        return {"ok": True}

    # -- budget ledger and budget schedules ------------------------------------

    @app.get("/api/budget/entries")
    def budget_entries(limit: int = Query(200, ge=1, le=100_000),
                       offset: int = Query(0, ge=0),
                       conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return budget.list_entries(conn, limit=limit, offset=offset)

    @app.post("/api/budget/entries", status_code=201)
    def create_budget_entry(entry: NewBudgetEntry,
                            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return {"id": call(budget.create_entry, conn,
                          budget.EntryChange(entry.date, entry.kind, entry.memo),
                          budget.LineChange(entry.category, entry.amount, entry.line_memo),
                          ident)}

    @app.patch("/api/budget/entries/{entry_id}")
    def update_budget_entry(entry_id: int, patch: BudgetEntryPatch,
                            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(budget.update_entry, conn, entry_id, budget.EntryChange(**patch.model_dump()),
            ident)
        return {"ok": True}

    @app.delete("/api/budget/entries/{entry_id}")
    def delete_budget_entry(entry_id: int,
                            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(budget.delete_entry, conn, entry_id, ident)
        return {"ok": True}

    @app.post("/api/budget/entries/{entry_id}/duplicate", status_code=201,
              dependencies=[Depends(require_json)])
    def duplicate_budget_entry(entry_id: int,
                               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return {"id": call(budget.duplicate_entry, conn, entry_id, ident)}

    @app.get("/api/budget/schedules")
    def budget_schedules(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        return budget.list_schedules(conn)

    @app.post("/api/budget/schedules", status_code=201)
    def create_budget_schedule(sched: NewBudgetSchedule,
                               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        fields = sched.model_dump(exclude={"from_entry_id"})
        return call(budget.create_schedule, conn, budget.ScheduleChange(**fields), ident,
                   sched.from_entry_id)

    @app.patch("/api/budget/schedules/{sched_id}")
    def update_budget_schedule(sched_id: int, patch: BudgetSchedule,
                               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(budget.update_schedule, conn, sched_id,
            budget.ScheduleChange(**patch.model_dump()), ident)
        return {"ok": True}

    @app.delete("/api/budget/schedules/{sched_id}")
    def delete_budget_schedule(sched_id: int,
                               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        call(budget.delete_schedule, conn, sched_id, ident)
        return {"ok": True}

    # Lines: POST <parents>/{id}/lines adds one; PATCH and DELETE <lines>/{id}.
    def line_routes(owner: budget.Owner, parents: str, lines: str) -> None:
        @app.post(parents + "/{owner_id}/lines", status_code=201, name=f"add_{owner.lines}")
        def add_line(owner_id: int, line: BudgetLine,
                     conn: sqlite3.Connection = Depends(get_conn)) -> dict:
            return {"id": call(budget.add_line, conn, owner, owner_id,
                              budget.LineChange(**line.model_dump()), ident)}

        @app.patch(lines + "/{line_id}", name=f"update_{owner.lines}")
        def update_line(line_id: int, line: BudgetLine,
                        conn: sqlite3.Connection = Depends(get_conn)) -> dict:
            call(budget.update_line, conn, owner, line_id,
                budget.LineChange(**line.model_dump()), ident)
            return {"ok": True}

        @app.delete(lines + "/{line_id}", name=f"delete_{owner.lines}")
        def delete_line(line_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
            call(budget.delete_line, conn, owner, line_id, ident)
            return {"ok": True}

    line_routes(budget.ENTRY, "/api/budget/entries", "/api/budget/entry-lines")
    line_routes(budget.SCHEDULE, "/api/budget/schedules", "/api/budget/schedule-lines")

    # -- reports ---------------------------------------------------------------

    @app.get("/api/reports/budget")
    def budget_report(date_from: str | None = Query(None, alias="from"),
                      date_to: str | None = Query(None, alias="to"),
                      archived: bool = False,
                      conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return call(reports.budget_vs_actual, conn, date_from, date_to, archived)

    @app.get("/api/reports/budget-status")
    def budget_status_report(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return call(reports.budget_status, conn)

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
