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
    assert len(rows[2]["splits"]) == 3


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
    with pytest.raises(LedgerError, match="reconciled"):
        books.change(books.paycheck, cleared="uncleared")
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
    with pytest.raises(LedgerError):
        books.change(books.food, cleared="reconciled")


def test_transaction_must_be_in_the_account(books):
    with pytest.raises(NotFound):
        books.change(books.card)  # card is not in Checking
    with pytest.raises(NotFound):
        books.change(9999)
