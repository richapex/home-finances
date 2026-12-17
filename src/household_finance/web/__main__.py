"""Start the web UI and open it in the default browser.

    python -m household_finance.web --db FILE [--port N] [--no-browser] [--api-docs]
"""

from __future__ import annotations

import argparse

from .server import run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m household_finance.web",
                                 description="Start the Household Finance web UI.")
    ap.add_argument("--db", required=True,
                    help="the SQLite database file (created if it does not exist)")
    ap.add_argument("--port", type=int, default=0,
                    help="port to listen on (default: an unused port)")
    ap.add_argument("--no-browser", action="store_true",
                    help="do not open the default web browser")
    ap.add_argument("--api-docs", action="store_true",
                    help="serve the interactive API pages at /docs (they load "
                         "scripts from the internet)")
    args = ap.parse_args(argv)
    run(args.db, port=args.port, open_browser=not args.no_browser, api_docs=args.api_docs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
