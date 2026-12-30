"""Reports, as the UI reads them. See docs/design-notes.md, section 8.

Amounts are shown amounts, as in budget.py: income and spending are both
positive when money comes in or goes out as expected. For an income category
that is the stored amount with its sign flipped.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .budget import shown
from .ledger import LedgerError, parse_date

KINDS = ("income", "expense")


def _range(date_from: str | None, date_to: str | None) -> tuple[str | None, str]:
    """Typed dates -> ISO dates. No start means from the beginning; no end
    means today."""
    start = parse_date(date_from) if date_from and date_from.strip() else None
    end = parse_date(date_to) if date_to and date_to.strip() else date.today().isoformat()
    if start is not None and start > end:
        raise LedgerError("the start of the range is after its end")
    return start, end


def budget_vs_actual(conn: sqlite3.Connection, date_from: str | None = None,
                     date_to: str | None = None, include_archived: bool = False) -> dict:
    """Budgeted and actual amounts per income and expense category over a
    date range, both ends included. With no start, the range runs from the
    first entry or transaction: the all-time view, where each category's
    over/under is its carried-over balance.

    Returns {"from", "to", "sections", "net"}:

    * sections: one per kind ("income", then "expense"), each with "rows",
      the categories in tree order, "archived", and "budgeted"/"actual"
      totals. A row is {id, name, path, depth, parent_id, kind, archived,
      has_children, budgeted, actual, own_budgeted, own_actual}: budgeted
      and actual include its subcategories; own_ amounts are the category's
      alone.
    * archived: unless include_archived, archived categories are not rows;
      they are added together here instead, as {count, budgeted, actual}
      (count: those with activity in the range). They are not in their
      parents' amounts, but are in the totals, so the totals are always
      the whole books and the rows shown still add up to them.
    * net: income less spending, budgeted and actual.

    Over/under is actual - budgeted in shown amounts: for spending, positive
    is over budget; for income, positive is more than expected.
    """
    start, end = _range(date_from, date_to)
    sums = {r["account_id"]: (r["budgeted"], r["actual"]) for r in conn.execute(
        "SELECT account_id, SUM(budgeted) AS budgeted, SUM(actual) AS actual"
        "  FROM v_budget_activity WHERE activity_date <= ?"
        "   AND (? IS NULL OR activity_date >= ?) GROUP BY account_id", (end, start, start))}
    cats = conn.execute(
        "SELECT id, parent_id, path, depth, kind, is_archived FROM v_account_paths"
        " WHERE kind IN ('income', 'expense')").fetchall()

    hidden = {kind: {"count": 0, "budgeted": 0, "actual": 0} for kind in KINDS}
    rows: dict[int, dict] = {}
    for c in cats:
        b, a = sums.get(c["id"], (0, 0))
        b, a = shown(b, c["kind"]), shown(a, c["kind"])
        if c["is_archived"] and not include_archived:
            h = hidden[c["kind"]]
            h["count"] += bool(b or a)
            h["budgeted"] += b
            h["actual"] += a
            continue
        rows[c["id"]] = {
            "id": c["id"], "name": c["path"].rsplit(":", 1)[-1], "path": c["path"],
            "depth": c["depth"], "parent_id": c["parent_id"], "kind": c["kind"],
            "archived": bool(c["is_archived"]), "has_children": False,
            "budgeted": b, "actual": a, "own_budgeted": b, "own_actual": a}

    children: dict[int | None, list[dict]] = {}
    for r in rows.values():
        parent = r["parent_id"] if r["parent_id"] in rows else None
        children.setdefault(parent, []).append(r)
    for kids in children.values():
        kids.sort(key=lambda r: r["name"].casefold())

    def roll_up(r: dict) -> None:
        for k in children.get(r["id"], []):
            roll_up(k)
            r["budgeted"] += k["budgeted"]
            r["actual"] += k["actual"]
            r["has_children"] = True

    sections = []
    for kind in KINDS:
        ordered: list[dict] = []

        def walk(r: dict) -> None:
            ordered.append(r)
            for k in children.get(r["id"], []):
                walk(k)

        tops = [r for r in children.get(None, []) if r["kind"] == kind]
        for r in tops:
            roll_up(r)
            walk(r)
        h = hidden[kind]
        sections.append({"kind": kind, "rows": ordered, "archived": h,
                         "budgeted": sum(r["budgeted"] for r in tops) + h["budgeted"],
                         "actual": sum(r["actual"] for r in tops) + h["actual"]})
    income, spending = sections
    net = {"budgeted": income["budgeted"] - spending["budgeted"],
           "actual": income["actual"] - spending["actual"]}
    return {"from": start, "to": end, "sections": sections, "net": net}
