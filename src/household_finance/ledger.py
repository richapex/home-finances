"""Account lists, account registers and changes to transactions from the UI.

Amounts are integer cents with the database's sign (debit positive). The UI
flips the sign of liability balances for display.

Rules for changing a transaction from a register:

* The date, the amount and the category of a transaction that is reconciled
  in a real account (asset or liability) cannot be changed (schema.sql:
  editing reconciled splits is blocked). Its payee, check number and memo can
  be. The cleared status of a category's split does not lock anything: only
  accounts are reconciled against statements, and the Quicken import gives a
  category's split the status of the account's split.
* The amount and the category can be changed in the register row only on a
  simple transaction: two splits, one in this account and one in another. A
  split transaction is shown as "--Split--"; its lines are changed in the
  split editor (below).
* A split cannot be moved TO an archived account, or to the register's own
  account.
* The cleared status (uncleared, cleared or reconciled) can be set by hand
  in either direction, but only on the primary installation can a
  transaction be marked reconciled or stop being reconciled: reconciliation
  happens only there. A split that stops being reconciled leaves its
  reconciliation.

Deleting a transaction removes all of its splits, so a transfer leaves both
registers. A transaction reconciled in an account cannot be deleted: that
would change a balance already agreed with a statement. On the primary, take
the R off first. A deletion on a secondary installation is not exported, so
the transaction returns with the next copy of the primary's database
(docs/design-notes.md: deletions do not propagate).

Duplicating a transaction copies everything about it (date, payee, check
number, memo, and every split with its amount, memo and tags) except the
cleared status: the copy is uncleared everywhere. A transaction that uses an
archived account cannot be duplicated, since that would add to the archived
account.

Moving a transaction moves only this register's side of it to another real
account: a payment from Checking becomes a charge on the Visa card, with the
same category and amount. The moved side starts uncleared in its new
account. A transaction reconciled in an account cannot be moved (the same
lock as changing its category), and it cannot be moved to an archived
account, to an account it already uses, or to a category.

A new transaction is entered in the blank row at the end of a register. It has
two splits: one in the register's account and one in the category (or, for a
transfer, the other account). No category means the system Uncategorized
account. New transactions cannot be added to an archived account. A new
transaction may instead be given split lines, as in the split editor.

The split editor (any transaction, opened in its register row):

* From account A's register, a transaction's "anchor" is its first split in
  A (by sort_order). The editor shows every other split as a line: usually
  categories and transfers, and, rarely, more splits in A itself (paychecks
  with two lines to the same 401k account, seen from that account).
* A line's amount is its effect on A: a line in the Payment column takes
  money out of A (its split is +amount), one in Deposit puts money in.
* The anchor is never edited directly: after every change it is set to
  minus the sum of the lines, so the transaction always balances and the
  register's amount is the lines' total.
* Lines can be added, changed and deleted; a transaction keeps at least one
  line. A line cannot be moved to an archived account or to A itself.
* A transaction reconciled in an account (the lock above) keeps its lines'
  amounts and categories; only their memos change, and lines cannot be added
  or deleted.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from .audit import account_path_map, new_uuid, row_snapshot, transaction_snapshot, write_audit
from .db import transaction, utc_now
from .identity import Identity
from .money import to_cents
from .text import name_key

REAL_KINDS = ("asset", "liability")
SPLIT_LABEL = "--Split--"
# The system Uncategorized account (schema.sql seed data).
UNCATEGORIZED_UUID = bytes.fromhex("5d0f6e2a8c4b4f1e9a3d7b6c1e2f0a02")


class LedgerError(Exception):
    """A change the user asked for that cannot be made; the message says why."""


class NotFound(LedgerError):
    pass


# -- reading ---------------------------------------------------------------------

def list_accounts(conn: sqlite3.Connection) -> list[dict]:
    """Every asset and liability account, archived ones included, with balances."""
    rows = conn.execute(
        "SELECT p.id, p.path, p.kind, p.subtype, p.is_archived, p.sort_order,"
        "       b.balance, b.cleared_balance, b.last_txn_date"
        "  FROM v_account_paths p JOIN v_account_balances b ON b.account_id = p.id"
        " WHERE p.kind IN ('asset', 'liability')"
        " ORDER BY p.sort_order, p.path COLLATE NOCASE").fetchall()
    return [{
        "id": r["id"], "path": r["path"], "kind": r["kind"], "subtype": r["subtype"],
        "is_archived": bool(r["is_archived"]), "balance": r["balance"],
        "cleared_balance": r["cleared_balance"], "last_txn_date": r["last_txn_date"],
    } for r in rows]


def _category_label(path: str, kind: str) -> str:
    """Categories show as their path; transfers to other accounts in brackets."""
    return path if kind in ("income", "expense") else f"[{path}]"


def entry_choices(conn: sqlite3.Connection) -> dict:
    """What the payee and category fields offer when typing."""
    cats = conn.execute(
        "SELECT path, kind FROM v_selectable_accounts"
        " ORDER BY kind IN ('asset', 'liability', 'equity'), path COLLATE NOCASE").fetchall()
    payees = conn.execute(
        "SELECT name FROM payees WHERE is_hidden = 0 ORDER BY name COLLATE NOCASE").fetchall()
    return {"categories": [_category_label(r["path"], r["kind"]) for r in cats],
            "payees": [r["name"] for r in payees]}


def register(conn: sqlite3.Connection, account_id: int, limit: int = 500,
             offset: int = 0) -> dict:
    """One page of an account register, oldest first, with running balances.

    offset counts back from the newest transaction, so offset 0 is the most
    recent page. One row per transaction: if a transaction has several splits
    in this account, the row shows their total.
    """
    acct = conn.execute(
        "SELECT id, path, kind, subtype, is_archived FROM v_account_paths WHERE id = ?",
        (account_id,)).fetchone()
    if acct is None or acct["kind"] not in REAL_KINDS:
        raise NotFound(f"no account with id {account_id}")
    total = conn.execute(
        "SELECT count(DISTINCT transaction_id) FROM splits WHERE account_id = ?",
        (account_id,)).fetchone()[0]
    page = conn.execute(
        "SELECT * FROM ("
        "  SELECT s.transaction_id, s.txn_date, SUM(s.amount) AS amount"
        "    FROM splits s WHERE s.account_id = ?"
        "   GROUP BY s.txn_date, s.transaction_id"
        "   ORDER BY s.txn_date DESC, s.transaction_id DESC LIMIT ? OFFSET ?)"
        " ORDER BY txn_date, transaction_id", (account_id, limit, offset)).fetchall()

    rows: list[dict] = []
    balance = 0
    if page:
        first = page[0]
        balance = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM splits"
            " WHERE account_id = ? AND (txn_date, transaction_id) < (?, ?)",
            (account_id, first["txn_date"], first["transaction_id"])).fetchone()[0]
        ids = json.dumps([r["transaction_id"] for r in page])
        headers = {r["id"]: r for r in conn.execute(
            "SELECT t.id, t.check_number, t.memo, p.name AS payee FROM transactions t"
            "  LEFT JOIN payees p ON p.id = t.payee_id"
            " WHERE t.id IN (SELECT value FROM json_each(?))", (ids,))}
        splits: dict[int, list[sqlite3.Row]] = {}
        for s in conn.execute(
                "SELECT s.id, s.transaction_id, s.account_id, s.amount, s.memo, s.cleared,"
                "       a.kind, a.is_archived FROM splits s JOIN accounts a ON a.id = s.account_id"
                " WHERE s.transaction_id IN (SELECT value FROM json_each(?))"
                " ORDER BY s.sort_order, s.id", (ids,)):
            splits.setdefault(s["transaction_id"], []).append(s)
        paths = account_path_map(conn)
        for r in page:
            txn_id = r["transaction_id"]
            mine = [s for s in splits[txn_id] if s["account_id"] == account_id]
            others = [s for s in splits[txn_id] if s["account_id"] != account_id]
            simple = len(mine) == 1 and len(others) == 1
            if simple:
                category = _category_label(paths[others[0]["account_id"]], others[0]["kind"])
            elif not others:
                category = ""
            else:
                category = SPLIT_LABEL
            statuses = {s["cleared"] for s in mine}
            cleared = ("reconciled" if statuses == {"reconciled"}
                       else "uncleared" if "uncleared" in statuses else "cleared")
            balance += r["amount"]
            h = headers[txn_id]
            rows.append({
                "id": txn_id, "date": r["txn_date"], "check_number": h["check_number"] or "",
                "payee": h["payee"] or "", "memo": h["memo"], "category": category,
                "amount": r["amount"], "cleared": cleared, "balance": balance,
                "simple": simple,
                "locked": _locks(splits[txn_id]),
                # The split editor's lines: every split but the anchor, with
                # its effect on this account (see the module docstring).
                "splits": [
                    {"id": s["id"],
                     "category": _category_label(paths[s["account_id"]], s["kind"]),
                     "archived": bool(s["is_archived"]), "amount": -s["amount"],
                     "memo": s["memo"]}
                    for s in splits[txn_id] if s["id"] != mine[0]["id"]],
            })
    return {
        "account": {"id": acct["id"], "path": acct["path"], "kind": acct["kind"],
                    "subtype": acct["subtype"], "is_archived": bool(acct["is_archived"])},
        "total": total, "offset": offset, "rows": rows,
    }


# -- parsing what the user typed -------------------------------------------------

_US_DATE = re.compile(r"^(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2}|\d{4}))?$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def parse_date(text: str, today: date | None = None) -> str:
    """M/D/YYYY, M/D/YY, M/D (this year) or YYYY-MM-DD -> 'YYYY-MM-DD'.
    A two-digit year is taken as 20YY unless that is more than ten years ahead."""
    today = today or date.today()
    text = text.strip()
    try:
        if m := _ISO_DATE.match(text):
            d = date(int(m[1]), int(m[2]), int(m[3]))
        elif m := _US_DATE.match(text):
            month, day, year = int(m[1]), int(m[2]), m[3]
            if year is None:
                y = today.year
            elif len(year) == 2:
                y = 2000 + int(year)
                if y > today.year + 10:
                    y -= 100
            else:
                y = int(year)
            d = date(y, month, day)
        else:
            raise ValueError
    except ValueError:
        raise LedgerError(f"'{text}' is not a date; type it as M/D/YYYY") from None
    return d.isoformat()


def parse_amount(text: str) -> int:
    """'1,234.56', '$12', '-3.5' -> cents. Empty means zero."""
    cleaned = text.strip().replace(",", "").replace("$", "")
    if cleaned == "":
        return 0
    try:
        return to_cents(Decimal(cleaned))
    except (InvalidOperation, ValueError):
        raise LedgerError(f"'{text}' is not an amount") from None


# -- changing a transaction ------------------------------------------------------

@dataclass
class TransactionChange:
    """Fields typed into a register row. None means unchanged.

    payment and deposit are what the person typed in that column: a payment
    (or a charge, in a liability account) takes money out of the account.
    """
    date: str | None = None
    check_number: str | None = None
    payee: str | None = None
    memo: str | None = None
    category: str | None = None
    payment: str | None = None
    deposit: str | None = None
    cleared: str | None = None


def _find_category(conn: sqlite3.Connection, text: str) -> sqlite3.Row:
    """Resolve 'Auto:Fuel' or '[Checking]' to an account, case-insensitively."""
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    key = ":".join(name_key(part.strip()) for part in text.split(":"))
    for r in conn.execute("SELECT id, path, kind, is_archived FROM v_account_paths"):
        if ":".join(name_key(p) for p in r["path"].split(":")) == key:
            return r
    raise LedgerError(f"there is no category or account named '{text}'")


def _payee_id(conn: sqlite3.Connection, name: str, ident: Identity) -> int | None:
    name = name.strip()
    if not name:
        return None
    row = conn.execute("SELECT id FROM payees WHERE name_key = ?", (name_key(name),)).fetchone()
    if row:
        return row["id"]
    row_uuid = new_uuid()
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO payees (uuid, name, name_key, created_by, created_at, updated_by,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (row_uuid, name, name_key(name), ident.user_id, now, ident.user_id, now))
    write_audit(conn, context="ui", table="payees", row_id=cur.lastrowid, row_uuid=row_uuid,
                action="insert", user_id=ident.user_id, installation_id=ident.installation_id,
                new=row_snapshot(conn, "payees", cur.lastrowid))
    return cur.lastrowid


def _locks(splits: list[sqlite3.Row]) -> bool:
    """Is the transaction reconciled in an account, so that its date, amount
    and category are kept? Rows need cleared and the account's kind."""
    return any(s["cleared"] == "reconciled" and s["kind"] in ("asset", "liability")
               for s in splits)


def _check_cleared(cleared: str, ident: Identity) -> None:
    if cleared not in ("uncleared", "cleared", "reconciled"):
        raise LedgerError("cleared status must be uncleared, cleared or reconciled")
    if cleared == "reconciled" and not ident.is_primary:
        raise LedgerError("only the primary installation can mark a transaction reconciled")


def update_transaction(conn: sqlite3.Connection, txn_id: int, account_id: int,
                       change: TransactionChange, ident: Identity) -> None:
    """Apply what was typed into one row of account_id's register."""
    with transaction(conn):
        txn = conn.execute("SELECT id, uuid FROM transactions WHERE id = ?",
                           (txn_id,)).fetchone()
        if txn is None:
            raise NotFound(f"no transaction with id {txn_id}")
        splits = conn.execute(
            "SELECT s.id, s.account_id, s.amount, s.cleared, a.kind FROM splits s"
            " JOIN accounts a ON a.id = s.account_id WHERE s.transaction_id = ?",
            (txn_id,)).fetchall()
        mine = [s for s in splits if s["account_id"] == account_id]
        others = [s for s in splits if s["account_id"] != account_id]
        if not mine:
            raise NotFound(f"transaction {txn_id} is not in account {account_id}")
        simple = len(mine) == 1 and len(others) == 1
        locked = _locks(splits)
        locked_here = any(s["cleared"] == "reconciled" for s in mine)
        old = transaction_snapshot(conn, txn_id)

        def need_editable(what: str) -> None:
            if locked:
                where = "" if locked_here else " in another account"
                raise LedgerError(f"the {what} of a transaction reconciled{where}"
                                  " cannot be changed")

        def need_simple(what: str) -> None:
            need_editable(what)
            if not simple:
                raise LedgerError(f"this is a split transaction; its {what} is changed "
                                  "in the split editor")

        if change.date is not None:
            new_date = parse_date(change.date)
            if new_date != old["date"]:
                need_editable("date")
                conn.execute("UPDATE transactions SET txn_date = ? WHERE id = ?",
                             (new_date, txn_id))
        if change.check_number is not None:
            conn.execute("UPDATE transactions SET check_number = ? WHERE id = ?",
                         (change.check_number.strip() or None, txn_id))
        if change.payee is not None:
            conn.execute("UPDATE transactions SET payee_id = ? WHERE id = ?",
                         (_payee_id(conn, change.payee, ident), txn_id))
        if change.memo is not None:
            conn.execute("UPDATE transactions SET memo = ? WHERE id = ?",
                         (change.memo.strip(), txn_id))
        if change.category is not None:
            target = _find_category(conn, change.category)
            if not (simple and target["id"] == others[0]["account_id"]):
                need_simple("category")
                if target["id"] == account_id:
                    raise LedgerError("a transaction cannot transfer to its own account")
                if target["is_archived"]:
                    raise LedgerError(f"'{target['path']}' is archived")
                conn.execute("UPDATE splits SET account_id = ? WHERE id = ?",
                             (target["id"], others[0]["id"]))
        if change.payment is not None or change.deposit is not None:
            if change.payment is not None and change.deposit is not None:
                raise LedgerError("give a payment or a deposit, not both")
            current = mine[0]["amount"]
            if change.payment is not None:
                typed = parse_amount(change.payment)
                # Clearing the empty column changes nothing.
                new_amount = -typed if typed or current < 0 else current
            else:
                typed = parse_amount(change.deposit)
                new_amount = typed if typed or current > 0 else current
            if new_amount != current:
                need_simple("amount")
                conn.execute("UPDATE splits SET amount = ? WHERE id = ?",
                             (new_amount, mine[0]["id"]))
                conn.execute("UPDATE splits SET amount = ? WHERE id = ?",
                             (-new_amount, others[0]["id"]))
        if change.cleared is not None:
            _check_cleared(change.cleared, ident)
            was_reconciled = any(s["cleared"] == "reconciled" for s in mine)
            if was_reconciled and change.cleared != "reconciled" and not ident.is_primary:
                raise LedgerError("only the primary installation can change a "
                                  "reconciled transaction's cleared status")
            conn.execute(
                "UPDATE splits SET cleared = ?,"
                " reconciliation_id = CASE WHEN ? = 'reconciled' THEN reconciliation_id END"
                " WHERE transaction_id = ? AND account_id = ?",
                (change.cleared, change.cleared, txn_id, account_id))

        new = transaction_snapshot(conn, txn_id)
        if new == old:
            return
        conn.execute("UPDATE transactions SET updated_by = ?, updated_at = ? WHERE id = ?",
                     (ident.user_id, utc_now(), txn_id))
        write_audit(conn, context="ui", table="transactions", row_id=txn_id,
                    row_uuid=txn["uuid"], action="update", user_id=ident.user_id,
                    installation_id=ident.installation_id, old=old, new=new)


# -- deleting a transaction ------------------------------------------------------

def delete_transaction(conn: sqlite3.Connection, txn_id: int, ident: Identity) -> None:
    """Delete a transaction and all of its splits, unless it is reconciled."""
    with transaction(conn):
        txn = conn.execute("SELECT id, uuid FROM transactions WHERE id = ?",
                           (txn_id,)).fetchone()
        if txn is None:
            raise NotFound(f"no transaction with id {txn_id}")
        splits = conn.execute(
            "SELECT s.cleared, a.kind FROM splits s JOIN accounts a ON a.id = s.account_id"
            " WHERE s.transaction_id = ?", (txn_id,)).fetchall()
        if _locks(splits):
            raise LedgerError("a reconciled transaction cannot be deleted; "
                              "take off the R first")
        old = transaction_snapshot(conn, txn_id)
        # Splits, their tags and attachment records go with it (ON DELETE CASCADE).
        conn.execute("DELETE FROM transactions WHERE id = ?", (txn_id,))
        write_audit(conn, context="ui", table="transactions", row_id=txn_id,
                    row_uuid=txn["uuid"], action="delete", user_id=ident.user_id,
                    installation_id=ident.installation_id, old=old)


# -- duplicating and moving a transaction ----------------------------------------

def duplicate_transaction(conn: sqlite3.Connection, txn_id: int, ident: Identity) -> int:
    """Copy a transaction, uncleared, on the same date. Returns the copy's id."""
    with transaction(conn):
        txn = conn.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone()
        if txn is None:
            raise NotFound(f"no transaction with id {txn_id}")
        splits = conn.execute(
            "SELECT s.*, p.path, p.is_archived FROM splits s"
            "  JOIN v_account_paths p ON p.id = s.account_id"
            " WHERE s.transaction_id = ? ORDER BY s.sort_order, s.id", (txn_id,)).fetchall()
        archived = [s["path"] for s in splits if s["is_archived"]]
        if archived:
            raise LedgerError(f"'{archived[0]}' is archived; "
                              "a transaction that uses it cannot be duplicated")
        row_uuid = new_uuid()
        now = utc_now()
        # Not copied: where it came from (import, schedule) and who made it.
        new_id = conn.execute(
            "INSERT INTO transactions (uuid, txn_date, payee_id, check_number, memo,"
            " origin_installation_id, created_by, created_at, updated_by, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row_uuid, txn["txn_date"], txn["payee_id"], txn["check_number"], txn["memo"],
             ident.installation_id, ident.user_id, now, ident.user_id, now)).lastrowid
        for s in splits:
            split_id = conn.execute(
                "INSERT INTO splits (uuid, transaction_id, account_id, txn_date, amount,"
                " memo, cleared, sort_order) VALUES (?, ?, ?, ?, ?, ?, 'uncleared', ?)",
                (new_uuid(), new_id, s["account_id"], s["txn_date"], s["amount"], s["memo"],
                 s["sort_order"])).lastrowid
            conn.execute("INSERT INTO split_tags (split_id, tag_id)"
                         " SELECT ?, tag_id FROM split_tags WHERE split_id = ?",
                         (split_id, s["id"]))
        write_audit(conn, context="ui", table="transactions", row_id=new_id,
                    row_uuid=row_uuid, action="insert", user_id=ident.user_id,
                    installation_id=ident.installation_id,
                    new=transaction_snapshot(conn, new_id))
    return new_id


def move_transaction(conn: sqlite3.Connection, txn_id: int, account_id: int,
                     to_account_id: int, ident: Identity) -> None:
    """Move account_id's side of a transaction to to_account_id."""
    with transaction(conn):
        txn = conn.execute("SELECT id, uuid FROM transactions WHERE id = ?",
                           (txn_id,)).fetchone()
        if txn is None:
            raise NotFound(f"no transaction with id {txn_id}")
        splits = conn.execute(
            "SELECT s.id, s.account_id, s.cleared, a.kind FROM splits s"
            " JOIN accounts a ON a.id = s.account_id WHERE s.transaction_id = ?",
            (txn_id,)).fetchall()
        if not any(s["account_id"] == account_id for s in splits):
            raise NotFound(f"transaction {txn_id} is not in account {account_id}")
        target = conn.execute(
            "SELECT id, path, kind, is_archived FROM v_account_paths WHERE id = ?",
            (to_account_id,)).fetchone()
        if target is None:
            raise NotFound(f"no account with id {to_account_id}")
        if target["kind"] not in REAL_KINDS:
            raise LedgerError(f"'{target['path']}' is a category, not an account")
        if target["is_archived"]:
            raise LedgerError(f"'{target['path']}' is archived")
        if target["id"] == account_id:
            raise LedgerError(f"the transaction is already in '{target['path']}'")
        if any(s["account_id"] == target["id"] for s in splits):
            raise LedgerError(f"the transaction already uses '{target['path']}'; "
                              "a transaction cannot transfer to its own account")
        if _locks(splits):
            here = any(s["cleared"] == "reconciled" and s["account_id"] == account_id
                       for s in splits)
            raise LedgerError("a transaction reconciled" + ("" if here else " in another account")
                              + " cannot be moved")
        old = transaction_snapshot(conn, txn_id)
        conn.execute(
            "UPDATE splits SET account_id = ?, cleared = 'uncleared', reconciliation_id = NULL"
            " WHERE transaction_id = ? AND account_id = ?", (target["id"], txn_id, account_id))
        conn.execute("UPDATE transactions SET updated_by = ?, updated_at = ? WHERE id = ?",
                     (ident.user_id, utc_now(), txn_id))
        write_audit(conn, context="ui", table="transactions", row_id=txn_id,
                    row_uuid=txn["uuid"], action="update", user_id=ident.user_id,
                    installation_id=ident.installation_id, old=old,
                    new=transaction_snapshot(conn, txn_id))


# -- adding a transaction --------------------------------------------------------

def create_transaction(conn: sqlite3.Connection, account_id: int,
                       entry: TransactionChange, ident: Identity,
                       lines: list[SplitChange] | None = None) -> int:
    """Record what was typed into the blank row of account_id's register.

    Empty or missing payment and deposit mean an amount of zero. With split
    lines, the row's category, payment and deposit are not used: the lines
    give the other splits, and the amount is their total. Returns the new
    transaction's id.
    """
    with transaction(conn):
        acct = conn.execute(
            "SELECT id, path, kind, is_archived FROM v_account_paths WHERE id = ?",
            (account_id,)).fetchone()
        if acct is None or acct["kind"] not in REAL_KINDS:
            raise NotFound(f"no account with id {account_id}")
        if acct["is_archived"]:
            raise LedgerError(f"'{acct['path']}' is archived; "
                              "transactions cannot be added to it")
        if not (entry.date or "").strip():
            raise LedgerError("a new transaction needs a date")
        txn_date = parse_date(entry.date)

        if lines:
            # (account, split amount, memo) for each line; the effect on this
            # account is the opposite of the split's amount.
            others = [(_line_account(conn, ln.category or "", account_id),
                       -_line_effect(ln.payment, ln.deposit), (ln.memo or "").strip())
                      for ln in lines]
            amount = -sum(a for _, a, _ in others)
        else:
            payment = (entry.payment or "").strip()
            deposit = (entry.deposit or "").strip()
            if payment and deposit:
                raise LedgerError("give a payment or a deposit, not both")
            amount = -parse_amount(payment) if payment else parse_amount(deposit)
            other_id = _line_account(conn, entry.category or "", account_id)
            others = [(other_id, -amount, "")]

        cleared = entry.cleared or "uncleared"
        _check_cleared(cleared, ident)

        row_uuid = new_uuid()
        now = utc_now()
        txn_id = conn.execute(
            "INSERT INTO transactions (uuid, txn_date, payee_id, check_number, memo,"
            " origin_installation_id, created_by, created_at, updated_by, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row_uuid, txn_date, _payee_id(conn, entry.payee or "", ident),
             (entry.check_number or "").strip() or None, (entry.memo or "").strip(),
             ident.installation_id, ident.user_id, now, ident.user_id, now)).lastrowid
        # The other side of a transfer is cleared in its own register.
        for order, (split_account, split_amount, split_memo, split_cleared) in enumerate(
                [(account_id, amount, "", cleared)]
                + [(a, amt, memo, "uncleared") for a, amt, memo in others]):
            conn.execute(
                "INSERT INTO splits (uuid, transaction_id, account_id, txn_date, amount,"
                " memo, cleared, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (new_uuid(), txn_id, split_account, txn_date, split_amount, split_memo,
                 split_cleared, order))
        write_audit(conn, context="ui", table="transactions", row_id=txn_id,
                    row_uuid=row_uuid, action="insert", user_id=ident.user_id,
                    installation_id=ident.installation_id,
                    new=transaction_snapshot(conn, txn_id))
    return txn_id


# -- the split editor ------------------------------------------------------------

@dataclass
class SplitChange:
    """What was typed into a split line. None means unchanged. payment and
    deposit are the line's effect on the register's account."""
    category: str | None = None
    memo: str | None = None
    payment: str | None = None
    deposit: str | None = None


def _line_account(conn: sqlite3.Connection, text: str, account_id: int,
                  keep_id: int | None = None) -> int:
    """The account a line (or a simple transaction's other side) is to use.
    Empty means Uncategorized. keep_id: the line's current account, which it
    may keep even if archived or if it is the register's own."""
    if not text.strip():
        return conn.execute("SELECT id FROM accounts WHERE uuid = ?",
                            (UNCATEGORIZED_UUID,)).fetchone()["id"]
    target = _find_category(conn, text)
    if target["id"] == keep_id:
        return target["id"]
    if target["id"] == account_id:
        raise LedgerError("a transaction cannot transfer to its own account")
    if target["is_archived"]:
        raise LedgerError(f"'{target['path']}' is archived")
    return target["id"]


def _line_effect(payment: str | None, deposit: str | None) -> int:
    """A new line's effect on the register's account, from what was typed."""
    payment, deposit = (payment or "").strip(), (deposit or "").strip()
    if payment and deposit:
        raise LedgerError("give a payment or a deposit, not both")
    return -parse_amount(payment) if payment else parse_amount(deposit)


def _split_context(conn: sqlite3.Connection, txn_id: int, account_id: int):
    """(transaction row, its splits, the anchor split) for account_id's register."""
    txn = conn.execute("SELECT id, uuid, txn_date FROM transactions WHERE id = ?",
                       (txn_id,)).fetchone()
    if txn is None:
        raise NotFound(f"no transaction with id {txn_id}")
    splits = conn.execute(
        "SELECT s.id, s.account_id, s.amount, s.memo, s.cleared, s.sort_order, a.kind"
        "  FROM splits s JOIN accounts a ON a.id = s.account_id"
        " WHERE s.transaction_id = ? ORDER BY s.sort_order, s.id", (txn_id,)).fetchall()
    anchor = next((s for s in splits if s["account_id"] == account_id), None)
    if anchor is None:
        raise NotFound(f"transaction {txn_id} is not in account {account_id}")
    return txn, splits, anchor


def _finish_split_change(conn: sqlite3.Connection, txn: sqlite3.Row, anchor_id: int,
                         old: dict, ident: Identity) -> None:
    """Balance the transaction on its anchor, then record the change."""
    conn.execute(
        "UPDATE splits SET amount = -(SELECT COALESCE(SUM(amount), 0) FROM splits"
        "  WHERE transaction_id = ? AND id <> ?) WHERE id = ?",
        (txn["id"], anchor_id, anchor_id))
    new = transaction_snapshot(conn, txn["id"])
    if new == old:
        return
    conn.execute("UPDATE transactions SET updated_by = ?, updated_at = ? WHERE id = ?",
                 (ident.user_id, utc_now(), txn["id"]))
    write_audit(conn, context="ui", table="transactions", row_id=txn["id"],
                row_uuid=txn["uuid"], action="update", user_id=ident.user_id,
                installation_id=ident.installation_id, old=old, new=new)


def _refuse_if_locked(splits: list[sqlite3.Row], what: str) -> None:
    if _locks(splits):
        raise LedgerError(f"the transaction is reconciled; its split lines' {what}")


def add_split(conn: sqlite3.Connection, txn_id: int, account_id: int, line: SplitChange,
              ident: Identity) -> int:
    """Add a line to a transaction, seen from account_id's register."""
    with transaction(conn):
        txn, splits, anchor = _split_context(conn, txn_id, account_id)
        _refuse_if_locked(splits, "cannot be added to or deleted")
        old = transaction_snapshot(conn, txn_id)
        other = _line_account(conn, line.category or "", account_id)
        effect = _line_effect(line.payment, line.deposit)
        split_id = conn.execute(
            "INSERT INTO splits (uuid, transaction_id, account_id, txn_date, amount, memo,"
            " cleared, sort_order) VALUES (?, ?, ?, ?, ?, ?, 'uncleared', ?)",
            (new_uuid(), txn_id, other, txn["txn_date"], -effect, (line.memo or "").strip(),
             max(s["sort_order"] for s in splits) + 1)).lastrowid
        _finish_split_change(conn, txn, anchor["id"], old, ident)
    return split_id


def _line(conn: sqlite3.Connection, split_id: int, account_id: int):
    row = conn.execute("SELECT transaction_id FROM splits WHERE id = ?",
                       (split_id,)).fetchone()
    if row is None:
        raise NotFound(f"no split with id {split_id}")
    txn, splits, anchor = _split_context(conn, row["transaction_id"], account_id)
    if split_id == anchor["id"]:
        raise LedgerError("this register's own side of the transaction follows its lines; "
                          "change the lines instead")
    return txn, splits, anchor, next(s for s in splits if s["id"] == split_id)


def update_split(conn: sqlite3.Connection, split_id: int, account_id: int,
                 change: SplitChange, ident: Identity) -> None:
    """Change a line of a transaction, seen from account_id's register."""
    with transaction(conn):
        txn, splits, anchor, line = _line(conn, split_id, account_id)
        old = transaction_snapshot(conn, txn["id"])
        if change.memo is not None:
            conn.execute("UPDATE splits SET memo = ? WHERE id = ?",
                         (change.memo.strip(), split_id))
        if change.category is not None:
            target = _line_account(conn, change.category, account_id,
                                   keep_id=line["account_id"])
            if target != line["account_id"]:
                _refuse_if_locked(splits, "categories cannot be changed")
                # A transfer line starts over as uncleared in its new account.
                conn.execute("UPDATE splits SET account_id = ?, cleared = 'uncleared',"
                             " reconciliation_id = NULL WHERE id = ?", (target, split_id))
        if change.payment is not None or change.deposit is not None:
            if change.payment is not None and change.deposit is not None:
                raise LedgerError("give a payment or a deposit, not both")
            current = -line["amount"]  # the line's effect on this account
            if change.payment is not None:
                typed = parse_amount(change.payment)
                # Clearing the empty column changes nothing.
                effect = -typed if typed or current < 0 else current
            else:
                typed = parse_amount(change.deposit)
                effect = typed if typed or current > 0 else current
            if effect != current:
                _refuse_if_locked(splits, "amounts cannot be changed")
                conn.execute("UPDATE splits SET amount = ? WHERE id = ?", (-effect, split_id))
        _finish_split_change(conn, txn, anchor["id"], old, ident)


def delete_split(conn: sqlite3.Connection, split_id: int, account_id: int,
                 ident: Identity) -> None:
    """Delete a line of a transaction, seen from account_id's register."""
    with transaction(conn):
        txn, splits, anchor, line = _line(conn, split_id, account_id)
        _refuse_if_locked(splits, "cannot be added to or deleted")
        if len(splits) <= 2:
            raise LedgerError("this is the transaction's only line; change its category "
                              "instead, or delete the transaction")
        old = transaction_snapshot(conn, txn["id"])
        conn.execute("DELETE FROM splits WHERE id = ?", (split_id,))
        _finish_split_change(conn, txn, anchor["id"], old, ident)
