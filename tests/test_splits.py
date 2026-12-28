"""The split editor (ledger.add_split, update_split, delete_split) and new
transactions with split lines."""

import json

import pytest

from household_finance import ledger
from household_finance.ledger import LedgerError, NotFound, SplitChange, TransactionChange

from test_ledger import Books, add_transaction, books  # noqa: F401  (fixture)


def lines(b, txn, account):
    row = next(r for r in ledger.register(b.conn, account)["rows"] if r["id"] == txn)
    return row, [(s["category"], s["amount"], s["memo"]) for s in row["splits"]]


def balanced(b, txn):
    return b.conn.execute("SELECT SUM(amount) FROM splits WHERE transaction_id = ?",
                          (txn,)).fetchone()[0] == 0


def test_register_lists_every_split_but_the_anchor(books):
    b = books
    row, ls = lines(b, b.split, b.checking)
    # Effects on Checking: both lines take money out.
    assert ls == [("Groceries", -6000, ""), ("Auto", -4000, "")]
    assert row["amount"] == -10000 and not row["simple"]
    row, ls = lines(b, b.food, b.checking)
    assert ls == [("Groceries", -5000, "")] and row["simple"]


def test_add_line_turns_a_simple_transaction_into_a_split(books):
    b = books
    new = ledger.add_split(b.conn, b.food, b.checking,
                           SplitChange("Auto", " gas ", "20", None), b.ident)
    row, ls = lines(b, b.food, b.checking)
    assert ls == [("Groceries", -5000, ""), ("Auto", -2000, "gas")]
    assert row["amount"] == -7000 and row["category"] == ledger.SPLIT_LABEL
    assert balanced(b, b.food)
    assert b.splits(b.food)[b.auto] == (2000, "uncleared")
    assert new in [s["id"] for s in row["splits"]]
    # A deposit line (a refund) reduces the payment.
    ledger.add_split(b.conn, b.food, b.checking, SplitChange("Groceries", "", None, "5"),
                     b.ident)
    assert lines(b, b.food, b.checking)[0]["amount"] == -6500
    audit = b.conn.execute("SELECT old_values, new_values FROM audit_log WHERE"
                           " table_name = 'transactions' AND action = 'update'"
                           " ORDER BY id DESC").fetchone()
    assert len(json.loads(audit[1])["splits"]) == len(json.loads(audit[0])["splits"]) + 1


def test_update_line(books):
    b = books
    row, _ = lines(b, b.split, b.checking)
    auto = row["splits"][1]["id"]
    ledger.update_split(b.conn, auto, b.checking, SplitChange(payment="45.50"), b.ident)
    assert lines(b, b.split, b.checking)[0]["amount"] == -10550
    ledger.update_split(b.conn, auto, b.checking, SplitChange(deposit="1"), b.ident)
    assert lines(b, b.split, b.checking)[1][1] == ("Auto", 100, "")
    # Clearing the empty column changes nothing.
    ledger.update_split(b.conn, auto, b.checking, SplitChange(payment=""), b.ident)
    assert lines(b, b.split, b.checking)[1][1] == ("Auto", 100, "")
    ledger.update_split(b.conn, auto, b.checking, SplitChange(category="[Visa]", memo="pay"),
                        b.ident)
    row, ls = lines(b, b.split, b.checking)
    assert ls[1] == ("[Visa]", 100, "pay") and row["amount"] == -5900
    assert balanced(b, b.split)
    with pytest.raises(LedgerError, match="its own account"):
        ledger.update_split(b.conn, auto, b.checking, SplitChange(category="Checking"), b.ident)
    with pytest.raises(LedgerError, match="archived"):
        ledger.update_split(b.conn, auto, b.checking, SplitChange(category="Old Hobby"),
                            b.ident)
    with pytest.raises(LedgerError, match="not both"):
        ledger.update_split(b.conn, auto, b.checking, SplitChange(payment="1", deposit="1"),
                            b.ident)


def test_the_anchor_is_not_a_line(books):
    b = books
    anchor = b.conn.execute("SELECT id FROM splits WHERE transaction_id = ? AND account_id = ?",
                            (b.split, b.checking)).fetchone()[0]
    with pytest.raises(LedgerError, match="follows its lines"):
        ledger.update_split(b.conn, anchor, b.checking, SplitChange(memo="x"), b.ident)
    with pytest.raises(NotFound):
        ledger.update_split(b.conn, anchor, b.visa, SplitChange(memo="x"), b.ident)
    with pytest.raises(NotFound):
        ledger.update_split(b.conn, 99999, b.checking, SplitChange(memo="x"), b.ident)


def test_delete_line(books):
    b = books
    row, _ = lines(b, b.split, b.checking)
    ledger.delete_split(b.conn, row["splits"][1]["id"], b.checking, b.ident)
    row, ls = lines(b, b.split, b.checking)
    assert ls == [("Groceries", -6000, "")] and row["simple"] and row["amount"] == -6000
    with pytest.raises(LedgerError, match="only line"):
        ledger.delete_split(b.conn, row["splits"][0]["id"], b.checking, b.ident)


def test_reconciled_lines_keep_amounts_and_categories(books):
    b = books
    row, _ = lines(b, b.paycheck, b.checking)
    salary = row["splits"][0]["id"]
    ledger.update_split(b.conn, salary, b.checking, SplitChange(memo="January"), b.ident)
    assert lines(b, b.paycheck, b.checking)[1] == [("Salary", 100000, "January")]
    with pytest.raises(LedgerError, match="reconciled"):
        ledger.update_split(b.conn, salary, b.checking, SplitChange(deposit="1"), b.ident)
    with pytest.raises(LedgerError, match="reconciled"):
        ledger.update_split(b.conn, salary, b.checking, SplitChange(category="Auto"), b.ident)
    with pytest.raises(LedgerError, match="reconciled"):
        ledger.add_split(b.conn, b.paycheck, b.checking, SplitChange("Auto", "", "1"), b.ident)
    # Typing the same amount or category again is not a change.
    ledger.update_split(b.conn, salary, b.checking,
                        SplitChange(category="salary", deposit="1,000.00"), b.ident)


def test_several_splits_in_this_account(books):
    # Like a paycheck with two lines into one 401k account, seen from the 401k.
    b = books
    txn = add_transaction(b.conn, "2026-02-01", (b.visa, 30000), (b.salary, -50000),
                          (b.checking, 10000), (b.checking, 10000))
    row, ls = lines(b, txn, b.checking)
    assert row["amount"] == 20000
    assert [c for c, _, _ in ls] == ["[Visa]", "Salary", "[Checking]"]
    # The second Checking split is a line and may stay on Checking.
    second = row["splits"][2]["id"]
    ledger.update_split(b.conn, second, b.checking,
                        SplitChange(category="Checking", payment="50"), b.ident)
    assert balanced(b, txn)
    # The anchor followed (15000), so Checking's total is unchanged: 15000 + 5000.
    assert lines(b, txn, b.checking)[0]["amount"] == 20000


def test_new_transaction_with_split_lines(books):
    b = books
    txn = ledger.create_transaction(
        b.conn, b.checking, TransactionChange(date="2/1/2026", payee="Paycheck",
                                              category="ignored", payment="999"),
        b.ident, [SplitChange("Salary", "gross", None, "1,000"),
                  SplitChange("Auto", "", "150", None),
                  SplitChange("", "no category", "50", None)])
    row, ls = lines(b, txn, b.checking)
    assert row["amount"] == 80000 and row["category"] == ledger.SPLIT_LABEL
    assert ls == [("Salary", 100000, "gross"), ("Auto", -15000, ""),
                  ("Uncategorized", -5000, "no category")]
    assert balanced(b, txn)
    with pytest.raises(LedgerError, match="own account"):
        ledger.create_transaction(b.conn, b.checking, TransactionChange(date="2/1/2026"),
                                  b.ident, [SplitChange("Checking", "", "1", None)])
