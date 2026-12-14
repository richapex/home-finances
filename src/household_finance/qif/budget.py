"""Convert a Quicken "budget account" into budget entries.

Some households budget in Quicken with a makeshift asset account: each
period a transaction puts a negative amount in every budgeted category, and
the offset goes to a "budget offset" category, so the account nets to zero.
Reports that include the account show over/under budget; reports that
exclude it show actual amounts. This module moves that mechanism out of the
books, into the budget ledger (see schema.sql, "Budget").

For each planned transaction with a split in the budget account:

* Categories only: becomes a budget entry. A category split of amount ``a``
  becomes a budget line of ``-a`` (over/under = actual - budgeted keeps its
  value); budget account and offset category splits are dropped. Payees
  matching ``allocation_payees`` make ``allocation`` entries, combined per
  date; everything else is an ``adjustment``.
* Involves a real account, budget account split non-zero: the account was a
  clearing account. Merged with the categories-only transaction of the same
  date and opposite budget account amount, which then stays real.
* Involves a real account, budget account split zero: stays real without
  that split. Each real-account split keeps the category split of exactly
  opposite amount; the other category splits, if they net to zero, become a
  budget adjustment (for example moving budget between categories as part
  of a stock donation).
* Equity only (the budget account's opening balance): dropped.

Afterwards, every real account balance and every category's actual -
budgeted, per date, must equal the totals before the conversion.

Categories under ``archive_parents`` (Quicken has no hidden flag for
categories) become archived top-level categories, and the parents go away.
"""

from __future__ import annotations

import calendar
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .plan import (
    MAX_MEMO,
    UNCATEGORIZED,
    ZERO,
    ImportPlan,
    PlannedBudgetEntry,
    PlannedBudgetLine,
    PlannedBudgetSchedule,
    PlannedSplit,
    PlannedTransaction,
    path_key,
)
from .values import name_key


class BudgetOptionError(ValueError):
    """A budget option names something that is not in the file."""


@dataclass
class BudgetOptions:
    account: str  # the budget account, e.g. "Budget distribution"
    offset_category: str | None = None  # e.g. "Budget distributed"
    allocation_payees: tuple[str, ...] = ()  # payee text marking allocations
    archive_parents: tuple[str, ...] = ()  # e.g. "Zeroed Expense Categories"
    monthly_schedule: bool = False  # create a schedule from the latest allocation


def next_month(d: date) -> date:
    """Same day next month; the last day of a month maps to the last day."""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    last = calendar.monthrange(y, m)[1]
    if d.day == calendar.monthrange(d.year, d.month)[1]:
        return date(y, m, last)
    return date(y, m, min(d.day, last))


def convert_budget(plan: ImportPlan, opts: BudgetOptions) -> None:
    _Converter(plan, opts).run()


def _join(*texts: str | None) -> str:
    seen: list[str] = []
    for t in texts:
        if t and t not in seen:
            seen.append(t)
    return "; ".join(seen)[:MAX_MEMO]


class _Converter:
    def __init__(self, plan: ImportPlan, opts: BudgetOptions) -> None:
        self.plan = plan
        self.opts = opts
        account = plan.account(opts.account)
        if account is None or account.is_category:
            raise BudgetOptionError(f"budget account {opts.account!r} is not an account "
                                    "in the file")
        self.bkey = path_key(account.path)
        self.bpath = account.path
        self.okey = None
        if opts.offset_category:
            offset = plan.account(opts.offset_category)
            if offset is None or not offset.is_category:
                raise BudgetOptionError(f"budget offset {opts.offset_category!r} is not a "
                                        "category in the file")
            self.okey = path_key(offset.path)
            self.opath = offset.path
        self.stats: Counter[str] = Counter()
        self.uncategorized_used = False

    # -- helpers ------------------------------------------------------------------

    def is_budget(self, s: PlannedSplit) -> bool:
        return path_key(s.account) == self.bkey

    def is_offset(self, s: PlannedSplit) -> bool:
        return path_key(s.account) == self.okey

    def kind(self, s: PlannedSplit) -> str:
        acct = self.plan.account(s.account)
        if acct.is_category:
            return "category"
        return "equity" if acct.kind == "equity" else "real"

    def budget_amount(self, t: PlannedTransaction) -> Decimal:
        return sum((s.amount for s in t.splits if self.is_budget(s)), ZERO)

    def is_allocation(self, payee: str | None) -> bool:
        key = name_key(payee or "")
        return any(name_key(p) in key for p in self.opts.allocation_payees)

    def totals(self, transactions: list[PlannedTransaction],
               entries: list[PlannedBudgetEntry]) -> Counter:
        """(account key, date) -> actual - budgeted, for categories and real
        accounts, leaving out the budget account, offset and equity."""
        skip = {self.bkey, self.okey}
        if self.uncategorized_used:
            skip.add(path_key(UNCATEGORIZED))
        c: Counter = Counter()
        for t in transactions:
            for s in t.splits:
                k = path_key(s.account)
                if k not in skip and self.kind(s) != "equity":
                    c[(k, t.date)] += s.amount
        for e in entries:
            for ln in e.lines:
                c[(path_key(ln.account), e.date)] -= ln.amount
        return Counter({k: v for k, v in c.items() if v != ZERO})

    def entry(self, t: PlannedTransaction, splits: list[PlannedSplit],
              kind: str | None = None) -> PlannedBudgetEntry | None:
        lines = [PlannedBudgetLine(s.account, -s.amount, s.memo) for s in splits
                 if self.kind(s) == "category" and not self.is_offset(s) and s.amount != ZERO]
        if not lines:
            self.stats["empty"] += 1
            return None
        kind = kind or ("allocation" if self.is_allocation(t.payee) else "adjustment")
        return PlannedBudgetEntry(t.date, kind, _join(t.payee, t.memo), lines,
                                  list(t.source_refs))

    # -- steps --------------------------------------------------------------------

    def run(self) -> None:
        original = self.plan.transactions
        touched = [t for t in original if any(self.is_budget(s) for s in t.splits)]
        budget_only: list[PlannedTransaction] = []
        real: list[PlannedTransaction] = []
        for t in touched:
            kinds = {self.kind(s) for s in t.splits if not self.is_budget(s)}
            if "real" in kinds:
                real.append(t)
            elif "category" in kinds:
                budget_only.append(t)
            else:
                self.stats["dropped"] += 1
                self.plan.budget_review.append(
                    f"{t.date} {t.payee or ''!s}: dropped (no categories or real "
                    f"accounts; {t.source_ref})")

        replaced: dict[int, PlannedTransaction | None] = {id(t): None for t in touched}
        entries: list[PlannedBudgetEntry] = []
        merged_away: set[int] = set()
        for t in real:
            replaced[id(t)] = self.convert_real(t, budget_only, merged_away, entries)
        for t in budget_only:
            if id(t) not in merged_away:
                e = self.entry(t, t.splits)
                if e:
                    entries.append(e)

        new_txns = []
        for t in original:
            if id(t) in replaced:
                if replaced[id(t)] is not None:
                    new_txns.append(replaced[id(t)])
            else:
                new_txns.append(t)
        entries = self.combine_allocations(entries)

        before = self.totals(original, [])
        after = self.totals(new_txns, entries)
        if before != after:  # cannot happen unless the conversion logic is wrong
            diff = sorted((before - after) + (after - before))[:5]
            raise AssertionError(f"budget conversion changed totals: {diff}")

        self.plan.transactions = new_txns
        self.plan.budget_entries = entries
        self.remove_account(self.bkey, self.bpath)
        if self.okey:
            self.remove_account(self.okey, self.opath)
        for parent in self.opts.archive_parents:
            self.archive_children(parent)
        if self.opts.monthly_schedule:
            self.make_schedule()
        self.summarize(len(touched))

    def convert_real(self, t: PlannedTransaction, budget_only: list[PlannedTransaction],
                     merged_away: set[int], entries: list[PlannedBudgetEntry]
                     ) -> PlannedTransaction:
        amount = self.budget_amount(t)
        rest = [s for s in t.splits if not self.is_budget(s)]
        if amount != ZERO:
            partner = next(
                (p for p in budget_only
                 if id(p) not in merged_away and p.date == t.date
                 and self.budget_amount(p) == -amount
                 and not any(self.is_offset(s) for s in p.splits)), None)
            if partner is None:
                self.uncategorized_used = True
                self.plan.warnings.append(
                    f"{t.date} {t.payee or ''}: budget account used as a clearing account "
                    f"but no matching transaction found; {amount} posted to "
                    f"{UNCATEGORIZED} ({t.source_ref})")
                fallback = PlannedSplit(UNCATEGORIZED, amount, "uncleared")
                return PlannedTransaction(t.date, t.payee, t.check_number, t.memo,
                                          rest + [fallback], t.source_refs,
                                          t.notes + ["budget clearing amount unmatched"])
            merged_away.add(id(partner))
            self.stats["merged"] += 1
            self.plan.budget_review.append(
                f"{t.date} {partner.payee or t.payee or ''}: merged "
                f"'{t.payee or ''}' with '{partner.payee or ''}' into one real "
                f"transaction ({abs(amount)})")
            splits = rest + [s for s in partner.splits if not self.is_budget(s)]
            return PlannedTransaction(
                t.date, partner.payee or t.payee, t.check_number or partner.check_number,
                _join(t.memo, partner.memo), splits, t.source_refs + partner.source_refs,
                t.notes + partner.notes)

        # Budget account split is zero: separate the real part from budget moves.
        real_splits = [s for s in rest if self.kind(s) != "category"]
        categories = [s for s in rest if self.kind(s) == "category"]
        keep: list[PlannedSplit] = []
        kept_ids: set[int] = set()
        for r in real_splits:
            match = next((c for c in categories
                          if c.amount == -r.amount and id(c) not in kept_ids), None)
            if match is not None:
                keep.append(match)
                kept_ids.add(id(match))
        moved = [c for c in categories if id(c) not in kept_ids]
        if sum((c.amount for c in moved), ZERO) != ZERO:
            keep, moved = categories, []
            self.plan.budget_review.append(
                f"{t.date} {t.payee or ''}: kept all category lines as actual amounts "
                f"({t.source_ref})")
        self.stats["real"] += 1
        if any(c.amount != ZERO for c in moved):
            e = self.entry(t, moved, kind="adjustment")
            if e:
                entries.append(e)
                self.stats["split_off"] += 1
                self.plan.budget_review.append(
                    f"{t.date} {t.payee or ''}: real part kept; "
                    + ", ".join(f"{ln.account} {ln.amount}" for ln in e.lines)
                    + " became a budget adjustment")
        splits = real_splits + [c for c in keep if c.amount != ZERO]
        return PlannedTransaction(t.date, t.payee, t.check_number, t.memo, splits,
                                  t.source_refs, t.notes)

    def combine_allocations(self, entries: list[PlannedBudgetEntry]
                            ) -> list[PlannedBudgetEntry]:
        """One allocation entry per date, one line per category."""
        out: list[PlannedBudgetEntry] = []
        by_date: dict[date, PlannedBudgetEntry] = {}
        for e in entries:
            if e.kind != "allocation":
                out.append(e)
                continue
            first = by_date.get(e.date)
            if first is None:
                by_date[e.date] = e
                out.append(e)
                continue
            first.memo = _join(first.memo, e.memo)
            first.lines.extend(e.lines)
            first.source_refs.extend(e.source_refs)
        for e in by_date.values():
            sums: dict[str, PlannedBudgetLine] = {}
            for ln in e.lines:
                k = path_key(ln.account)
                if k in sums:
                    sums[k].amount += ln.amount
                    sums[k].memo = sums[k].memo or ln.memo
                else:
                    sums[k] = PlannedBudgetLine(ln.account, ln.amount, ln.memo)
            e.lines = [ln for ln in sums.values() if ln.amount != ZERO]
        out = [e for e in out if e.lines]
        out.sort(key=lambda e: e.date)  # stable: keeps file order within a date
        return out

    def remove_account(self, key: str, path: str) -> None:
        if any(path_key(s.account) == key for t in self.plan.transactions for s in t.splits):
            self.plan.warnings.append(f"{path!r} is still used after the budget "
                                      "conversion; kept")
            return
        del self.plan.accounts[key]

    def archive_children(self, parent_name: str) -> None:
        parent = self.plan.account(parent_name)
        if parent is None or not parent.is_category:
            raise BudgetOptionError(f"archive parent {parent_name!r} is not a category "
                                    "in the file")
        prefix = path_key(parent.path) + ":"
        moving = [a for k, a in self.plan.accounts.items() if k.startswith(prefix)]
        tops: dict[str, str] = {}  # old top path -> new top path
        mapping: dict[str, str] = {}  # path_key(old path) -> new path
        for a in sorted(moving, key=lambda a: a.path.count(":")):
            old = a.path
            rel = old[len(parent.path) + 1:]
            if ":" not in rel:
                new, n = rel, 1
                while path_key(new) in self.plan.accounts:
                    n += 1
                    new = f"{rel} (archived)" if n == 2 else f"{rel} (archived {n})"
                if new != rel:
                    self.plan.renames.append(f"category {old!r} -> {new!r} (name already "
                                             "used)")
                tops[old] = new
            else:
                top_old = parent.path + ":" + rel.split(":", 1)[0]
                new = tops[top_old] + ":" + rel.split(":", 1)[1]
            del self.plan.accounts[path_key(old)]
            mapping[path_key(old)] = new
            a.path = new
            a.archived = True
            self.plan.accounts[path_key(new)] = a
        for t in self.plan.transactions:
            for s in t.splits:
                s.account = mapping.get(path_key(s.account), s.account)
        for e in self.plan.budget_entries:
            for ln in e.lines:
                ln.account = mapping.get(path_key(ln.account), ln.account)
        self.stats["archived"] += len(moving)
        if any(path_key(s.account) == path_key(parent.path)
               for t in self.plan.transactions for s in t.splits) or any(
               path_key(ln.account) == path_key(parent.path)
               for e in self.plan.budget_entries for ln in e.lines):
            parent.archived = True
            self.plan.warnings.append(f"archive parent {parent.path!r} has its own "
                                      "amounts; kept as an archived category")
        else:
            del self.plan.accounts[path_key(parent.path)]

    def make_schedule(self) -> None:
        allocations = [e for e in self.plan.budget_entries if e.kind == "allocation"]
        if not allocations:
            self.plan.warnings.append("no budget allocations found; no schedule created")
            return
        latest = allocations[-1]
        lines = [PlannedBudgetLine(ln.account, ln.amount, ln.memo) for ln in latest.lines]
        archived = [ln.account for ln in lines if self.plan.account(ln.account).archived]
        if archived:
            self.plan.warnings.append("budget schedule leaves out archived categories: "
                                      + ", ".join(archived))
            lines = [ln for ln in lines if ln.account not in archived]
        self.plan.budget_schedule = PlannedBudgetSchedule(
            "Monthly budget", "monthly", next_month(latest.date), lines)

    def summarize(self, touched: int) -> None:
        kinds = Counter(e.kind for e in self.plan.budget_entries)
        s = self.plan.budget_summary
        s.append(f"Transactions in budget account {self.bpath!r}: {touched}")
        s.append(f"  allocation entries:          {kinds['allocation']} "
                 f"(halves of one date combined)")
        s.append(f"  adjustment entries:          {kinds['adjustment']}")
        s.append(f"  real, merged clearing pairs: {self.stats['merged']}")
        s.append(f"  real, budget split removed:  {self.stats['real']} "
                 f"({self.stats['split_off']} with budget moves split off)")
        s.append(f"  dropped:                     {self.stats['dropped']}")
        if self.stats["empty"]:
            s.append(f"  no non-zero category lines:  {self.stats['empty']} (skipped)")
        if self.stats["archived"]:
            s.append(f"Categories archived:           {self.stats['archived']}")
        sched = self.plan.budget_schedule
        if sched:
            total = sum((ln.amount for ln in sched.lines), ZERO)
            s.append(f"Budget schedule {sched.name!r}: {sched.frequency}, next due "
                     f"{sched.next_due_date}, {len(sched.lines)} lines, net {total:,.2f}")
