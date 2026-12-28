# Household Finance

A local, private replacement built for one household's
personal finances. It covers manual transaction entry, budgeting, reconciliation
and reports. It never connects to banks or cloud services.

> **Status:** early development. The SQLite schema
> ([src/household_finance/schema.sql](src/household_finance/schema.sql)) and
> the QIF importer work from the command line. Implementation details agreed
> during planning are in [docs/design-notes.md](docs/design-notes.md). The
> web UI lists the accounts and shows each account's register, where
> transactions can be entered and edited (split transactions inline, under
> their row), and the budget ledger, where budget entries and budget
> schedules can be entered and edited. Running budget schedules, budget vs.
> actual and other reports are not written yet.

## Goals

- **Replace Quicken.** Bring over existing history through Quicken's QIF export
  and continue from there.
- **Keep data local.** Everything is stored in one SQLite database file. The
  web UI is served only on `127.0.0.1`.
- **Support several household members.** There are no passwords: each person
  picks their name from a list, and the app pre-selects one based on the
  Windows username and computer name. Every change records who made it.
- **Stay simple.** USD only. No investment tracking, no bank downloads, no
  sync server and no database server to install.

## Features (planned)

- Double-entry bookkeeping with split transactions
- Hierarchical accounts and categories (for example `Auto:Fuel`)
- Archiving of accounts and categories: archived ones keep all their history
  and still appear in reports, but are not offered when entering new
  transactions
- Payees with default categories, and tags (Quicken classes import as tags)
- Scheduled and recurring transactions, with optional automatic entry
- Statement reconciliation
- Envelope-style budgeting: budget amounts are kept in their own ledger,
  apart from the books. Regular allocations come from a recurring schedule,
  unspent budget carries forward, and budget can be moved between
  categories. Over/under budget is available for any date range
- Receipt and document attachments (files stored on disk)
- Full audit log of inserts, updates and deletes
- QIF import, with batches that can be rolled back (working)

## Primary and satellite installations

The program can run on more than one computer without a shared server:

- One installation is the **primary**. It holds the authoritative books, and
  reconciliation happens only there.
- Other installations are **satellites**, such as a laptop used for entering
  transactions while away. A satellite exports its unreconciled transactions
  to a human-readable JSON file.
- The primary imports that file. Records are matched by UUID, so importing the
  same file twice is safe. Satellite accounts, payees, tags and users are mapped
  to local ones once, and the mapping is remembered for later imports.
- Deletions are not propagated, and there is no general two-way merge.
- A satellite is created, and later refreshed, by copying the primary's
  database file to another computer or Windows user. Each copy recognizes
  itself by the Windows user and computer name, so no setup questions are
  asked. A setting lets another installation claim the primary role.

## Data model

The schema in [src/household_finance/schema.sql](src/household_finance/schema.sql)
needs SQLite 3.37 or later for STRICT tables. The SQLite built into Python
3.12 and later is recent enough, so nothing has to be installed. Key
conventions:

| Topic        | Convention                                                                                                                                                                           |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Double entry | Every transaction has one or more splits, and the splits sum to zero. Categories are accounts of kind `income` or `expense`.                                                         |
| Signs        | Positive amounts are debits and negative amounts are credits. Liability, income and equity balances are therefore stored as negative numbers, and the UI flips the sign for display. |
| Money        | Integer cents (`-12000` is -$120.00), never floating point. Python code uses `decimal.Decimal`.                                                                                     |
| Time         | Dates are `YYYY-MM-DD` text; timestamps are UTC text, `YYYY-MM-DD HH:MM:SS`.                                                                                                        |
| Identity     | Integer primary keys are used for joins. 16-byte UUIDs give records a stable identity across installations.                                                                         |
| Names        | Names are unique without regard to case or accents, using a `name_key` column the app fills in.                                                                                     |
| Auditing     | `created_by`, `updated_by`, `updated_at` and `audit_log` rows are written by the application, not by triggers.                                                                      |

Useful views:

- `v_account_paths`: the full colon-separated path of every account
- `v_selectable_accounts`: the accounts and categories that are not archived,
  for the pickers used when entering transactions
- `v_account_balances`: current, cleared and reconciled balance per account, in cents
- `v_unbalanced_transactions`: an integrity check that should always return no rows
- `v_budget_activity`: budgeted and actual amounts per category and date, for
  budget vs. actual over any date range

### Creating the database

The program creates the schema the first time it opens a new database file
(see [src/household_finance/db.py](src/household_finance/db.py)), with the
seed accounts `Opening Balances` (equity) and `Uncategorized` (expense). On
first run the app will also create, without prompting, the installation
record (marked as the primary) and the first user, both from the current
Windows user and computer. Each connection turns on foreign keys and
write-ahead logging.

## Technology

- Python back end using FastAPI, served by uvicorn (installed by `pip install`)
- Local web UI in the browser
- SQLite through Python's built-in `sqlite3` module

## Repository layout

```
docs/
  design-notes.md  Export/import format and rules, QIF import, performance, backups,
                   budgeting
src/household_finance/
  schema.sql       SQLite schema, version 3
  db.py            Connections, schema creation, transactions, backups
  money.py         Cents <-> Decimal
  audit.py         audit_log rows and transaction and budget snapshots
  identity.py      Which installation and user is running (created on first open)
  ledger.py        Account list, registers, adding and editing transactions
  budget.py        Budget ledger and budget schedules: reading and editing
  qif/             QIF parser, transfer matching, import plan, budget
                   conversion, database writer
  web/             Local web server (localhost only) and the browser UI files
tests/             pytest suite; fixtures are synthetic, never real data
```

## Installation

These steps are for Windows. Run the commands in a Command Prompt or
PowerShell window.

1. **Install Python 3.12 or later** from
   [python.org/downloads](https://www.python.org/downloads/). In the
   installer, tick **Add python.exe to PATH**. Check it from a new window:

   ```sh
   python --version
   ```

2. **Install Git** from [git-scm.com](https://git-scm.com/downloads/win),
   keeping the installer's default choices.

3. **Download the program.** Choose a parent folder; the program goes in a
   `home-finances` folder inside it. If the repository is private, Git asks
   you to sign in to GitHub the first time.

   ```sh
   cd %USERPROFILE%\Documents
   git clone https://github.com/richapex/home-finances
   cd home-finances
   ```

   In PowerShell, use `cd $env:USERPROFILE\Documents` for the first line.

4. **Create the program's Python environment and install it.** This
   downloads FastAPI and uvicorn, so the computer needs an internet
   connection this one time.

   ```sh
   python -m venv .venv
   .venv\Scripts\python -m pip install -e .
   ```

5. **Start the program.** Give it the database file; a new, empty one is
   created if the file does not exist. It listens on `127.0.0.1` on an unused
   port and opens the default browser. Press Ctrl+C in the window to stop it.

   ```sh
   .venv\Scripts\python -m household_finance.web --db home.sqlite
   ```

   Add `--no-browser` to skip opening the browser, or `--port N` to use a
   fixed port.

### Updating

From the `home-finances` folder, download the latest version and reinstall,
which picks up any new required packages:

```sh
git pull
.venv\Scripts\python -m pip install -e .
```

## Using the register

The accounts are listed on the left, grouped by type, with their balances.
Archived accounts are hidden unless **Show archived** is ticked. Click an
account to see its register: two lines per transaction, like a checkbook,
oldest at the top and the newest at the bottom. The latest 500 transactions
are shown; a button at the top loads earlier ones.

Click any value (date, number, payee, payment, deposit, category or memo) and
type over it. **Enter** saves, **Tab** saves and moves to the next value, and
**Escape** puts the old value back. Click the **Clr** column to mark a
transaction cleared or not cleared. Tab also stops at **Clr**, between the
payment and the deposit: type **C** to mark the transaction cleared, **R** to
mark it reconciled, or delete the letter to mark it not cleared. Only the
primary installation can mark a transaction reconciled or take an **R** off.
Dates can be typed as `M/D/YYYY`,
`M/D/YY` or `M/D` (this year). Transfers show the other account in brackets,
such as `[Visa]`. A new payee name is added to the payee list.

To add a transaction, use the blank row at the end of the register. Its date
starts as today. Fill in the values, using **Tab** to move between them. Then
press **Enter**, or click the row's **Enter** button, to record the
transaction. Tab past the memo goes to that button. A payment and a deposit
cannot both be filled in: typing one empties the other. With no category, the
transaction goes to `Uncategorized`. Once it is recorded, the blank row starts
over and keeps the date you typed. **Clear** empties the row. What you type in
the blank row is kept if you look at another account. If a row has not been
recorded when you click **Close**, you are asked whether to record it.
Archived accounts have no blank row.

Some values cannot be changed here:

- A reconciled transaction (**R**) keeps its date, amount and category. Take
  the **R** off first to change them.
- A split transaction (`--Split--`) keeps its amount and category until the
  split editor is written. Hover over `--Split--` to see the splits.
- A transaction cannot be moved to an archived category.

Every change is recorded in the audit log with the user who made it.

## Development

Install the test tools as well, and run the tests:

```sh
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
```

JSON endpoints are under `/api`. Add `--api-docs` to list them and try them
at `/docs`. That page loads its scripts from the internet, so it is off by
default.

## Importing from Quicken

Export from Quicken with **File → Export → QIF File**, choosing all accounts.
Keep the file outside this folder. Then:

```sh
# Check the file. Writes nothing.
.venv\Scripts\python -m household_finance.qif report export.qif --year 2025

# Import into a scratch database first (the file is created if missing).
.venv\Scripts\python -m household_finance.qif import export.qif --db scratch.sqlite

# List imports, and undo one.
.venv\Scripts\python -m household_finance.qif batches --db scratch.sqlite
.venv\Scripts\python -m household_finance.qif rollback 1 --db scratch.sqlite
```

The report shows each account's balance, cleared balance and reconciled
balance to compare with Quicken, transfers that need review, and warnings.
Add `--register NAME` to list one account's transactions with a running
balance. Importing or rolling back a database that already holds
transactions first writes a backup to a `backups` folder next to it. The
same file cannot be imported twice unless its earlier batch was rolled back
or `--allow-duplicate` is given.

### Hidden accounts

A QIF export does not say which accounts are hidden (or closed) in Quicken.
To import them as archived, list them in a text file next to the QIF file
with the same name and the extension `.archived-accounts`. For
`export.qif`, that is `export.archived-accounts`. Write one account name
per line, spelled as in Quicken (case does not matter, and blank lines are
ignored):

```text
Chase
HSBC Savings
old - Discover Bank
```

If a name is not an account in the QIF file, `report` and `import` stop and
write nothing. An account that is already in the database is not changed.

### Converting the Quicken budget account

The household's Quicken file budgets with a makeshift "Budget distribution"
account. These options turn it into budget entries and archive the
categories kept under the "Zeroed" parents (details in
[docs/design-notes.md](docs/design-notes.md), section 7). They work with both
`report` and `import`:

```sh
.venv\Scripts\python -m household_finance.qif import export.qif --db scratch.sqlite ^
  --budget-account "Budget distribution" --budget-offset "Budget distributed" ^
  --allocation-payee "Budget Distribution" ^
  --archive-parent "Zeroed Income Categories" ^
  --archive-parent "Zeroed Expense Categories" ^
  --budget-schedule
```
