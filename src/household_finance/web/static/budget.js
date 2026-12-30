"use strict";

// The budget ledger: budget entries (allocations and adjustments), and above
// them the budget schedules that enter an allocation each period. It uses the
// helpers in app.js (api, save, toast, money, formatDate, ...).
//
// Amounts are shown as "how much is budgeted" (see budget.py): 410.00 of
// Groceries, 5,000.00 of Salary. Income lines are in the Income column and
// spending lines in the Spending column; a negative amount takes budget away.
//
// Each entry or schedule is one row. Its ▸ button opens it to show its lines,
// with a blank line at the end for adding another. Only one is open at a
// time: opening another closes the first. Values are typed over as
// in an account register: Enter or Tab saves, Escape puts the value back.
// The blank row at the very end enters a new entry with its first line.
// Right-clicking an entry, schedule or line offers Duplicate, Delete and the
// like. A schedule's frequency and other settings are in its Settings dialog
// (click the Repeats column).
//
// Only the primary installation changes the budget; elsewhere it is read-only.

const BPAGE = 200;

const FREQUENCY_NAMES = {
  once: "Once", daily: "Daily", weekly: "Weekly", biweekly: "Every two weeks",
  semimonthly: "Twice a month", monthly: "Monthly", quarterly: "Quarterly",
  semiannually: "Twice a year", annually: "Yearly",
};

// Where a value is saved, by the type in its cell key.
const BUDGET_URLS = {
  entry: (id) => `/api/budget/entries/${id}`,
  eline: (id) => `/api/budget/entry-lines/${id}`,
  sched: (id) => `/api/budget/schedules/${id}`,
  sline: (id) => `/api/budget/schedule-lines/${id}`,
};

const NEW_ENTRY = "newentry:new";

const bstate = {
  entries: null,          // last /api/budget/entries response
  schedules: [],          // last /api/budget/schedules response
  open: null,             // "entry:ID" or "sched:ID" whose lines are shown
  editor: null,           // the open editor: {key, input, cell, original, draft}
  drafts: new Map(),      // blank-row key -> what is typed in it
  pendingFocus: null,     // a cell key to open after the next render
  menu: null,             // the open right-click menu: {target, el}
  categoryKinds: new Map(),  // lowercase category path -> "income" or "expense"
  dialog: null,           // the schedule dialog's subject: {id} or {fromEntry}
  loaded: false,          // scrolled to the newest entries once
};

// A cell key is "type:id:field". A blank line's id names its owner
// ("entry-5"), so its keys look like "newline:entry-5:category".
function splitKey(key) {
  const [type, id, field] = key.split(":");
  return { type, id, field };
}

function isoToday() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-`
    + `${String(now.getDate()).padStart(2, "0")}`;
}

// Same day next month; the last day of a month stays the last day.
function nextMonthIso(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  const lastDay = (yy, mm) => new Date(yy, mm, 0).getDate();
  const [ny, nm] = m === 12 ? [y + 1, 1] : [y, m + 1];
  const day = d === lastDay(y, m) ? lastDay(ny, nm) : Math.min(d, lastDay(ny, nm));
  return `${ny}-${String(nm).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

function categoryKind(path) {
  return bstate.categoryKinds.get((path || "").trim().toLowerCase()) || "expense";
}

// ---- showing the budget -----------------------------------------------------

async function showBudget() {
  if (state.view === "account" && state.register && !(await closeSplit())) return;
  if (state.editor) closeEditor(false);
  closeRowMenu();
  if (state.view === "report") leaveReport();
  state.view = "budget";
  localStorage.setItem("view", "budget");
  renderAccounts();
  $("empty").hidden = true;
  $("register-view").hidden = true;
  $("budget-view").hidden = false;
  await loadBudget({ count: BPAGE, scroll: bstate.loaded ? "keep" : "bottom" });
  bstate.loaded = true;
}

function leaveBudget() {
  if (bstate.editor) commitBEditor(null, true);
  closeBudgetMenu();
  $("budget-view").hidden = true;
}

// Fetch the newest `count` entries and every schedule. scroll as in
// loadRegister: "bottom", "keep" or "earlier".
async function loadBudget({ count, scroll }) {
  const [entries, schedules] = await Promise.all([
    api(`/api/budget/entries?limit=${count}&offset=0`), api("/api/budget/schedules")]);
  if (state.view !== "budget") return;
  const box = $("budget-scroll");
  const fromBottom = box.scrollHeight - box.scrollTop;
  const top = box.scrollTop;
  bstate.entries = entries;
  bstate.schedules = schedules;
  renderBudget();
  if (scroll === "bottom") box.scrollTop = box.scrollHeight;
  else if (scroll === "earlier") box.scrollTop = box.scrollHeight - fromBottom;
  else box.scrollTop = top;
}

// Reload after a change and flash what changed (a CSS selector).
async function refreshBudget(flash, { extra = 0, scroll = "keep" } = {}) {
  const count = Math.max(BPAGE, bstate.entries.rows.length + extra);
  try {
    await loadBudget({ count, scroll });
    loadChoices();
  } catch (err) {
    toast(err.message);
    return;
  }
  const el = flash && document.querySelector(flash);
  if (el) el.classList.add("flash");
}

function renderBudget() {
  const entries = bstate.entries;
  const shown = entries.rows.length;
  $("budget-sub").textContent = shown < entries.total
    ? `Showing the latest ${shown} of ${entries.total} entries`
    : `${entries.total} entr${entries.total === 1 ? "y" : "ies"}`;
  $("budget-note").textContent = state.isPrimary ? ""
    : "The budget is changed only on the primary installation.";
  $("new-schedule-btn").hidden = !state.isPrimary;
  const remaining = entries.total - shown;
  $("budget-load-earlier").hidden = remaining <= 0;
  $("budget-load-earlier-btn").textContent =
    `Show ${Math.min(remaining, BPAGE)} earlier entries (${remaining} not shown)`;

  closeBudgetMenu();
  // Remember an editor that is open while the rows are redrawn.
  let reopen = null;
  if (bstate.editor) {
    const ed = bstate.editor;
    reopen = { key: ed.key, value: ed.input.value, start: ed.input.selectionStart,
               end: ed.input.selectionEnd };
    bstate.editor = null;
  }

  const sched = $("schedule-table");
  sched.querySelectorAll("tbody.bowner").forEach((tb) => tb.remove());
  $("schedule-empty").hidden = bstate.schedules.length > 0;
  sched.insertAdjacentHTML("beforeend", bstate.schedules.map(scheduleHtml).join(""));

  const table = $("entry-table");
  table.querySelectorAll("tbody.bowner").forEach((tb) => tb.remove());
  table.insertAdjacentHTML("beforeend", entries.rows.map(entryHtml).join("")
    + newEntryHtml());

  if (reopen) {
    const cell = findBCell(reopen.key);
    if (cell) {
      openBEditor(cell, reopen.value);
      bstate.editor.input.setSelectionRange(reopen.start, reopen.end);
    }
  } else if (bstate.pendingFocus) {
    const cell = findBCell(bstate.pendingFocus);
    bstate.pendingFocus = null;
    if (cell) {
      openBEditor(cell);
      cell.scrollIntoView({ block: "nearest" });
    }
  }
}

function findBCell(key) {
  return [...document.querySelectorAll(`#budget-view .bcell[data-key="${key}"]`)]
    .find((c) => !c.hidden) || null;
}

// ---- rows ----------------------------------------------------------------------

// One value. value is the text its editor starts with (default: the text).
function bCell(key, text, { cls = "", value, placeholder = "", title, editable = true,
                            hidden = false } = {}) {
  const canEdit = editable && state.isPrimary;
  const classes = ["cell", "bcell", canEdit ? "editable" : "locked", cls].filter(Boolean);
  return `<span class="${classes.join(" ")}" data-key="${key}"`
    + ` data-value="${escapeHtml(value ?? text)}"`
    + (placeholder ? ` data-placeholder="${escapeHtml(placeholder)}"` : "")
    + ` title="${escapeHtml(title ?? (text || placeholder))}"${hidden ? " hidden" : ""}>`
    + `${escapeHtml(text)}</span>`;
}

function amountCell(key, cents) {
  return bCell(key, money(cents), { cls: `num${cents < 0 ? " neg" : ""}` });
}

function totalHtml(cents, count) {
  return count ? moneyHtml(cents) : "";
}

function toggleHtml(owner, count) {
  const open = bstate.open === owner;
  return `<button type="button" class="btoggle" data-baction="toggle" data-owner="${owner}"`
    + ` aria-expanded="${open}" title="${open ? "Hide" : "Show"} the ${count}`
    + ` line${count === 1 ? "" : "s"}">${open ? "▾" : "▸"}</button>`;
}

// "Groceries" for one line, "35 lines" for more.
function linesSummary(lines) {
  if (lines.length === 1) return lines[0].category;
  return `${lines.length} line${lines.length === 1 ? "" : "s"}`;
}

function kindSelect(key, kind) {
  const disabled = state.isPrimary ? "" : " disabled";
  return `<select class="kind" data-key="${key}"${disabled}>`
    + ["allocation", "adjustment"].map((k) =>
      `<option value="${k}"${k === kind ? " selected" : ""}>`
      + `${k[0].toUpperCase()}${k.slice(1)}</option>`).join("")
    + "</select>";
}

// A line of an entry (type "eline") or a schedule ("sline").
function lineHtml(type, ln) {
  const key = `${type}:${ln.id}`;
  const income = ln.category_kind === "income";
  const amount = amountCell(`${key}:amount`, ln.amount);
  return `<tr class="line" data-line="${key}">`
    + "<td></td><td></td><td></td>"
    + `<td><div class="desc">`
    + bCell(`${key}:category`, ln.category, {
      cls: `cat${ln.archived ? " archived" : ""}`,
      title: ln.archived ? `${ln.category} (archived)` : ln.category })
    + bCell(`${key}:memo`, ln.memo, { cls: "memo" })
    + "</div></td>"
    + `<td class="r">${income ? amount : ""}</td>`
    + `<td class="r">${income ? "" : amount}</td><td></td></tr>`;
}

function blankLineDraft() {
  return { category: "", amount: "", memo: "" };
}

function bDraft(draftKey) {
  let d = bstate.drafts.get(draftKey);
  if (!d) {
    d = draftKey === NEW_ENTRY ? blankEntryDraft() : blankLineDraft();
    bstate.drafts.set(draftKey, d);
  }
  return d;
}

// The amount of a blank row is drawn in both columns; the category's kind
// decides which one shows.
function draftAmountCells(draftKey, d) {
  const income = categoryKind(d.category) === "income";
  const cell = (hidden) => bCell(`${draftKey}:amount`, d.amount, { cls: "num", hidden,
                                                                     title: "Amount" });
  return `<td class="r">${cell(!income)}</td><td class="r">${cell(income)}</td>`;
}

// The blank line at the end of an open entry or schedule.
function newLineHtml(owner) {
  if (!state.isPrimary) return "";
  const draftKey = `newline:${owner.replace(":", "-")}`;
  const d = bDraft(draftKey);
  return `<tr class="line draft" data-draftbox="${draftKey}">`
    + "<td></td><td></td><td></td>"
    + `<td><div class="desc">`
    + bCell(`${draftKey}:category`, d.category, { cls: "cat", placeholder: "Add a category" })
    + bCell(`${draftKey}:memo`, d.memo, { cls: "memo", placeholder: "Memo" })
    + "</div></td>"
    + draftAmountCells(draftKey, d)
    + `<td class="draft-buttons"><button type="button" data-baction="record"`
    + ` data-draft="${draftKey}" title="Add this line (Enter)">Enter</button></td></tr>`;
}

function entryHtml(e) {
  const owner = `entry:${e.id}`;
  const open = bstate.open === owner;
  const from = e.schedule ? `Entered by the schedule "${e.schedule}". ` : "";
  let html = `<tbody class="bowner${open ? " open" : ""}" data-owner="${owner}">`
    + `<tr class="head">`
    + `<td>${toggleHtml(owner, e.lines.length)}</td>`
    + `<td>${bCell(`${owner}:date`, formatDate(e.date))}</td>`
    + `<td>${kindSelect(`${owner}:kind`, e.kind)}</td>`
    + `<td><div class="desc">${bCell(`${owner}:memo`, e.memo, { cls: "cat" })}`
    + `<span class="count muted" title="${escapeHtml(from)}">${escapeHtml(linesSummary(e.lines))}`
    + "</span></div></td>"
    + `<td class="r">${totalHtml(e.income, e.lines.some((l) => l.category_kind === "income"))}</td>`
    + `<td class="r">${totalHtml(e.spending, e.lines.some((l) => l.category_kind !== "income"))}`
    + "</td><td></td></tr>";
  if (open) html += e.lines.map((ln) => lineHtml("eline", ln)).join("") + newLineHtml(owner);
  return html + "</tbody>";
}

function blankEntryDraft(date, kind) {
  return { date: date || todayText(), kind: kind || "adjustment", memo: "", category: "",
           amount: "" };
}

// The blank row at the end: a new entry and its first line.
function newEntryHtml() {
  if (!state.isPrimary) return "";
  const d = bDraft(NEW_ENTRY);
  return `<tbody class="bowner draft" data-draftbox="${NEW_ENTRY}">`
    + `<tr class="head"><td></td>`
    + `<td>${bCell(`${NEW_ENTRY}:date`, d.date, { placeholder: "Date" })}</td>`
    + `<td>${kindSelect(`${NEW_ENTRY}:kind`, d.kind)}</td>`
    + `<td><div class="desc">${bCell(`${NEW_ENTRY}:memo`, d.memo,
      { cls: "cat", placeholder: "Memo: why this entry" })}</div></td>`
    + "<td></td><td></td>"
    + `<td class="draft-buttons">`
    + `<button type="button" data-baction="record" data-draft="${NEW_ENTRY}"`
    + ` title="Record this entry (Enter)">Enter</button>`
    + `<button type="button" data-baction="clear" data-draft="${NEW_ENTRY}"`
    + ` title="Empty this row">Clear</button></td></tr>`
    + `<tr class="line"><td></td><td></td><td></td>`
    + `<td><div class="desc">${bCell(`${NEW_ENTRY}:category`, d.category,
      { cls: "cat", placeholder: "Category" })}</div></td>`
    + draftAmountCells(NEW_ENTRY, d) + "<td></td></tr></tbody>";
}

function repeatsText(s) {
  const name = FREQUENCY_NAMES[s.frequency] || s.frequency;
  return s.interval_count > 1 ? `${name}, every ${s.interval_count}` : name;
}

function scheduleTitle(s) {
  const parts = [repeatsText(s)];
  if (s.end_date) parts.push(`until ${formatDate(s.end_date)}`);
  parts.push(s.auto_enter ? "entered automatically" : "reminds instead of entering");
  if (!s.is_active) parts.push("inactive");
  if (s.memo) parts.push(`memo "${s.memo}"`);
  return parts.join(", ") + (state.isPrimary ? ". Click to change." : ".");
}

function scheduleHtml(s) {
  const owner = `sched:${s.id}`;
  const open = bstate.open === owner;
  const due = s.is_active && s.next_due_date <= isoToday();
  const repeats = repeatsText(s) + (s.auto_enter ? "" : " (remind)");
  let html = `<tbody class="bowner${open ? " open" : ""}${s.is_active ? "" : " inactive"}"`
    + ` data-owner="${owner}"><tr class="head">`
    + `<td>${toggleHtml(owner, s.lines.length)}</td>`
    + `<td>${bCell(`${owner}:next_due_date`, formatDate(s.next_due_date), {
      cls: due ? "due" : "", title: due ? "Due: its entry has not been made yet" : undefined,
    })}</td>`
    + `<td>${state.isPrimary
      ? `<button type="button" class="linkish" data-baction="settings" data-owner="${owner}"`
        + ` title="${escapeHtml(scheduleTitle(s))}">${escapeHtml(repeats)}</button>`
      : `<span class="cell locked" title="${escapeHtml(scheduleTitle(s))}">`
        + `${escapeHtml(repeats)}</span>`}</td>`
    + `<td><div class="desc">${bCell(`${owner}:name`, s.name, { cls: "cat" })}`
    + `<span class="count muted">${s.is_active ? "" : "Inactive · "}`
    + `${escapeHtml(linesSummary(s.lines))}</span></div></td>`
    + `<td class="r">${totalHtml(s.income, s.lines.some((l) => l.category_kind === "income"))}</td>`
    + `<td class="r">${totalHtml(s.spending, s.lines.some((l) => l.category_kind !== "income"))}`
    + "</td><td></td></tr>";
  if (open) html += s.lines.map((ln) => lineHtml("sline", ln)).join("") + newLineHtml(owner);
  return html + "</tbody>";
}

// ---- editing ------------------------------------------------------------------

function draftKeyOf(key) {
  const { type, id } = splitKey(key);
  return type === "newentry" || type === "newline" ? `${type}:${id}` : null;
}

function openBEditor(cell, value) {
  if (bstate.editor) {
    if (bstate.editor.draft) {
      keepDraftValue(bstate.editor);
    } else {
      closeBEditor();
    }
  }
  const key = cell.dataset.key;
  const { field } = splitKey(key);
  const draft = draftKeyOf(key);
  const original = cell.dataset.value;
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.value = value ?? original;
  if (field === "category") input.setAttribute("list", "budget-category-list");
  if (cell.dataset.placeholder) input.placeholder = cell.dataset.placeholder;
  cell.classList.add("editing");
  cell.replaceChildren(input);
  bstate.editor = { key, input, cell, original, draft };
  input.focus();
  if (value === undefined) input.select();

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      commitBEditor(null);
    } else if (e.key === "Tab") {
      e.preventDefault();
      commitBEditor(e.shiftKey ? -1 : 1);
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeBEditor();
    }
  });
  input.addEventListener("blur", () => {
    if (bstate.editor && bstate.editor.input === input) commitBEditor(null, true);
  });
}

// Put the cell back as it was.
function closeBEditor() {
  const ed = bstate.editor;
  if (!ed) return;
  bstate.editor = null;
  ed.cell.classList.remove("editing", "saving");
  ed.cell.textContent = ed.original;
}

// A blank row keeps what is typed in the page until it is recorded.
function keepDraftValue(ed) {
  bstate.editor = null;
  const { field } = splitKey(ed.key);
  bDraft(ed.draft)[field] = ed.input.value.trim();
  ed.cell.classList.remove("editing");
  redrawBDraft(ed.draft);
}

// Show a blank row's values in place (replacing the cells would lose a click).
function redrawBDraft(draftKey) {
  const box = document.querySelector(`[data-draftbox="${draftKey}"]`);
  if (!box) return;
  const d = bDraft(draftKey);
  const income = categoryKind(d.category) === "income";
  const amounts = box.querySelectorAll(`.bcell[data-key="${draftKey}:amount"]`);
  amounts.forEach((c, i) => { c.hidden = i === 0 ? !income : income; });
  for (const cell of box.querySelectorAll(".bcell")) {
    if (bstate.editor && bstate.editor.cell === cell) continue;
    const text = d[splitKey(cell.dataset.key).field];
    cell.classList.remove("editing", "saving");
    cell.textContent = text;
    cell.dataset.value = text;
    cell.title = text || cell.dataset.placeholder || "";
  }
  const kind = box.querySelector("select.kind");
  if (kind) kind.value = d.kind;
}

// The key of the next value to edit, moving forward (1) or back (-1). Within a
// blank row, past its last value is its Enter button: {button}.
function bNeighbour(key, step, draft) {
  const scope = draft ? document.querySelector(`[data-draftbox="${draft}"]`) : $("budget-view");
  const cells = [...scope.querySelectorAll(".bcell.editable")].filter((c) => !c.hidden);
  const i = cells.findIndex((c) => c.dataset.key === key);
  const next = cells[i + step];
  if (next) return next.dataset.key;
  if (draft && step > 0) return { button: scope.querySelector('button[data-baction="record"]') };
  return null;
}

async function commitBEditor(step, fromBlur = false) {
  const ed = bstate.editor;
  if (!ed) return;
  const value = ed.input.value;
  const next = step ? bNeighbour(ed.key, step, ed.draft) : null;

  if (ed.draft) {
    keepDraftValue(ed);
    if (step === null && !fromBlur) {
      if (!(await recordBDraft(ed.draft)) && !bstate.editor) {
        const cell = findBCell(ed.key);
        if (cell) openBEditor(cell);
      }
    } else if (next && next.button) {
      next.button.focus();
    } else if (next) {
      openBEditor(findBCell(next));
    }
    return;
  }

  if (value.trim() === ed.original.trim()) {
    closeBEditor();
    if (next) openBEditor(findBCell(next));
    return;
  }
  const { type, id, field } = splitKey(ed.key);
  bstate.editor = null;
  ed.cell.classList.add("saving");
  ed.input.readOnly = true;
  try {
    await save(BUDGET_URLS[type](id), { [field]: value });
  } catch (err) {
    toast(err.message);
    ed.cell.classList.remove("saving");
    if (fromBlur || bstate.editor) {
      ed.cell.classList.remove("editing");
      ed.cell.textContent = ed.original;
    } else {
      bstate.editor = ed;
      ed.input.readOnly = false;
      ed.input.focus();
      ed.input.select();
    }
    return;
  }
  bstate.pendingFocus = next;
  await refreshBudget(type === "eline" || type === "sline"
    ? `tr[data-line="${type}:${id}"]` : `tbody[data-owner="${type}:${id}"]`);
}

function bDraftTouched(draftKey) {
  const d = bDraft(draftKey);
  return ["memo", "category", "amount"].some((f) => d[f].trim() !== "");
}

// Send a blank row to the server. A new entry opens, ready for its next line;
// a new line leaves the blank line ready for another.
async function recordBDraft(draftKey) {
  if (!bDraftTouched(draftKey)) return true;
  const d = bDraft(draftKey);
  const { type, id } = splitKey(draftKey);
  let path;
  let body;
  if (type === "newentry") {
    path = "/api/budget/entries";
    body = { date: d.date, kind: d.kind, memo: d.memo, category: d.category, amount: d.amount };
  } else {
    const [ownerType, ownerId] = id.split("-");
    path = `/api/budget/${ownerType === "entry" ? "entries" : "schedules"}/${ownerId}/lines`;
    body = { category: d.category, amount: d.amount, memo: d.memo };
  }
  let result;
  try {
    result = await save(path, body, "POST");
  } catch (err) {
    toast(err.message);
    return false;
  }
  if (type === "newentry") {
    bstate.drafts.set(draftKey, blankEntryDraft(d.date, d.kind));
    if (await closeOwner()) bstate.open = `entry:${result.id}`;
    bstate.pendingFocus = `newline:entry-${result.id}:category`;
    await refreshBudget(`tbody[data-owner="entry:${result.id}"]`, { extra: 1, scroll: "bottom" });
  } else {
    bstate.drafts.set(draftKey, blankLineDraft());
    bstate.pendingFocus = `${draftKey}:category`;
    const lineType = id.startsWith("entry") ? "eline" : "sline";
    await refreshBudget(`tr[data-line="${lineType}:${result.id}"]`);
  }
  return true;
}

async function changeKind(select) {
  const key = select.dataset.key;
  const draft = draftKeyOf(key);
  if (draft) {
    bDraft(draft).kind = select.value;
    return;
  }
  const { id } = splitKey(key);
  try {
    await save(BUDGET_URLS.entry(id), { kind: select.value });
  } catch (err) {
    toast(err.message);
  }
  await refreshBudget(`tbody[data-owner="entry:${id}"]`);
}

// ---- finding what a row is ----------------------------------------------------

function findOwner(owner) {
  const { type, id } = splitKey(owner);
  const list = type === "entry" ? bstate.entries.rows : bstate.schedules;
  return list.find((x) => x.id === Number(id)) || null;
}

function findLine(lineKey) {
  const { type, id } = splitKey(lineKey);
  const owners = type === "eline" ? bstate.entries.rows : bstate.schedules;
  for (const o of owners) {
    const ln = o.lines.find((l) => l.id === Number(id));
    if (ln) return { owner: o, line: ln };
  }
  return null;
}

// ---- right-click menu ---------------------------------------------------------

function budgetMenuItems(target) {
  if (target.line) {
    const found = findLine(target.line);
    if (!found) return [];
    const only = target.line.startsWith("eline") && found.owner.lines.length === 1;
    return [{ action: "delete-line", label: "Delete line",
              disabled: only ? "This is the entry's only line; delete the entry instead." : null }];
  }
  if (target.owner.startsWith("entry")) {
    return [
      { action: "duplicate", label: "Duplicate" },
      { action: "schedule-from", label: "New schedule from this entry…" },
      { separator: true },
      { action: "delete-entry", label: "Delete entry" },
    ];
  }
  return [
    { action: "settings", label: "Settings…" },
    { separator: true },
    { action: "delete-schedule", label: "Delete schedule" },
  ];
}

function openBudgetMenu(target, el, x, y) {
  closeBudgetMenu();
  const items = budgetMenuItems(target);
  if (!items.length) return;
  const menu = $("budget-menu");
  menu.innerHTML = items.map((item) => item.separator ? "<hr>"
    : `<button type="button" role="menuitem" data-action="${item.action}"`
      + (item.disabled ? ` disabled title="${escapeHtml(item.disabled)}"` : "")
      + `>${escapeHtml(item.label)}</button>`).join("");
  el.classList.add("menu-open");
  bstate.menu = { target, el };
  menu.style.left = "0px";
  menu.style.top = "0px";
  menu.hidden = false;
  const { width, height } = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(0, Math.min(x, window.innerWidth - width - 4))}px`;
  menu.style.top = `${Math.max(0, y + height > window.innerHeight ? y - height : y)}px`;
  const first = menu.querySelector("button:not(:disabled)");
  (first || menu).focus();
}

function closeBudgetMenu() {
  if (!bstate.menu) return;
  bstate.menu.el.classList.remove("menu-open");
  bstate.menu = null;
  $("budget-menu").hidden = true;
}

function runBudgetMenu(action) {
  const { target } = bstate.menu;
  closeBudgetMenu();
  if (action === "delete-line") deleteBudgetLine(target.line);
  else if (action === "duplicate") duplicateEntry(target.owner);
  else if (action === "schedule-from") openScheduleDialog({ fromEntry: findOwner(target.owner) });
  else if (action === "delete-entry") deleteEntry(target.owner);
  else if (action === "settings") openScheduleDialog({ schedule: findOwner(target.owner) });
  else if (action === "delete-schedule") deleteSchedule(target.owner);
}

function budgetMenuKey(e) {
  const items = [...$("budget-menu").querySelectorAll("button:not(:disabled)")];
  if (e.key === "Escape" || e.key === "Tab") {
    e.preventDefault();
    closeBudgetMenu();
  } else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && items.length) {
    e.preventDefault();
    const at = items.indexOf(document.activeElement);
    const step = e.key === "ArrowDown" ? 1 : -1;
    items[(at + step + items.length) % items.length].focus();
  }
}

// ---- actions ------------------------------------------------------------------

function describeEntry(e) {
  const totals = [];
  if (e.lines.some((l) => l.category_kind === "income")) totals.push(`income ${money(e.income)}`);
  if (e.lines.some((l) => l.category_kind !== "income")) {
    totals.push(`spending ${money(e.spending)}`);
  }
  return `${formatDate(e.date)}   ${e.kind}   ${e.memo || "(no memo)"}\n`
    + `${linesSummary(e.lines)}: ${totals.join(", ")}`;
}

async function deleteEntry(owner) {
  const e = findOwner(owner);
  if (!e || !window.confirm(`Delete this budget entry and all its lines?\n\n${describeEntry(e)}`)) {
    return;
  }
  if (bstate.editor) closeBEditor();
  try {
    await save(BUDGET_URLS.entry(e.id), undefined, "DELETE");
  } catch (err) {
    toast(err.message);
    return;
  }
  if (bstate.open === owner) bstate.open = null;
  bstate.drafts.delete(`newline:${owner.replace(":", "-")}`);
  await refreshBudget(null, { extra: -1 });
}

async function duplicateEntry(owner) {
  const e = findOwner(owner);
  if (!e) return;
  let result;
  try {
    result = await save(`${BUDGET_URLS.entry(e.id)}/duplicate`, {}, "POST");
  } catch (err) {
    toast(err.message);
    return;
  }
  if (await closeOwner()) bstate.open = `entry:${result.id}`;
  await refreshBudget(`tbody[data-owner="entry:${result.id}"]`, { extra: 1 });
  toast("Copied, with the same date. Change its date and amounts as needed.", "info");
}

async function deleteBudgetLine(lineKey) {
  const found = findLine(lineKey);
  if (!found) return;
  const { line } = found;
  if (!window.confirm(`Delete the ${line.category} line (${money(line.amount)})?`)) return;
  if (bstate.editor) closeBEditor();
  const { type, id } = splitKey(lineKey);
  try {
    await save(BUDGET_URLS[type](id), undefined, "DELETE");
  } catch (err) {
    toast(err.message);
    return;
  }
  await refreshBudget(null);
}

async function deleteSchedule(owner) {
  const s = findOwner(owner);
  if (!s || !window.confirm(`Delete the schedule "${s.name}" and its ${s.lines.length} lines?`
      + "\n\nEntries it has already made stay in the budget ledger.")) {
    return;
  }
  if (bstate.editor) closeBEditor();
  try {
    await save(BUDGET_URLS.sched(s.id), undefined, "DELETE");
  } catch (err) {
    toast(err.message);
    return;
  }
  if (bstate.open === owner) bstate.open = null;
  bstate.drafts.delete(`newline:${owner.replace(":", "-")}`);
  await refreshBudget(null);
}

// Close the open entry or schedule: save what is being typed, and ask about
// its blank line if something was typed there but not added. False means
// stay open.
async function closeOwner() {
  const owner = bstate.open;
  if (!owner) return true;
  if (bstate.editor) await commitBEditor(null, true);
  const draftKey = `newline:${owner.replace(":", "-")}`;
  if (bstate.drafts.has(draftKey) && bDraftTouched(draftKey)) {
    if (window.confirm("A new budget line has not been added.\n\n"
        + "OK adds it. Cancel throws it away.")) {
      bstate.pendingFocus = null;
      if (!(await recordBDraft(draftKey))) return false;
      bstate.pendingFocus = null;
    }
  }
  bstate.drafts.delete(draftKey);
  bstate.open = null;
  return true;
}

async function toggleOwner(owner) {
  const opening = bstate.open !== owner;
  if (!(await closeOwner())) return;
  if (opening) bstate.open = owner;
  renderBudget();
  const head = document.querySelector(`tbody[data-owner="${owner}"] button.btoggle`);
  if (head) head.focus();
}

// ---- schedule settings dialog -------------------------------------------------

// subject: {schedule} to change one, {fromEntry} to make one from an entry,
// or {} for a new, empty one.
function openScheduleDialog(subject) {
  const s = subject.schedule;
  const e = subject.fromEntry;
  bstate.dialog = subject;
  $("schedule-title").textContent = s ? "Schedule settings" : "New budget schedule";
  $("schedule-from").hidden = !e;
  if (e) {
    $("schedule-from").textContent = `Its lines are copied from the ${e.kind} of `
      + `${formatDate(e.date)} (${linesSummary(e.lines)}). Archived categories are left out.`;
  }
  const lastAllocation = [...bstate.entries.rows].reverse().find((r) => r.kind === "allocation");
  const nextDue = s ? s.next_due_date
    : nextMonthIso((e || lastAllocation || { date: isoToday() }).date);
  // An allocation's memo is usually a Quicken leftover ("Monthly Budget
  // Distribution 1; ..."); an adjustment's memo says what it is for.
  $("sched-name").value = s ? s.name
    : (e && e.kind === "adjustment" && e.memo) || "Monthly budget";
  $("sched-memo").value = s ? s.memo : "";
  $("sched-frequency").value = s ? s.frequency : "monthly";
  $("sched-interval").value = s ? s.interval_count : 1;
  $("sched-next").value = formatDate(nextDue);
  $("sched-end").value = s && s.end_date ? formatDate(s.end_date) : "";
  $("sched-auto").checked = s ? s.auto_enter : true;
  $("sched-active").checked = s ? s.is_active : true;
  $("sched-error").hidden = true;
  $("schedule-dialog").showModal();
  $("sched-name").focus();
}

async function saveScheduleDialog(event) {
  event.preventDefault();
  const subject = bstate.dialog;
  const body = {
    name: $("sched-name").value, memo: $("sched-memo").value,
    frequency: $("sched-frequency").value,
    interval_count: Number($("sched-interval").value) || 1,
    next_due_date: $("sched-next").value, end_date: $("sched-end").value,
    auto_enter: $("sched-auto").checked, is_active: $("sched-active").checked,
  };
  let result;
  try {
    if (subject.schedule) {
      await save(BUDGET_URLS.sched(subject.schedule.id), body);
    } else {
      if (subject.fromEntry) body.from_entry_id = subject.fromEntry.id;
      result = await save("/api/budget/schedules", body, "POST");
    }
  } catch (err) {
    $("sched-error").textContent = err.message;
    $("sched-error").hidden = false;
    return;
  }
  $("schedule-dialog").close();
  const id = subject.schedule ? subject.schedule.id : result.id;
  if (!subject.schedule && await closeOwner()) bstate.open = `sched:${id}`;
  await refreshBudget(`tbody[data-owner="sched:${id}"]`);
  if (result && result.skipped.length) {
    toast(`Left out archived categories: ${result.skipped.join(", ")}`, "info");
  }
}

// ---- before closing -----------------------------------------------------------

// Save what is being typed and ask about blank rows not recorded. False means
// stay open.
async function budgetBeforeClose() {
  if (bstate.editor) await commitBEditor(null, true);
  for (const draftKey of bstate.drafts.keys()) {
    if (!bDraftTouched(draftKey)) continue;
    const what = draftKey === NEW_ENTRY ? "A new budget entry" : "A new budget line";
    if (!window.confirm(`${what} has not been recorded.\n\n`
        + "OK records it. Cancel throws it away.")) continue;
    if (state.view !== "budget") await showBudget();
    if (!(await recordBDraft(draftKey))) return false;
  }
  return true;
}

// ---- events -------------------------------------------------------------------

function wireBudgetEvents() {
  const view = $("budget-view");

  // Keep the editor open while a blank row's button is pressed, so its value
  // is not lost to the blur the click would cause.
  view.addEventListener("mousedown", (e) => {
    if (e.target.closest(".draft-buttons button")) e.preventDefault();
  });

  view.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-baction]");
    if (btn) {
      const action = btn.dataset.baction;
      if (action === "toggle") toggleOwner(btn.dataset.owner);
      else if (action === "settings") {
        openScheduleDialog({ schedule: findOwner(btn.dataset.owner) });
      } else if (action === "clear") {
        if (bstate.editor && bstate.editor.draft === btn.dataset.draft) closeBEditor();
        bstate.drafts.set(btn.dataset.draft, blankEntryDraft());
        redrawBDraft(btn.dataset.draft);
      } else if (action === "record") {
        if (bstate.editor && bstate.editor.draft === btn.dataset.draft) commitBEditor(null);
        else recordBDraft(btn.dataset.draft);
      }
      return;
    }
    const cell = e.target.closest(".bcell.editable");
    if (cell && !cell.classList.contains("editing")) openBEditor(cell);
  });

  view.addEventListener("change", (e) => {
    if (e.target.matches("select.kind")) changeKind(e.target);
  });

  view.addEventListener("contextmenu", (e) => {
    if (e.shiftKey || e.target.closest("input") || !state.isPrimary) return;
    const line = e.target.closest("tr.line[data-line]");
    const tbody = e.target.closest("tbody[data-owner]");
    if (line) {
      e.preventDefault();
      openBudgetMenu({ line: line.dataset.line }, line, e.clientX, e.clientY);
    } else if (tbody && e.target.closest("tr.head")) {
      e.preventDefault();
      openBudgetMenu({ owner: tbody.dataset.owner }, tbody, e.clientX, e.clientY);
    }
  });

  const menu = $("budget-menu");
  menu.addEventListener("click", (e) => {
    const item = e.target.closest("button[data-action]");
    if (item && !item.disabled) runBudgetMenu(item.dataset.action);
  });
  menu.addEventListener("keydown", budgetMenuKey);
  menu.addEventListener("contextmenu", (e) => e.preventDefault());
  document.addEventListener("mousedown", (e) => {
    if (bstate.menu && !menu.contains(e.target)) closeBudgetMenu();
  }, true);
  $("budget-scroll").addEventListener("scroll", closeBudgetMenu);
  window.addEventListener("resize", closeBudgetMenu);
  window.addEventListener("blur", closeBudgetMenu);

  $("budget-load-earlier-btn").addEventListener("click", () => {
    const count = bstate.entries.rows.length + BPAGE;
    loadBudget({ count, scroll: "earlier" }).catch((err) => toast(err.message));
  });
  $("new-schedule-btn").addEventListener("click", () => openScheduleDialog({}));
  $("schedule-form").addEventListener("submit", saveScheduleDialog);
  $("sched-cancel").addEventListener("click", () => $("schedule-dialog").close());
}
