# Design notes

Decisions agreed during planning that are not captured by
[README.md](../README.md) or
[src/household_finance/schema.sql](../src/household_finance/schema.sql). Read this
before implementing export/import, the QIF importer, account registers or
backups.

## 1. JSON export file format

A satellite exports its unreconciled transactions to one human-readable JSON
file. Structure:

```json
{
  "format": "household-finance-export",
  "format_version": 1,
  "exported_at": "2026-11-19T14:32:00Z",
  "source_installation": { "uuid": "…", "name": "Laptop" },
  "exported_by": { "uuid": "…", "name": "Pat" },

  "accounts": [
    { "uuid": "…", "path": "Visa", "kind": "liability", "subtype": "credit_card" },
    { "uuid": "…", "path": "Groceries", "kind": "expense", "subtype": "category" }
  ],
  "payees": [ { "uuid": "…", "name": "Safeway" } ],
  "tags":   [],
  "users":  [ { "uuid": "…", "name": "Pat" } ],

  "transactions": [
    {
      "uuid": "…",
      "date": "2026-11-17",
      "payee": "…payee uuid…",
      "check_number": null,
      "memo": "",
      "created_by": "…user uuid…",
      "created_at": "2026-11-17T18:05:12Z",
      "updated_at": "2026-11-17T18:05:12Z",
      "splits": [
        { "uuid": "…", "account": "…Visa uuid…",      "amount": "-120.00", "cleared": "uncleared", "memo": "", "tags": [] },
        { "uuid": "…", "account": "…Groceries uuid…", "amount": "100.00",  "cleared": "uncleared", "memo": "", "tags": [] },
        { "uuid": "…", "account": "…Household uuid…", "amount": "20.00",   "cleared": "uncleared", "memo": "", "tags": [] }
      ]
    }
  ]
}
```

Rules:

- **Amounts are strings** with exactly two decimals (`"-120.00"`), parsed
  with `decimal.Decimal`. Never serialize money as a JSON number.
- UUIDs are written in the standard hyphenated text form.
- Timestamps are UTC with a `Z` suffix; dates are `YYYY-MM-DD`.
- The `accounts`, `payees`, `tags` and `users` sections list **only the items
  referenced** by the exported transactions, with both UUID and a readable
  name or full colon-separated path. This is how accounts or payees created on
  the satellite travel with their transactions.
- Transactions refer to those items by UUID.

## 2. Export and import rules

### Which transactions are exported

- Any transaction with **at least one split that is not `reconciled`**. A
  transfer can be reconciled on one side but not the other, so the check is
  per split.
- Optional filters: "entered on this installation"
  (`origin_installation_id`) and "changed since the last export".
- Re-exporting the same transactions is harmless because import is
  idempotent, so exports do not need to track exactly what was sent. Each
  export is logged in the `exports` table.

### How the primary imports a file

1. **Validate the file:** reject an unknown `format`, or a `format_version`
   newer than the app supports. Every transaction must have at least one split,
   and its splits must sum to zero.
2. **Map reference data** (accounts, payees, tags, users), in this order:
   - a remembered mapping in `import_mappings` for this source installation;
   - a local row with the same UUID;
   - a local row with the same name or path;
   - otherwise show the mapping screen: "Create new" or "Map to existing…".
   Save every choice in `import_mappings` so the screen appears only once.
3. **Apply each transaction by UUID:**

   | Situation on the primary | Action |
   | --- | --- |
   | UUID not present | Insert it, with `import_batch_id` set |
   | Present and identical | Skip |
   | Present but different | Show local and incoming versions side by side; the user chooses which to keep |
   | Present and any split already `reconciled` | Never overwrite; list it in the import summary as skipped |

4. **Run the whole import in one database transaction.** If anything fails,
   nothing is applied. Record counts in `import_batches` and write
   `audit_log` rows with `context = 'json_import'`.
5. The import summary also lists transactions that landed on archived
   accounts (see the archiving rules in schema.sql).

### Known limitations (accepted)

- **Deletions do not propagate.** A transaction deleted on the satellite after
  export stays on the primary. The import preview makes this easy to spot.
- **No general merge.** Reconciliation happens only on the primary.

## 3. Refreshing satellites

Data flows in two directions, by two different mechanisms:

| Direction | Mechanism | Contents |
| --- | --- | --- |
| Satellite → primary | Incremental JSON export (above) | Unreconciled transactions only |
| Primary → satellite | Full database copy | Everything, replacing the satellite's data |

The full copy keeps satellites' accounts, payees, history and reconciled
status current. It is a copy of the primary's SQLite file, made with SQLite's
online backup (`db.backup`) so it is consistent even while the primary is
running. Before replacing its data, the satellite should warn if it holds
transactions that have not been exported to the primary since they were last
changed.

Creating a satellite works the same way: copy the primary's database file to
another computer or another Windows user's profile and open it there.

### Which installation am I?

The `installations` table is copied along with everything else, so no row in
it can be flagged "this is me". Instead:

- When the app opens a database, it finds its own row by matching the
  current Windows user name and computer name (case-insensitive).
- If no row matches, the file has been copied somewhere new. The app adds a
  row without prompting: a new UUID, `is_primary = 0`, and a name such as
  "Rich on DEN-PC" (the user can rename it later).
- An installation is the primary if its own row has `is_primary = 1`.
- When the app creates a new, empty database, the current user and computer
  become the primary.
- The match is per database file. Two unrelated databases in the same Windows
  account each have their own `installations` table and their own primary.
  A copy of a database kept in the same Windows account, on the same
  computer, matches the same row as the original, so it also considers
  itself the primary.

### Claiming the primary

A setting, "Make this installation the primary", moves `is_primary` from the
current primary's row to this installation's row in one database transaction,
and writes an `audit_log` row. Use it after moving the books to a new
computer or Windows account, or after renaming either one (a rename looks like
a new installation).

The claim changes only this copy of the database. The former primary's file
still says it is the primary, so it should be refreshed from the new
primary (it then becomes a satellite) or no longer used.

## 4. QIF import from Quicken for Windows

### Source

- The existing data is in the latest **Quicken for Windows**.
- Export with **File → Export → QIF File**, choosing all accounts.
- QIF may drop or simplify some data, such as attachments and some
  scheduled-bill details. Expect to recreate scheduled transactions by hand.

### Mapping

| QIF | This app |
| --- | --- |
| `!Account` blocks, `!Type:Bank` / `CCard` / `Cash` / `Oth A` / `Oth L` | `accounts` with matching kind/subtype |
| `!Type:Invst` accounts | **Skipped** (no investment tracking) |
| Category list, `Auto:Fuel` | Parent/child `accounts` of kind income/expense |
| `L[Account Name]` | Transfer to that account |
| `/Class` after a category | Tag |
| `P` payee | `payees` (create on first use) |
| `N` | `check_number` |
| `M` | memo |
| `C*` | `cleared` |
| `CX` | `reconciled` (no `reconciliation_id`) |
| `S` / `E` / `$` lines | One split each |
| No category | The system `Uncategorized` account |
| Opening Balance record | Transaction against the system `Opening Balances` account |

Quicken's date format varies (for example `1/ 5'26`); the parser must handle
these. Keep the original QIF account/category name in `source_ref`.

### Transfers: the riskiest part

A transfer appears in **both** accounts' registers in a QIF export. The
importer must merge the two halves into a single double-entry transaction:

- Match on date, opposite amount, and each side naming the other with
  `[Account]`. Split transactions can contain transfer lines, which must be
  matched against the other account's whole transaction.
- Keep each side's own cleared status on its own split.
- Report unmatched halves for review rather than guessing.

### Implementation rules (src/household_finance/qif)

The importer works in three stages. `parser.py` reads the file into typed
records. `plan.py` turns those into a database-independent **import plan**:
the accounts, payees and tags to create, plus balanced transactions.
`writer.py` inserts the plan as one import batch. Rules decided while
building it:

- **Transfer merge.** Matched register transactions are merged into one
  transaction. It contains each register transaction's own account split plus
  its unmatched lines. A matched pair of transfer lines is dropped, because
  the other side's account split already represents it. So a merged group
  always balances, including a split with several transfer lines.
- **Matching order.** Same date first, then up to 7 days apart (the
  `--date-window` option). A date mismatch is accepted but reported, and the
  transaction takes the date of its primary half: the split side, or else the
  half that appears first in the file.
- **Unmatched transfer line.** It still posts to the named account, so the
  register it came from keeps the right balance, and it is listed for review.
  If both halves exist but fail to match, the target account is
  double-counted. Comparing balances with Quicken catches this.
- **Accounts without a register in the file**, meaning investment accounts
  and accounts that are named in `[...]` but were not exported, are created
  as placeholders (`investment` / `retirement` / `other_asset`). Transfers to
  them post there without being reported, so their balance shows only net
  transfers. Investment registers themselves are skipped.
- **Self-transfer** (`L[Checking]` inside Checking, Quicken's opening balance
  record) posts to `Opening Balances`.
- **Cleared status of category splits** copies the register's status. If
  category splits stayed `uncleared`, every imported transaction would count
  as unreconciled and be exported from satellites forever.
- **Name clash** between a top-level category and an account (for example
  account `Mortgage` and category `Mortgage:Interest`): the category is renamed
  to `Mortgage (category)`. Names are compared case- and accent-insensitively,
  the same way as the database's `name_key` columns. A `:` in an account name
  becomes `-`.
- **Categories used but not listed** are created as income if their net
  register amount is positive, otherwise expense. A child takes its parent's
  kind.
- **Split totals** that differ from the transaction amount put the remainder
  in `Uncategorized` and add a warning.
- **Tags.** A Quicken class is kept as one tag, even when it has a `:`
  subclass (for example `Business:Travel`). A class on a matched transfer line
  goes on the other account's split.
- **Payee and memo of a merge.** The payee, check number and memo come from
  the primary half. A memo on the other half is kept on its account split
  when it differs from the header memo.

Writing to the database (`writer.py`):

- **One database transaction per import.** If anything fails, including the
  final `v_unbalanced_transactions` check, nothing is written. The
  `import_batches` row records the counts and a note listing any archived
  accounts the import posted to.
- **Existing accounts, payees and tags are reused**, matched by path or name
  `name_key`. Importing into a database where a name already exists with a
  different kind (for example an asset account `Groceries` when the file needs
  a category) is refused, with a message to rename one of them.
- **Created rows carry `import_batch_id`** (accounts, payees, tags and
  transactions), so a rollback knows what the batch created.
- **Audit.** There is one `audit_log` row per created account, payee, tag and
  transaction. A transaction's row includes its splits, with money written as
  strings.
- **The same file twice** (same SHA-256) is refused while its earlier batch is
  still `completed`. `--allow-duplicate` overrides this.
- **Rollback** deletes the batch's transactions and then whichever of its
  accounts, payees and tags nothing else uses. Rows that are still in use are
  kept and listed. Rollback is refused if any of the batch's splits belongs to
  a reconciliation done after the import.
- **Backups.** The command line backs up the database before an import or a
  rollback when the database already holds transactions.
- **Speed.** About 20,000 transactions import in roughly 7 seconds.

Commands are in the README ("Importing from Quicken").

### Validation

1. Import into a **scratch database** first, never straight into the real one.
2. Compare every account's ending balance and reconciled balance with Quicken.
3. Spot-check category totals for a couple of years against Quicken reports.
4. Check that `v_unbalanced_transactions` returns no rows.
5. Only then import into the real database. A bad import can be rolled back
   by its `import_batches` row.

## 5. Running balances and performance

- Do not store running balances.
- An account register page of N rows gets its starting balance from one
  `SUM(amount)` of the account's splits before the page, then a window
  function over only the visible rows:
  `SUM(amount) OVER (ORDER BY txn_date, transaction_id, id)`.
  The cost stays roughly constant as history grows.
- The covering index `ix_splits_register` makes these sums index-only.
- Fallback, only if measurement shows it is needed: a
  `balance_snapshots(account_id, as_of_date, balance)` table, with
  balance = snapshot + splits since the snapshot.

## 6. Backups

- Back up the primary's database file on a schedule, for example daily, to a
  different drive or a cloud folder. Use `db.backup`, which runs SQLite's
  online backup. Never copy the `.sqlite` file directly while the app is
  running: in WAL mode, recent changes may still be in the `-wal` file.
- Take a backup automatically before any import (QIF or JSON) and before a
  satellite refresh. The QIF command line already does this.
- Attachment files on disk must be backed up alongside the database file.

## 7. Budgeting

### Background

In Quicken the household budgets with a makeshift account, **Budget
distribution**. Every month, two scheduled transactions ("Monthly Budget
Distribution 1" and "2", split in two because of Quicken's limit on split
lines) put a negative amount in each budgeted category. The offset goes to a
**Budget distributed** category, and the account itself nets to zero.
Reports that exclude the account show actual spending; reports that include
it show how far over or under budget each category is, for any period.
Unspent budget carries forward. Distributions were twice a month (each
paycheck) until retirement, and monthly from April 2026.

Reports were usually viewed **all-time**, from the earliest transaction up to
now. Other Budget distribution transactions ("Category Reallocation",
"Redistribution", and ones named after a payee as a hint to why) adjust those
all-time over/under numbers. Most move budget between categories; some add or
remove budget overall by offsetting against Budget distributed. The "Zero
Unused Category totals" transactions are the same kind of adjustment: they
bring a category's all-time over/under to zero before the category is
archived. Quicken has no hidden flag for categories, so archiving meant moving
them under **Zeroed Income Categories** or **Zeroed Expense Categories**.

This is envelope budgeting with rollover, and it fits how the household works
better than a fixed amount per month. The new app keeps the mechanism but
moves it **out of the financial books**, so real balances and spending
reports never need to exclude anything.

### Model (schema.sql, "Budget")

- **Budget entries** (`budget_entries` + `budget_entry_lines`) form a separate
  ledger. Each line is a category and an amount.
- **Sign:** a line has the same sign as the actual splits it is compared
  with (+41000 budgets $410 of Groceries; -500000 expects $5,000 of salary).
  For every category, over/under = actual - budgeted. Quicken's Budget
  distribution amounts have the opposite sign.
- **Kinds:** `allocation` (the regular amounts) and `adjustment` (anything
  else, with a memo saying why). An adjustment may move budget between
  categories (its lines net to zero) or add or remove budget overall (they do
  not); both are normal.
- **Budget vs. actual for any range** comes from `v_budget_activity`: sum the
  budgeted and actual columns over the range, per category. The all-time
  view, from the first entry up to today, is each category's carried-over
  balance and is the default.
- **Archiving and budgets.** Archiving a category whose all-time over/under
  is non-zero offers an adjustment that brings it to zero, which is what the
  "Zero Unused Category totals" transactions did by hand.
- **Budget schedules** (`budget_schedules` + `budget_schedule_lines`) are the
  recurring template: the job the two Quicken scheduled transactions do now.
  When one is due, the app creates an `allocation` entry from it (or reminds,
  if `auto_enter` is off) and advances `next_due_date`. Generated entries are
  ordinary records, so changing a schedule later does not change past
  periods.
- **Primary only.** Budget entries and schedules are created and run only on
  the primary installation. Satellites get them with the full database
  refresh; they are not in the JSON export.
- A category with budget entries or schedule lines cannot be deleted
  (`ON DELETE RESTRICT`). It can be archived, and its budget history stays in
  reports.

### Budget ledger in the UI (budget.py, web/static/budget.js)

- "Budget ledger" at the end of the sidebar shows the budget schedules at the
  top and the budget entries below them, oldest first, newest at the bottom.
  Each entry or schedule is one row with its Income and Spending totals; its
  ▸ button opens it to show its lines. One is open at a time, as with split
  transactions in a register: opening another closes the first, asking
  about a new line typed there but not added.
- **Amounts are shown as "how much is budgeted"**, whatever the category's
  kind: 410.00 of Groceries, 5,000.00 of Salary. The UI and API never see
  the stored signs; budget.py converts. Income lines are in the Income
  column, spending lines in Spending; a negative amount takes budget away.
  Changing a line's category keeps the shown amount.
- Values are typed over as in a register. The blank row at the end adds an
  entry with its first line (an entry always has at least one line); the
  blank line inside an open entry or schedule adds a line. Right-click:
  Duplicate, New schedule from this entry (archived categories left out,
  repeated categories added together), Delete. A schedule's frequency, end
  date, auto-enter and active flag are in its Settings dialog.
- Nothing can be changed on a satellite; the server refuses it too.
- **Running schedules** (`budget.run_due_schedules`): each time the program
  starts on the primary, every active, auto-entered schedule whose next due
  date is today or earlier makes its `allocation` entries, one per due date
  missed, each dated on its due date, and its next due date moves past today.
  So a monthly schedule due on month-ends adds that month's allocation the
  first time the program is opened on or after the last day of the month.
  Lines on archived categories are left out (no entry if none is left). A
  schedule past its end date, or a "once" schedule that has run, becomes
  inactive. Schedules with auto-enter off stay due; reminders are not written
  yet. Monthly-type steps keep a month-end date at month-end; semimonthly runs
  on the 15th and the last day. The audit context is `scheduler`, and the
  first page load after start shows a notice of what was added.

### QIF import conversion (src/household_finance/qif/budget.py)

Turned on by command-line options that name the budget account, its offset
category, the payee text that marks allocations and the "archive" parents,
so nothing is hard-coded (commands in the README). It runs on the import
plan, after transfer matching. For each transaction with a split in the
budget account:

- **Only categories** (the usual case): becomes a budget entry. Each category
  split of amount `a` becomes a budget line of `-a`; budget account and
  offset category splits are dropped. Payee and memo become the entry memo.
  Allocation payees make `allocation` entries, with the two halves of one
  date combined into one line per category; everything else is an
  `adjustment`.
- **Involves a real account, budget account split non-zero:** the account
  was used as a clearing account. The transaction is merged with the
  categories-only transaction of the same date and opposite budget account
  amount, which stays real. These are the 1996–2004 stock donations
  ("Value of ESPP Donation" + the church), so the donations are real charity
  expenses. Quicken's actual-only reports left them out.
- **Involves a real account, budget account split zero:** stays real without
  that split. Each real-account split keeps the category split of exactly
  opposite amount; the other category splits, if they net to zero, become a
  budget adjustment. For the 2010–2013 "ESPP Donation" transactions the real
  part is ESPP → ESPP Withdrawn, and the Church / CarSav pair becomes an
  adjustment: the ESPP account was once meant to pay for a car, so donating
  from it increased the CarSav budget. If the rest does not net to zero, all
  category splits stay real and the report lists the transaction.
- **Equity only** (the budget account's opening balance): dropped, which
  changes Opening Balances by the same amount.
- Categories under the archive parents become archived top-level categories
  (the original QIF name stays in `source_ref`), and the parents go away.
- The budget account and offset category are not created.
- `--budget-schedule` creates a monthly budget schedule from the latest
  allocation, due one month later (a month-end date stays a month-end date).
- **Built-in check:** the conversion refuses to finish unless every real
  account and every category's actual - budgeted, per date, equals the
  totals before the conversion. The report lists merges, split-off
  adjustments and dropped transactions under "To review".
- Rollback deletes the batch's budget entries and schedule too.

On the household data (2026-11-21): 1,609 budget account transactions became
742 allocations and 111 adjustments; 6 clearing pairs were merged, 7 real
transactions kept (4 with budget moves split off) and 1 opening balance
dropped; 58 categories archived. Compared with an import without
conversion, all real account balances match except Opening Balances
(-$16,273.00, the dropped opening balance), and actual - budgeted matches
for all 2,376 category-years.

## 8. Reports

### Approach

Quicken has dozens of report types, each with its own Customize dialog. The
household uses two of them: budget vs. actual for each category, and all
transactions in one or more categories. So the app has those two reports,
plus a one-page budget status, and no general report builder. The first two
are linked: a total in the first opens the transactions behind it in the
second.

Rules for both:

- **Few settings.** A date range (presets plus a custom range) and a few
  checkboxes. No options for columns, fonts, layout or subtotals.
- **Drill down instead of configuring.** Detail comes from clicking a
  number, not from building a more detailed report.
- **Settings in the address.** A report's settings are kept in the page
  address (`#budget-report?range=this-year`) as well as between visits, so
  a bookmark is a saved report.
- **Double-entry removes options.** Reports count category splits, so
  transfers between real accounts never appear and need no setting, and a
  split transaction is counted line by line.
- **Escape hatch.** Anything unusual can be answered with CSV export (not
  written yet) or SQL against the SQLite file, so the report screens do not
  need to cover every case.

### Budget vs. actual (reports.py, web/static/report.js)

- "Budget vs. actual" under Reports in the sidebar. `GET
  /api/reports/budget?from=&to=&archived=` returns it, from
  `v_budget_activity`.
- **Date range:** All time (the default, up to today), this month, last
  month, this year, last year, last 12 months, or custom. Both ends are
  included. All time shows each category's carried-over balance.
- **Columns:** Budgeted, Actual, Under / over, all in shown amounts (income
  and spending both positive). Under / over is budgeted - actual for
  spending, so over budget is negative, and actual - budgeted for income and
  Net, so less than expected is negative. Negative is always the unfavorable
  side, and is red. (The stored amounts keep the sign rule in section 7.)
- **Rows:** an Income section and a Spending section, each in category-tree
  order with a total, then Net (income less spending). A parent's amounts
  include its subcategories; its ▸ button folds them away (remembered). When
  a parent has amounts of its own as well, an "(itself)" line under it shows
  them.
- **Hidden by default:** categories with no budget and no actual in the
  range, and archived categories. Archived ones are not dropped: each
  section adds them together in one "Archived categories (N)" row, and the
  totals and Net include them, so the totals are always the whole books and
  the rows shown add up to them. A checkbox lists them individually.

### Budget status (reports.py, web/static/status.js)

- "Budget status" under Reports in the sidebar (`#budget-status`). `GET
  /api/reports/budget-status` returns it. It has no settings.
- **Rows:** only categories with a current allocation: a line on an active
  budget schedule that has not ended, on a category that is not archived.
  Subcategories without one, archived ones included, are merged into the
  nearest category above that has one (the tooltip lists them). A
  subcategory with one has its own row and is not in its parent's amounts,
  so nothing is counted twice. Categories with no allocation at or above
  them are not in the report, so its totals are not the whole books.
- **Monthly and Annual budget** come from the schedules as they are now, not
  from past entries: annual is 12 times a monthly schedule's amount. Other
  frequencies are converted by runs per year; "once" schedules do not count.
- **Last 12 months** is the actual amount for the 12 months ending today.
- **Under / over** is all time through today, with the same sign as in
  Budget vs. actual: under budget is positive, over budget is negative (red).

### Transactions in categories (not written yet)

- Filter: one or more categories (a parent includes its subcategories) and
  the same date range.
- Columns: Date, Account, Payee, Category, Memo, Amount, with a total. One
  row per category split, so a split transaction shows only its matching
  lines. Clicking a column heading sorts by it; clicking a row opens the
  transaction in its account's register.
- From Budget vs. actual: clicking a category's Actual opens this report for
  that category and range; clicking Budgeted will show that category's
  budget ledger lines.
