"""Local web server for the browser UI.

The server listens only on 127.0.0.1, on a port the operating system picks.
JSON endpoints live under /api; everything else is served from the `static`
folder next to this module.
"""

from __future__ import annotations

import socket
import threading
import webbrowser
from importlib import resources

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

HOST = "127.0.0.1"


def create_app(api_docs: bool = False) -> FastAPI:
    """Build the application.

    The interactive API pages (/docs, /redoc) load their scripts from a public
    CDN, so they are off unless asked for.
    """
    app = FastAPI(title="Household Finance",
                  docs_url="/docs" if api_docs else None,
                  redoc_url="/redoc" if api_docs else None,
                  openapi_url="/openapi.json" if api_docs else None)

    # A web page on another site could point its own host name at 127.0.0.1
    # (DNS rebinding). Its requests carry that other host name, so accepting
    # only our own names keeps those pages out. The port is not checked.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    @app.middleware("http")
    async def no_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/status")
    def status() -> dict[str, str]:
        return {"status": "ok"}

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


def run(port: int = 0, open_browser: bool = True, api_docs: bool = False) -> None:
    sock = bind_socket(port)
    url = f"http://{HOST}:{sock.getsockname()[1]}/"
    print(f"Household Finance is running at {url}")
    if api_docs:
        print(f"API documentation: {url}docs")
    print("Press Ctrl+C to stop.")
    if open_browser:
        # The socket is already listening, so the browser's request waits in
        # the queue until uvicorn starts accepting connections.
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    config = uvicorn.Config(create_app(api_docs), log_level="warning")
    try:
        uvicorn.Server(config).run(sockets=[sock])
    finally:
        sock.close()
    print("Stopped.")
