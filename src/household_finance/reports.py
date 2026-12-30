"""Reports, as the UI reads them. See docs/design-notes.md, section 8.

Amounts are shown amounts, as in budget.py: income and spending are both
positive when money comes in or goes out as expected. For an income category
that is the stored amount with its sign flipped.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from .budget import add_months, shown
from .ledger import LedgerError, parse_date

KINDS = ("income", "expense")

# How many times a year a schedule of each frequency runs. A "once" schedule
# is not a recurring allocation.
RUNS_PER_YEAR = {"daily": 365, "weekly": 52, "biweekly": 26, "semimonthly": 24, "monthly": 12,
                 "quarterly": 4, "semiannually": 2, "annually": 1}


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

    The UI shows under/over with the favorable side positive, as
    budget_status does: budgeted - actual for spending, actual - budgeted
    for income and net.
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


def _annual_allocations(conn: sqlite3.Connection) -> dict[int, float]:
    """Category id -> stored cents a year, from the budget schedules that are
    still running. Archived categories get no allocations (see
    budget.run_due_schedules), so they are left out."""
    annual: dict[int, float] = {}
    for r in conn.execute(
            "SELECT l.account_id, l.amount, s.frequency, s.interval_count"
            "  FROM budget_schedule_lines l"
            "  JOIN budget_schedules s ON s.id = l.budget_schedule_id"
            "  JOIN accounts a ON a.id = l.account_id"
            " WHERE s.is_active = 1 AND a.is_archived = 0 AND s.frequency <> 'once'"
            "   AND (s.end_date IS NULL OR s.next_due_date <= s.end_date)"):
        annual[r["account_id"]] = (annual.get(r["account_id"], 0)
                                   + r["amount"] * RUNS_PER_YEAR[r["frequency"]]
                                   / r["interval_count"])
    return {cat: amount for cat, amount in annual.items() if round(amount)}


def budget_status(conn: sqlite3.Connection, today: date | None = None) -> dict:
    """The categories that currently have a budget allocation, with their
    monthly and annual allocation, the last 12 months' actual amount, and the
    all-time over/under.

    Subcategories without an allocation of their own, archived ones included,
    are merged into the nearest category above them that has one. Those with
    one have their own row and are not counted in their parent's.

    Returns {"from", "to", "sections"}: the 12 months ending today, and one
    section per kind that has rows, {kind, rows, monthly, annual, actual,
    remaining}. A row is {id, path, merged, monthly, annual, actual,
    remaining}; merged lists the paths of the subcategories merged into it.

    remaining is the all-time over/under with the favorable side positive:
    for spending, budgeted - actual (under budget is positive, over budget is
    negative); for income, actual - budgeted.
    """
    today = today or date.today()
    end = today.isoformat()
    start = (add_months(today, -12) + timedelta(days=1)).isoformat()
    annual = _annual_allocations(conn)
    cats = {r["id"]: r for r in conn.execute(
        "SELECT id, parent_id, path, kind FROM v_account_paths"
        " WHERE kind IN ('income', 'expense')")}
    rows = {cat: {"id": cat, "path": cats[cat]["path"], "merged": [],
                  "monthly": round(shown(amount, cats[cat]["kind"]) / 12),
                  "annual": round(shown(amount, cats[cat]["kind"])),
                  "actual": 0, "remaining": 0}
            for cat, amount in annual.items()}

    sums = {r["account_id"]: r for r in conn.execute(
        "SELECT account_id, SUM(budgeted) - SUM(actual) AS remaining,"
        "       SUM(CASE WHEN activity_date >= ? THEN actual ELSE 0 END) AS actual"
        "  FROM v_budget_activity WHERE activity_date <= ? GROUP BY account_id", (start, end))}
    for c in cats.values():
        target = c["id"]
        while target is not None and target not in rows:
            target = cats[target]["parent_id"] if target in cats else None
        if target is None:
            continue
        row = rows[target]
        if target != c["id"]:
            row["merged"].append(c["path"])
        if c["id"] in sums:
            row["actual"] += shown(sums[c["id"]]["actual"], c["kind"])
            # Stored signs already make this favorable-positive for both kinds.
            row["remaining"] += sums[c["id"]]["remaining"]

    def tree_order(path: str) -> list[str]:
        return path.casefold().split(":")

    sections = []
    for kind in KINDS:
        members = sorted((r for r in rows.values() if cats[r["id"]]["kind"] == kind),
                         key=lambda r: tree_order(r["path"]))
        for r in members:
            r["merged"].sort(key=tree_order)
        if members:
            sections.append({"kind": kind, "rows": members,
                             **{k: sum(r[k] for r in members)
                                for k in ("monthly", "annual", "actual", "remaining")}})
    return {"from": start, "to": end, "sections": sections}
