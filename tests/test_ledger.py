import json
import uuid
from datetime import date

import pytest

from household_finance import db, identity, ledger
from household_finance.ledger import LedgerError, NotFound, TransactionChange


def u():
    return uuid.uuid4().bytes


def add_account(conn, name, kind, subtype="category", archived=False):
    return conn.execute(
        "INSERT INTO accounts (uuid, name, name_key, kind, subtype, is_archived, archived_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (u(), name, name.lower(), kind, subtype, int(archived),
         "2026-01-01 00:00:00" if archived else None)).lastrowid


def add_transaction(conn, txn_date, *splits, payee=None, cleared="uncleared"):
    payee_id = None
    if payee:
        payee_id = conn.execute(
            "INSERT INTO payees (uuid, name, name_key) VALUES (?, ?, ?)",
            (u(), payee, payee.lower())).lastrowid
    txn = conn.execute("INSERT INTO transactions (uuid, txn_date, payee_id) VALUES (?, ?, ?)",
                       (u(), txn_date, payee_id)).lastrowid
    for account_id, amount in splits:
        conn.execute("INSERT INTO splits (uuid, transaction_id, account_id, txn_date, amount,"
                     " cleared) VALUES (?, ?, ?, ?, ?, ?)",
                     (u(), txn, account_id, txn_date, amount, cleared))
    return txn


class Books:
    """A small set of books: a checking account and a credit card."""

    def __init__(self, conn):
        self.conn = conn
        self.ident = identity.establish(conn, "rich", "DEN-PC")
        self.checking = add_account(conn, "Checking", "asset", "checking")
        self.visa = add_account(conn, "Visa", "liability", "credit_card")
        self.groceries = add_account(conn, "Groceries", "expense")
        self.auto = add_account(conn, "Auto", "expense")
        self.salary = add_account(conn, "Salary", "income")
        self.old = add_account(conn, "Old Hobby", "expense", archived=True)
        self.paycheck = add_transaction(conn, "2026-01-01", (self.checking, 100000),
                                        (self.salary, -100000), payee="Employer",
                                        cleared="reconciled")
        self.food = add_transaction(conn, "2026-01-05", (self.checking, -5000),
                                    (self.groceries, 5000), payee="Market")
        self.split = add_transaction(conn, "2026-01-07", (self.checking, -10000),
                                     (self.groceries, 6000), (self.auto, 4000))
        self.card = add_transaction(conn, "2026-01-08", (self.visa, -2500),
                                    (self.groceries, 2500))

    def change(self, txn, account=None, **fields):
        ledger.update_transaction(self.conn, txn, account or self.checking,
                                  TransactionChange(**fields), self.ident)

    def splits(self, txn):
        return {r["account_id"]: (r["amount"], r["cleared"]) for r in self.conn.execute(
            "SELECT account_id, amount, cleared FROM splits WHERE transaction_id = ?", (txn,))}


@pytest.fixture
def books():
    conn = db.connect(":memory:")
    yield Books(conn)
    conn.close()


# -- identity -------------------------------------------------------------------

def test_first_open_creates_primary_installation_and_user():
    conn = db.connect(":memory:")
    first = identity.establish(conn, "rich", "DEN-PC")
    assert first.is_primary and first.user_name == "rich"
    assert identity.establish(conn, "RICH", "den-pc") == first  # case-insensitive
    other = identity.establish(conn, "rich", "LAPTOP")
    assert not other.is_primary and other.installation_id != first.installation_id
    assert other.user_id == first.user_id  # the user matches on any computer
    stranger = identity.establish(conn, "sue", "LAPTOP")
    assert stranger.user_id is None  # users exist, so none is invented
    assert conn.execute("SELECT count(*) FROM installations").fetchone()[0] == 3
    assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1


# -- reading --------------------------------------------------------------------

def test_list_accounts_has_only_real_accounts_with_balances(books):
    accounts = {a["path"]: a for a in ledger.list_accounts(books.conn)}
    assert set(accounts) == {"Checking", "Visa"}
    assert accounts["Checking"]["balance"] == 85000
    assert accounts["Checking"]["cleared_balance"] == 100000
    assert accounts["Visa"]["balance"] == -2500


def test_register_rows_and_running_balance(books):
    reg = ledger.register(books.conn, books.checking)
    assert reg["total"] == 3
    rows = reg["rows"]
    assert [r["id"] for r in rows] == [books.paycheck, books.food, books.split]
    assert [r["balance"] for r in rows] == [100000, 95000, 85000]
    assert rows[0]["category"] == "Salary" and rows[0]["locked"]
    assert rows[0]["cleared"] == "reconciled" and rows[0]["payee"] == "Employer"
    assert rows[1]["category"] == "Groceries" and rows[1]["simple"]
    assert rows[2]["category"] == ledger.SPLIT_LABEL and not rows[2]["simple"]
    assert len(rows[2]["splits"]) == 2  # every split but this account's own


def test_register_pages_back_from_the_newest(books):
    newest = ledger.register(books.conn, books.checking, limit=2)
    assert [r["id"] for r in newest["rows"]] == [books.food, books.split]
    assert newest["rows"][0]["balance"] == 95000  # includes the row not shown
    older = ledger.register(books.conn, books.checking, limit=2, offset=2)
    assert [r["id"] for r in older["rows"]] == [books.paycheck]


def test_register_shows_transfers_in_brackets(books):
    txn = add_transaction(books.conn, "2026-01-09", (books.visa, 2500), (books.checking, -2500))
    rows = ledger.register(books.conn, books.visa)["rows"]
    assert rows[-1]["id"] == txn and rows[-1]["category"] == "[Checking]"


def test_register_of_unknown_or_category_account(books):
    with pytest.raises(NotFound):
        ledger.register(books.conn, 9999)
    with pytest.raises(NotFound):
        ledger.register(books.conn, books.groceries)


def test_entry_choices(books):
    choices = ledger.entry_choices(books.conn)
    assert "Groceries" in choices["categories"]
    assert "[Visa]" in choices["categories"]
    assert "Old Hobby" not in choices["categories"]  # archived
    assert choices["payees"] == ["Employer", "Market"]


# -- parsing --------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("2026-03-04", "2026-03-04"),
    ("3/4/2026", "2026-03-04"),
    ("3/4/26", "2026-03-04"),
    ("12/31/88", "1988-12-31"),
    ("3/4", "2026-03-04"),
    (" 03-04-2026 ", "2026-03-04"),
])
def test_parse_date(text, expected):
    assert ledger.parse_date(text, today=date(2026, 12, 17)) == expected


@pytest.mark.parametrize("text", ["", "2/30/2026", "tomorrow", "13/1"])
def test_parse_date_rejects(text):
    with pytest.raises(LedgerError):
        ledger.parse_date(text)


def test_parse_amount():
    assert ledger.parse_amount("$1,234.56") == 123456
    assert ledger.parse_amount("-3.5") == -350
    assert ledger.parse_amount("") == 0
    for bad in ("abc", "1.234"):
        with pytest.raises(LedgerError):
            ledger.parse_amount(bad)


# -- changing -------------------------------------------------------------------

def test_change_payee_creates_payee_and_audits(books):
    books.change(books.food, payee="Corner Store", memo=" weekly ", check_number="101")
    t = books.conn.execute(
        "SELECT p.name, t.memo, t.check_number, t.updated_by FROM transactions t"
        " JOIN payees p ON p.id = t.payee_id WHERE t.id = ?", (books.food,)).fetchone()
    assert tuple(t) == ("Corner Store", "weekly", "101", books.ident.user_id)
    audit = books.conn.execute(
        "SELECT table_name, action, context, old_values, new_values, user_id FROM audit_log"
        " WHERE context = 'ui' ORDER BY id").fetchall()
    assert [(a["table_name"], a["action"]) for a in audit] == [
        ("payees", "insert"), ("transactions", "update")]
    assert json.loads(audit[1]["old_values"])["payee"] == "Market"
    assert json.loads(audit[1]["new_values"])["payee"] == "Corner Store"
    assert audit[1]["user_id"] == books.ident.user_id


def test_existing_payee_is_reused_case_insensitively(books):
    books.change(books.food, payee="employer")
    assert books.conn.execute("SELECT count(*) FROM payees").fetchone()[0] == 2


def test_unchanged_values_write_no_audit_row(books):
    books.change(books.food, payee="Market", date="1/5/2026", deposit="")
    assert books.conn.execute("SELECT count(*) FROM audit_log WHERE context = 'ui'"
                              ).fetchone()[0] == 0


def test_change_date(books):
    books.change(books.food, date="2/1/2026")
    assert books.conn.execute("SELECT txn_date FROM splits WHERE transaction_id = ?",
                              (books.food,)).fetchall()[0][0] == "2026-02-01"


def test_change_amount_keeps_transaction_balanced(books):
    books.change(books.food, payment="62.10")
    assert books.splits(books.food) == {books.checking: (-6210, "uncleared"),
                                        books.groceries: (6210, "uncleared")}
    books.change(books.food, deposit="5")  # typed in the other column: money in
    assert books.splits(books.food)[books.checking] == (500, "uncleared")
    books.change(books.food, payment="")  # clearing the empty column: no change
    assert books.splits(books.food)[books.checking] == (500, "uncleared")
    books.change(books.food, deposit="")  # clearing the amount: zero
    assert books.splits(books.food)[books.checking] == (0, "uncleared")
    assert not books.conn.execute("SELECT * FROM v_unbalanced_transactions").fetchall()


def test_liability_charge_is_the_payment_column(books):
    books.change(books.card, account=books.visa, payment="30")
    assert books.splits(books.card)[books.visa] == (-3000, "uncleared")


def test_change_category(books):
    books.change(books.food, category="auto")
    assert books.auto in books.splits(books.food)
    books.change(books.food, category="[Visa]")
    assert books.visa in books.splits(books.food)


@pytest.mark.parametrize("category, message", [
    ("Old Hobby", "archived"),
    ("[Checking]", "own account"),
    ("Nowhere", "no category"),
])
def test_bad_category_is_refused(books, category, message):
    with pytest.raises(LedgerError, match=message):
        books.change(books.food, category=category)


def test_reconciled_transaction_keeps_date_amount_and_category(books):
    for field, value in [("date", "1/2/2026"), ("deposit", "1"), ("category", "Groceries")]:
        with pytest.raises(LedgerError, match="reconciled"):
            books.change(books.paycheck, **{field: value})
    books.change(books.paycheck, memo="January", payee="New Employer")  # allowed
    books.change(books.paycheck, category="Salary")  # unchanged: allowed


def test_split_transaction_amount_and_category_are_refused(books):
    with pytest.raises(LedgerError, match="split"):
        books.change(books.split, payment="1")
    with pytest.raises(LedgerError, match="split"):
        books.change(books.split, category="Auto")


def test_failed_change_writes_nothing(books):
    with pytest.raises(LedgerError):
        books.change(books.food, payee="Brand New", category="Nowhere")
    assert books.conn.execute("SELECT count(*) FROM payees WHERE name = 'Brand New'"
                              ).fetchone()[0] == 0


def test_toggle_cleared(books):
    books.change(books.food, cleared="cleared")
    assert books.splits(books.food)[books.checking] == (-5000, "cleared")
    assert books.splits(books.food)[books.groceries] == (5000, "uncleared")
    books.change(books.food, cleared="uncleared")
    assert books.splits(books.food)[books.checking] == (-5000, "uncleared")
    with pytest.raises(LedgerError, match="uncleared, cleared or reconciled"):
        books.change(books.food, cleared="maybe")


def test_mark_reconciled_by_hand_and_undo(books):
    books.change(books.food, cleared="reconciled")
    assert books.splits(books.food)[books.checking] == (-5000, "reconciled")
    with pytest.raises(LedgerError, match="reconciled"):
        books.change(books.food, payment="1")  # now locked
    books.change(books.food, cleared="cleared")
    assert books.splits(books.food)[books.checking] == (-5000, "cleared")
    books.change(books.food, payment="1")  # unlocked again


def test_unreconciled_imported_transaction_can_be_changed(books):
    # As imported from Quicken: the category's split is reconciled too.
    assert books.splits(books.paycheck)[books.salary] == (-100000, "reconciled")
    books.change(books.paycheck, cleared="uncleared")
    books.change(books.paycheck, date="1/2/2026", deposit="1000.01", category="Groceries")
    assert books.splits(books.paycheck)[books.checking] == (100001, "uncleared")


def test_transfer_reconciled_in_the_other_account_stays_locked(books):
    savings = add_account(books.conn, "Savings", "asset", "savings")
    move = add_transaction(books.conn, "2026-01-09", (books.checking, -1000), (savings, 1000))
    books.conn.execute("UPDATE splits SET cleared = 'reconciled' WHERE transaction_id = ?"
                       " AND account_id = ?", (move, savings))
    with pytest.raises(LedgerError, match="reconciled in another account"):
        books.change(move, payment="20")
    rows = {r["id"]: r for r in ledger.register(books.conn, books.checking)["rows"]}
    assert rows[move]["locked"] and rows[move]["cleared"] == "uncleared"
    assert not rows[books.food]["locked"]


def test_unreconciling_leaves_the_reconciliation(books):
    rec = books.conn.execute(
        "INSERT INTO reconciliations (account_id, statement_date, statement_start_balance,"
        " statement_ending_balance) VALUES (?, '2026-01-31', 0, 100000)",
        (books.checking,)).lastrowid
    books.conn.execute("UPDATE splits SET reconciliation_id = ? WHERE transaction_id = ?"
                       " AND account_id = ?", (rec, books.paycheck, books.checking))
    books.change(books.paycheck, cleared="uncleared")
    row = books.conn.execute("SELECT cleared, reconciliation_id FROM splits"
                             " WHERE transaction_id = ? AND account_id = ?",
                             (books.paycheck, books.checking)).fetchone()
    assert tuple(row) == ("uncleared", None)


def test_satellite_cannot_set_or_undo_reconciled(books):
    satellite = identity.establish(books.conn, "rich", "LAPTOP")
    assert not satellite.is_primary

    def change(txn, **fields):
        ledger.update_transaction(books.conn, txn, books.checking,
                                  TransactionChange(**fields), satellite)

    with pytest.raises(LedgerError, match="primary"):
        change(books.food, cleared="reconciled")
    with pytest.raises(LedgerError, match="primary"):
        change(books.paycheck, cleared="cleared")
    with pytest.raises(LedgerError, match="primary"):
        ledger.create_transaction(books.conn, books.checking,
                                  TransactionChange(date="1/1/2026", cleared="reconciled"),
                                  satellite)
    change(books.food, cleared="cleared")  # c is fine anywhere


def test_transaction_must_be_in_the_account(books):
    with pytest.raises(NotFound):
        books.change(books.card)  # card is not in Checking
    with pytest.raises(NotFound):
        books.change(9999)


# -- adding a transaction ---------------------------------------------------------

# -- deleting a transaction -----------------------------------------------------

def test_delete_removes_the_transaction_and_its_splits(books):
    ledger.delete_transaction(books.conn, books.split, books.ident)
    assert books.conn.execute("SELECT count(*) FROM transactions WHERE id = ?",
                              (books.split,)).fetchone()[0] == 0
    assert books.splits(books.split) == {}
    ids = [r["id"] for r in ledger.register(books.conn, books.checking)["rows"]]
    assert ids == [books.paycheck, books.food]


def test_delete_is_audited_with_the_old_transaction(books):
    ledger.delete_transaction(books.conn, books.food, books.ident)
    audit = books.conn.execute(
        "SELECT table_name, row_id, action, old_values, new_values, user_id FROM audit_log"
        " WHERE context = 'ui'").fetchall()
    assert [(a["table_name"], a["row_id"], a["action"]) for a in audit] == [
        ("transactions", books.food, "delete")]
    old = json.loads(audit[0]["old_values"])
    assert old["payee"] == "Market" and len(old["splits"]) == 2
    assert audit[0]["new_values"] is None
    assert audit[0]["user_id"] == books.ident.user_id


def test_delete_a_transfer_removes_it_from_both_accounts(books):
    move = add_transaction(books.conn, "2026-01-09", (books.checking, -1000), (books.visa, 1000))
    ledger.delete_transaction(books.conn, move, books.ident)
    for account in (books.checking, books.visa):
        assert move not in [r["id"] for r in ledger.register(books.conn, account)["rows"]]


def test_reconciled_transaction_cannot_be_deleted(books):
    savings = add_account(books.conn, "Savings", "asset", "savings")
    move = add_transaction(books.conn, "2026-01-09", (books.checking, -1000), (savings, 1000))
    books.conn.execute("UPDATE splits SET cleared = 'reconciled' WHERE transaction_id = ?"
                       " AND account_id = ?", (move, savings))
    for txn in (books.paycheck, move):
        with pytest.raises(LedgerError, match="reconciled"):
            ledger.delete_transaction(books.conn, txn, books.ident)
        assert len(books.splits(txn)) == 2
    assert books.conn.execute("SELECT count(*) FROM audit_log WHERE context = 'ui'"
                              ).fetchone()[0] == 0


def test_delete_unknown_transaction(books):
    with pytest.raises(NotFound):
        ledger.delete_transaction(books.conn, 9999, books.ident)


# -- duplicating and moving a transaction ---------------------------------------

def header(books, txn):
    return tuple(books.conn.execute(
        "SELECT txn_date, payee_id, check_number, memo FROM transactions WHERE id = ?",
        (txn,)).fetchone())


def split_lines(books, txn):
    return [tuple(r) for r in books.conn.execute(
        "SELECT account_id, txn_date, amount, memo, cleared, sort_order FROM splits"
        " WHERE transaction_id = ? ORDER BY sort_order, id", (txn,))]


def test_duplicate_copies_everything_but_the_cleared_status(books):
    books.change(books.food, check_number="101", memo="weekly", cleared="cleared")
    books.conn.execute("UPDATE splits SET memo = 'milk' WHERE transaction_id = ?"
                       " AND account_id = ?", (books.food, books.groceries))
    tag = books.conn.execute("INSERT INTO tags (uuid, name, name_key) VALUES (?, 'Home', 'home')",
                             (u(),)).lastrowid
    split = books.conn.execute("SELECT id FROM splits WHERE transaction_id = ? AND account_id = ?",
                               (books.food, books.groceries)).fetchone()[0]
    books.conn.execute("INSERT INTO split_tags VALUES (?, ?)", (split, tag))

    copy = ledger.duplicate_transaction(books.conn, books.food, books.ident)
    assert copy != books.food
    assert header(books, copy) == header(books, books.food)
    original = split_lines(books, books.food)
    assert [line[4] for line in original] == ["cleared", "uncleared"]
    assert split_lines(books, copy) == [line[:4] + ("uncleared",) + line[5:]
                                        for line in original]
    assert books.conn.execute(
        "SELECT count(*) FROM split_tags st JOIN splits s ON s.id = st.split_id"
        " WHERE s.transaction_id = ? AND st.tag_id = ?", (copy, tag)).fetchone()[0] == 1
    audit = books.conn.execute("SELECT row_id, action FROM audit_log WHERE context = 'ui'"
                               " ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(audit) == (copy, "insert")


def test_duplicate_a_reconciled_or_split_transaction(books):
    copy = ledger.duplicate_transaction(books.conn, books.paycheck, books.ident)
    assert books.splits(copy) == {books.checking: (100000, "uncleared"),
                                  books.salary: (-100000, "uncleared")}
    copy = ledger.duplicate_transaction(books.conn, books.split, books.ident)
    assert len(books.splits(copy)) == 3
    rows = {r["id"]: r for r in ledger.register(books.conn, books.checking)["rows"]}
    assert rows[copy]["category"] == ledger.SPLIT_LABEL and not rows[copy]["locked"]


def test_duplicate_refuses_an_archived_account(books):
    old = add_transaction(books.conn, "2026-01-03", (books.checking, -700), (books.old, 700))
    with pytest.raises(LedgerError, match="Old Hobby' is archived"):
        ledger.duplicate_transaction(books.conn, old, books.ident)
    with pytest.raises(NotFound):
        ledger.duplicate_transaction(books.conn, 9999, books.ident)


def move(books, txn, to, account=None):
    ledger.move_transaction(books.conn, txn, account or books.checking, to, books.ident)


def test_move_takes_this_side_to_another_account(books):
    books.change(books.food, cleared="cleared")
    move(books, books.food, books.visa)
    assert books.splits(books.food) == {books.visa: (-5000, "uncleared"),
                                        books.groceries: (5000, "uncleared")}
    checking = [r["id"] for r in ledger.register(books.conn, books.checking)["rows"]]
    visa = {r["id"]: r for r in ledger.register(books.conn, books.visa)["rows"]}
    assert books.food not in checking
    assert visa[books.food]["category"] == "Groceries"
    audit = books.conn.execute("SELECT action, old_values, new_values FROM audit_log"
                               " WHERE context = 'ui' ORDER BY id DESC LIMIT 1").fetchone()
    assert audit["action"] == "update"
    assert {s["account"] for s in json.loads(audit["new_values"])["splits"]} == {
        "Visa", "Groceries"}


def test_move_every_split_in_this_account(books):
    savings = add_account(books.conn, "Savings", "asset", "savings")
    two = add_transaction(books.conn, "2026-01-09", (books.checking, -300),
                          (books.checking, -200), (books.groceries, 500))
    move(books, two, savings)
    assert sorted(r[0] for r in books.conn.execute(
        "SELECT amount FROM splits WHERE transaction_id = ? AND account_id = ?",
        (two, savings))) == [-300, -200]


def test_move_rules(books):
    savings = add_account(books.conn, "Savings", "asset", "savings")
    closed = add_account(books.conn, "Closed", "asset", "checking", archived=True)
    transfer = add_transaction(books.conn, "2026-01-09", (books.checking, -1000),
                               (books.visa, 1000))
    for txn, to, message in [
            (books.food, books.groceries, "is a category"),
            (books.food, closed, "is archived"),
            (books.food, books.checking, "already in"),
            (transfer, books.visa, "already uses 'Visa'"),
            (books.paycheck, savings, "reconciled cannot be moved")]:
        with pytest.raises(LedgerError, match=message):
            move(books, txn, to)
    books.conn.execute("UPDATE splits SET cleared = 'reconciled' WHERE transaction_id = ?"
                       " AND account_id = ?", (transfer, books.visa))
    with pytest.raises(LedgerError, match="reconciled in another account"):
        move(books, transfer, savings)
    with pytest.raises(NotFound):
        move(books, books.card, savings)  # not in Checking
    with pytest.raises(NotFound):
        move(books, books.food, 9999)
    assert books.splits(books.food)[books.checking] == (-5000, "uncleared")


def add(books, account=None, **fields):
    return ledger.create_transaction(books.conn, account or books.checking,
                                     TransactionChange(**fields), books.ident)


def test_new_payment_with_category(books):
    txn = add(books, date="2/3/2026", check_number="101", payee="Market",
              payment="12.34", category="groceries", memo="milk", cleared="cleared")
    assert books.splits(txn) == {books.checking: (-1234, "cleared"),
                                 books.groceries: (1234, "uncleared")}
    t = books.conn.execute(
        "SELECT t.txn_date, t.check_number, t.memo, t.origin_installation_id,"
        "       t.created_by, p.name FROM transactions t JOIN payees p ON p.id = t.payee_id"
        " WHERE t.id = ?", (txn,)).fetchone()
    assert tuple(t) == ("2026-02-03", "101", "milk", books.ident.installation_id,
                        books.ident.user_id, "Market")
    # The existing payee was reused.
    assert books.conn.execute(
        "SELECT count(*) FROM payees WHERE name_key = 'market'").fetchone()[0] == 1
    row = ledger.register(books.conn, books.checking)["rows"][-1]
    assert row["id"] == txn and row["category"] == "Groceries"
    assert row["balance"] == 100000 - 5000 - 10000 - 1234


def test_new_deposit_and_transfer_in_a_liability(books):
    txn = add(books, books.visa, date="2026-02-04", deposit="25", category="[Checking]")
    assert books.splits(txn) == {books.visa: (2500, "uncleared"),
                                 books.checking: (-2500, "uncleared")}


def test_new_transaction_without_category_is_uncategorized(books):
    txn = add(books, date="2/5/2026", payment="1")
    other = [a for a in books.splits(txn) if a != books.checking][0]
    assert books.conn.execute("SELECT name FROM accounts WHERE id = ?",
                              (other,)).fetchone()[0] == "Uncategorized"


def test_new_transaction_with_no_amount_is_zero(books):
    txn = add(books, date="2/5/2026", payee="Nobody", category="Auto")
    assert books.splits(txn) == {books.checking: (0, "uncleared"),
                                 books.auto: (0, "uncleared")}


def test_new_transaction_is_audited(books):
    txn = add(books, date="2/5/2026", payment="3", category="Auto")
    entry = books.conn.execute(
        "SELECT action, context, user_id, new_values FROM audit_log"
        " WHERE table_name = 'transactions' AND row_id = ?", (txn,)).fetchone()
    assert (entry["action"], entry["context"], entry["user_id"]) == (
        "insert", "ui", books.ident.user_id)
    new = json.loads(entry["new_values"])
    assert [s["amount"] for s in new["splits"]] == ["-3.00", "3.00"]


@pytest.mark.parametrize("fields, message", [
    ({}, "needs a date"),
    ({"date": "soon"}, "not a date"),
    ({"date": "1/1/2026", "payment": "1", "deposit": "2"}, "not both"),
    ({"date": "1/1/2026", "payment": "lots"}, "not an amount"),
    ({"date": "1/1/2026", "category": "Nope"}, "no category"),
    ({"date": "1/1/2026", "category": "[Checking]"}, "its own account"),
    ({"date": "1/1/2026", "category": "Old Hobby"}, "archived"),
    ({"date": "1/1/2026", "cleared": "maybe"}, "uncleared, cleared or reconciled"),
])
def test_new_transaction_rules(books, fields, message):
    before = books.conn.execute("SELECT count(*) FROM transactions").fetchone()[0]
    with pytest.raises(LedgerError, match=message):
        add(books, **fields)
    assert books.conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == before


def test_new_transaction_needs_an_open_real_account(books):
    with pytest.raises(NotFound):
        add(books, books.groceries, date="1/1/2026")
    closed = add_account(books.conn, "Old Savings", "asset", "savings", archived=True)
    with pytest.raises(LedgerError, match="archived"):
        add(books, closed, date="1/1/2026")
