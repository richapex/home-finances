"use strict";

// Account list on the left, the chosen account's register on the right.
// Every value in a register row can be clicked and typed over; Enter or Tab
// saves it, Escape puts it back. The Clr column is typed over too (C, R, or
// nothing), and clicking it toggles cleared.
//
// A blank row at the end of the register enters a new transaction. Its values
// are kept in the page as they are typed. Enter, or the row's Enter button
// (Tab past the memo goes to it), records the transaction, and the row starts
// over.
//
// Right-clicking a transaction opens the page's own menu for that row
// (Delete, Duplicate, Move to another account). Shift+right-click, or
// right-clicking inside a value being typed, still gives the browser's menu.
//
// A transaction's split lines open inline under its row (splits.js). The
// Budget ledger at the end of the sidebar is in budget.js, and the Budget
// vs. actual and Budget status reports below it are in report.js and
// status.js.

const PAGE = 500;

// Sidebar groups, in order. Within a group, accounts are listed by the order
// of their subtype here, then in the server's order (sort_order, then name).
const GROUPS = [
  { title: "Assets",
    subtypes: ["cash", "checking", "savings", "investment", "property", "retirement",
               "other_asset"] },
  { title: "Credit",
    subtypes: ["credit_card", "line_of_credit", "loan", "mortgage", "other_liability"] },
];

const SUBTYPE_NAMES = {
  checking: "Checking", savings: "Savings", cash: "Cash", credit_card: "Credit card",
  line_of_credit: "Line of credit", investment: "Investment", retirement: "Retirement",
  property: "Property", other_asset: "Other asset", loan: "Loan", mortgage: "Mortgage",
  other_liability: "Other liability",
};

// The text values of a row.
const FIELDS = ["date", "check_number", "payee", "payment", "deposit", "category", "memo"];

// Tab order of the values in a row, as they appear on screen.
const TAB_ORDER = ["date", "check_number", "payee", "payment", "cleared", "deposit",
                   "category", "memo"];

// What the Clr column shows for each cleared status.
const CLR_MARKS = { uncleared: "", cleared: "c", reconciled: "R" };

// The cleared status for what was typed in the Clr column; null if not one.
function parseClrMark(text) {
  const t = text.trim().toLowerCase();
  if (t === "") return "uncleared";
  if (t === "c" || t === "*" || t === "x") return "cleared";
  if (t === "r") return "reconciled";
  return null;
}

// data-id of the blank row at the end of the register.
const NEW = "new";

const state = {
  view: "account",     // "account" (a register), "budget" (budget.js), "report" (report.js)
                       // or "status" (status.js)
  accounts: [],
  accountId: null,
  register: null,      // last /register response
  editor: null,        // the open editor: {id, field, input, cell, original}
  pendingFocus: null,  // {id, field} to open after the next render
  showArchived: localStorage.getItem("showArchived") === "1",
  saves: new Set(),    // changes sent to the server and not yet answered
  drafts: new Map(),   // account id -> what is typed in its blank row
  isPrimary: false,    // only the primary installation sets or undoes R
  menu: null,          // the open row menu: {id, tbody, line}
  splitOpen: null,     // the transaction (id, or NEW) whose split lines are open
};

const $ = (id) => document.getElementById(id);

// ---- helpers ------------------------------------------------------------------

// Send a change, remembering it until the server answers, so Close can wait.
function save(path, body, method = "PATCH") {
  const options = { method };
  if (body !== undefined) options.body = JSON.stringify(body);
  const request = api(path, options);
  state.saves.add(request);
  const forget = () => state.saves.delete(request);
  request.then(forget, forget);
  return request;
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!resp.ok) {
    let message = `${resp.status} ${resp.statusText}`;
    try {
      const body = await resp.json();
      if (typeof body.detail === "string") message = body.detail;
    } catch { /* not JSON */ }
    throw new Error(message);
  }
  return resp.json();
}

const moneyFormat = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: 2,
});

function money(cents) {
  return moneyFormat.format(cents / 100);
}

function moneyHtml(cents) {
  return `<span class="num${cents < 0 ? " neg" : ""}">${money(cents)}</span>`;
}

function escapeHtml(text) {
  return String(text)
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function formatDate(iso) {
  const [y, m, d] = iso.split("-");
  return `${m}/${d}/${y}`;
}

function todayText() {
  const now = new Date();
  return `${String(now.getMonth() + 1).padStart(2, "0")}/`
    + `${String(now.getDate()).padStart(2, "0")}/${now.getFullYear()}`;
}

// Liability balances are stored negative (credits); show what is owed as positive.
function shownBalance(kind, cents) {
  return kind === "liability" ? -cents : cents;
}

// A message at the top of the page: an error, or kind "info" for news.
let toastTimer = null;
function toast(message, kind = "error") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 6000);
}

// ---- sidebar ------------------------------------------------------------------

async function loadAccounts() {
  state.accounts = await api("/api/accounts");
  renderAccounts();
}

function renderAccounts() {
  const visible = state.accounts.filter(
    (a) => state.showArchived || !a.is_archived || a.id === state.accountId);
  let html = "";
  for (const group of GROUPS) {
    const members = visible
      .filter((a) => group.subtypes.includes(a.subtype))
      .sort((a, b) => group.subtypes.indexOf(a.subtype) - group.subtypes.indexOf(b.subtype));
    if (!members.length) continue;
    const total = members.reduce((sum, a) => sum + shownBalance(a.kind, a.balance), 0);
    html += `<div class="group"><div class="group-head"><span>${group.title}</span>`
      + `${moneyHtml(total)}</div>`;
    for (const a of members) {
      const classes = ["account"];
      if (a.id === state.accountId && state.view === "account") classes.push("selected");
      if (a.is_archived) classes.push("archived");
      html += `<button type="button" class="${classes.join(" ")}" data-id="${a.id}"`
        + ` title="${escapeHtml(a.path)}${a.is_archived ? " (archived)" : ""}">`
        + `<span class="name">${escapeHtml(a.path)}</span>`
        + `${moneyHtml(shownBalance(a.kind, a.balance))}</button>`;
    }
    html += "</div>";
  }
  html += `<div class="group"><div class="group-head"><span>Budget</span></div>`
    + `<button type="button" class="account${state.view === "budget" ? " selected" : ""}"`
    + ` data-view="budget"><span class="name">Budget ledger</span></button></div>`
    + `<div class="group"><div class="group-head"><span>Reports</span></div>`
    + `<button type="button" class="account${state.view === "report" ? " selected" : ""}"`
    + ` data-view="report"><span class="name">Budget vs. actual</span></button>`
    + `<button type="button" class="account${state.view === "status" ? " selected" : ""}"`
    + ` data-view="status"><span class="name">Budget status</span></button></div>`;
  $("account-list").innerHTML = html;
  const net = state.accounts.reduce((sum, a) => sum + a.balance, 0);
  $("networth").innerHTML = moneyHtml(net);
}

// Put away the budget or report on screen, unless it is the one to show next.
function leaveView(next) {
  if (state.view === next) return;
  if (state.view === "budget") leaveBudget();
  else if (state.view === "report") leaveReport();
  else if (state.view === "status") leaveStatus();
}

// ---- register -----------------------------------------------------------------

async function selectAccount(id) {
  if (state.view === "account" && state.register && !(await closeSplit())) return;
  if (state.editor) closeEditor(false);
  leaveView("account");
  state.view = "account";
  localStorage.setItem("view", "account");
  state.accountId = id;
  state.register = null;
  state.pendingFocus = null;
  localStorage.setItem("accountId", String(id));
  renderAccounts();
  await loadRegister({ count: PAGE, scroll: "bottom" });
}

// Fetch the newest `count` transactions. scroll: "bottom" (newest), "keep"
// (same place), or "earlier" (just loaded older rows above the visible ones).
async function loadRegister({ count, scroll }) {
  const id = state.accountId;
  const data = await api(`/api/accounts/${id}/register?limit=${count}&offset=0`);
  if (id !== state.accountId) return; // another account was chosen meanwhile
  const box = $("register-scroll");
  const fromBottom = box.scrollHeight - box.scrollTop;
  const top = box.scrollTop;
  state.register = data;
  renderRegister();
  if (scroll === "bottom") box.scrollTop = box.scrollHeight;
  else if (scroll === "earlier") box.scrollTop = box.scrollHeight - fromBottom;
  else box.scrollTop = top;
}

function renderRegister() {
  const reg = state.register;
  const acct = reg.account;
  const liability = acct.kind === "liability";
  $("empty").hidden = true;
  $("budget-view").hidden = true;
  $("register-view").hidden = false;
  $("account-name").textContent = acct.path;
  const shown = reg.rows.length;
  $("account-sub").textContent = `${SUBTYPE_NAMES[acct.subtype] || acct.subtype}`
    + `${acct.is_archived ? " (archived)" : ""} · `
    + (shown < reg.total ? `showing the latest ${shown} of ${reg.total} transactions`
      : `${reg.total} transaction${reg.total === 1 ? "" : "s"}`);
  $("col-out").textContent = liability ? "Charge" : "Payment";
  $("col-in").textContent = liability ? "Payment" : "Deposit";

  const summary = state.accounts.find((a) => a.id === acct.id);
  if (summary) {
    $("ending-balance").innerHTML = moneyHtml(shownBalance(acct.kind, summary.balance));
    $("cleared-balance").innerHTML = moneyHtml(shownBalance(acct.kind, summary.cleared_balance));
  }

  const remaining = reg.total - shown;
  $("load-earlier").hidden = remaining <= 0;
  $("load-earlier-btn").textContent =
    `Show ${Math.min(remaining, PAGE)} earlier transactions (${remaining} not shown)`;

  closeRowMenu();  // its row is about to be replaced

  // Remember an editor that is open while the rows are redrawn.
  const reopenSplit = saveSplitEditorForRender();
  if (state.splitOpen !== null && state.splitOpen !== NEW
      && !reg.rows.some((r) => r.id === state.splitOpen)) {
    state.splitOpen = null;  // deleted, or moved to another account
  }
  let reopen = null;
  if (state.editor) {
    const ed = state.editor;
    reopen = { id: ed.id, field: ed.field, value: ed.input.value,
               start: ed.input.selectionStart, end: ed.input.selectionEnd };
    state.editor = null;
  }

  const table = document.querySelector("table.register");
  table.querySelectorAll("tbody.txn").forEach((tb) => tb.remove());
  // Archived accounts take no new transactions, so they have no blank row.
  $("register-empty").hidden = reg.rows.length > 0 || !acct.is_archived;
  table.insertAdjacentHTML("beforeend", reg.rows.map((r) => rowHtml(r, acct.kind)).join("")
    + (acct.is_archived ? "" : draftHtml()));

  if (reopen) {
    const cell = findCell(reopen.id, reopen.field);
    if (cell) {
      openEditor(cell, reopen.value);
      state.editor.input.setSelectionRange(reopen.start, reopen.end);
    }
  } else if (state.pendingFocus) {
    const { id, field } = state.pendingFocus;
    state.pendingFocus = null;
    const cell = findCell(id, field);
    if (cell) openEditor(cell);
  }
  if (!state.editor) restoreSplitEditorAfterRender(reopenSplit);
}

function rowById(id) {
  if (id === NEW) return { draft: currentDraft() };
  // Null while another account's register is loading: its rows are still on
  // screen, but are no longer this register's.
  if (!state.register) return null;
  return state.register.rows.find((r) => r.id === id);
}

function rowId(tbody) {
  return tbody.dataset.id === NEW ? NEW : Number(tbody.dataset.id);
}

// ---- the blank row ------------------------------------------------------------

function blankDraft(date) {
  return { date: date || todayText(), check_number: "", payee: "", payment: "",
           deposit: "", category: "", memo: "", cleared: "uncleared", splits: [] };
}

// What is typed in this account's blank row; kept when another account is chosen.
function currentDraft() {
  let draft = state.drafts.get(state.accountId);
  if (!draft) {
    draft = blankDraft();
    state.drafts.set(state.accountId, draft);
  }
  return draft;
}

// Has anything been typed besides the date?
function draftTouched(draft) {
  return FIELDS.some((f) => f !== "date" && draft[f].trim() !== "")
    || draft.cleared !== "uncleared" || draft.splits.length > 0;
}

function draftHtml() {
  const draft = currentDraft();
  const row = { draft };
  const cell = (field, extra = "") => {
    const text = fieldText(row, field);
    const reason = lockReason(row, field);
    return `<span class="cell ${reason ? "locked" : "editable"} ${extra}" data-field="${field}"`
      + ` data-placeholder="${PLACEHOLDERS[field]}"`
      + ` title="${escapeHtml(reason || text || PLACEHOLDERS[field])}">${escapeHtml(text)}</span>`;
  };
  return `<tbody class="txn draft" data-id="${NEW}">`
    + `<tr class="l1">`
    + `<td>${cell("date")}</td>`
    + `<td>${cell("check_number")}</td>`
    + `<td>${cell("payee")}</td>`
    + `<td class="r">${cell("payment", "num")}</td>`
    + `<td class="c">${clearedHtml({ cleared: draft.cleared })}</td>`
    + `<td class="r">${cell("deposit", "num")}</td>`
    + `<td class="r draft-buttons">`
    + `<button type="button" data-action="record" title="Record this transaction (Enter)">`
    + `Enter</button>`
    + `<button type="button" data-action="clear" title="Empty this row">Clear</button></td>`
    + `</tr><tr class="l2">`
    + `<td>${splitToggleHtml(NEW, row)}</td><td></td>`
    + `<td>${cell("category", draft.splits.length ? "split" : "")}</td>`
    + `<td colspan="4">${cell("memo")}</td>`
    + `</tr>${state.splitOpen === NEW ? draftSplitLinesHtml(draft) : ""}</tbody>`;
}

const PLACEHOLDERS = {
  date: "Date", check_number: "Num", payee: "Payee", payment: "", deposit: "",
  category: "Category", memo: "Memo",
};

// Keep a typed value in the blank row. A payment empties the deposit and the
// other way round, since a transaction has only one amount.
function setDraftValue(field, value) {
  const draft = currentDraft();
  if (field === "cleared") {
    const status = parseClrMark(value);
    if (status === null) toast("Clr takes C, R, or nothing.");
    else if (status === "reconciled" && !state.isPrimary) {
      toast("Only the primary installation can mark a transaction reconciled.");
    } else draft.cleared = status;
    return;
  }
  draft[field] = value.trim();
  if (field === "payment" && draft.payment) draft.deposit = "";
  if (field === "deposit" && draft.deposit) draft.payment = "";
}

// Show the draft's values. The cells are updated in place, not replaced: this
// runs on blur, and replacing the cell being clicked would lose the click.
function redrawDraft() {
  const tbody = document.querySelector(`tbody.txn[data-id="${NEW}"]`);
  if (!tbody) return;
  const draft = currentDraft();
  for (const cell of tbody.querySelectorAll(".cell[data-field]")) {
    if (state.editor && state.editor.cell === cell) continue;
    if (cell.dataset.field === "cleared") {
      const fresh = document.createElement("template");
      fresh.innerHTML = clearedHtml({ cleared: draft.cleared });
      const model = fresh.content.firstChild;
      cell.className = model.className;
      cell.title = model.title;
      cell.textContent = model.textContent;
      continue;
    }
    const field = cell.dataset.field;
    const text = fieldText({ draft }, field);
    const reason = lockReason({ draft }, field);
    cell.classList.remove("editing", "saving");
    cell.classList.toggle("locked", !!reason);
    cell.classList.toggle("editable", !reason);
    if (field === "category") cell.classList.toggle("split", draft.splits.length > 0);
    cell.textContent = text;
    cell.title = reason || text || PLACEHOLDERS[field];
  }
}

// Send the blank row to the server. On success the row starts over, keeping
// the date (as Quicken does), and the date is ready to type over.
async function recordDraft() {
  const accountId = state.accountId;
  const draft = currentDraft();
  if (!draftTouched(draft)) return true;
  // Lines with nothing typed in them are left out.
  const body = { ...draft, splits: draft.splits.filter(splitLineTouched) };
  let result;
  try {
    result = await save(`/api/accounts/${accountId}/transactions`, body, "POST");
  } catch (err) {
    toast(err.message);
    return false;
  }
  state.drafts.set(accountId, blankDraft(draft.date));
  if (state.splitOpen === NEW) state.splitOpen = null;
  if (accountId !== state.accountId) return true;
  state.pendingFocus = { id: NEW, field: "date" };
  await refreshAfterChange(result.id, { extra: 1, scroll: "bottom" });
  return true;
}

function clearDraft() {
  if (state.editor && state.editor.id === NEW) closeEditor();
  if (sstate.editor && sstate.editor.key.startsWith("dsplit")) closeSplitEditor();
  state.drafts.set(state.accountId, blankDraft());
  if (state.splitOpen === NEW) state.splitOpen = null;
  renderRegister();
}

function findCell(id, field) {
  return document.querySelector(`tbody.txn[data-id="${id}"] .cell[data-field="${field}"]`);
}

// A locked row is reconciled here, or (a transfer) in the other account.
function reconciledWhere(row) {
  return row.cleared === "reconciled" ? "Reconciled" : "Reconciled in the other account";
}

// Why a value cannot be typed over, or null if it can.
function lockReason(row, field) {
  if (row.draft) {
    return row.draft.splits.length && ["category", "payment", "deposit"].includes(field)
      ? "Split: change its lines below the row." : null;
  }
  switch (field) {
    case "cleared":
      return row.cleared === "reconciled" && !state.isPrimary
        ? "Reconciled: only the primary installation can change this." : null;
    case "date":
      return row.locked ? `${reconciledWhere(row)}: the date cannot be changed.` : null;
    case "category":
    case "payment":
    case "deposit":
      if (row.locked) {
        return `${reconciledWhere(row)}: the amount and category cannot be changed.`;
      }
      if (!row.simple) return "Split transaction: click Split to change its lines.";
      return null;
    default:
      return null;
  }
}

// The text a value shows, and the text its editor starts with.
function fieldText(row, field) {
  if (field === "cleared") return CLR_MARKS[(row.draft || row).cleared];
  if (row.draft) {
    if (row.draft.splits.length && field === "category") return "--Split--";
    if (row.draft.splits.length && (field === "payment" || field === "deposit")) {
      return effectText(draftSplitTotal(row.draft))[field];
    }
    return row.draft[field] ?? "";
  }
  switch (field) {
    case "date": return formatDate(row.date);
    case "payment": return row.amount < 0 ? money(-row.amount) : "";
    case "deposit": return row.amount > 0 ? money(row.amount) : "";
    default: return row[field] ?? "";
  }
}

function cellHtml(row, field, extraClass = "") {
  const reason = lockReason(row, field);
  const text = fieldText(row, field);
  let title = reason || text;
  if (field === "category" && !row.simple && row.splits.length) {
    title = row.splits.map((s) => `${s.category}  ${money(s.amount)}`
      + (s.memo ? `  (${s.memo})` : "")).join("\n");
  }
  const classes = ["cell", reason ? "locked" : "editable", extraClass].filter(Boolean);
  return `<span class="${classes.join(" ")}" data-field="${field}"`
    + ` title="${escapeHtml(title)}">${escapeHtml(text)}</span>`;
}

function clearedHtml(row) {
  const title = { uncleared: "Not cleared. Click, or type C, to mark cleared.",
                  cleared: "Cleared. Click, or delete the c, to mark not cleared.",
                  reconciled: state.isPrimary
                    ? "Reconciled. Type C, or delete the R, to change it."
                    : "Reconciled" }[row.cleared];
  return `<span class="cell clr ${row.cleared}" data-clr="1" data-field="cleared"`
    + ` title="${title}">${CLR_MARKS[row.cleared]}</span>`;
}

function rowHtml(row, kind) {
  const category = cellHtml(row, "category", row.simple ? "" : "split");
  return `<tbody class="txn" data-id="${row.id}">`
    + `<tr class="l1">`
    + `<td>${cellHtml(row, "date")}</td>`
    + `<td>${cellHtml(row, "check_number")}</td>`
    + `<td>${cellHtml(row, "payee")}</td>`
    + `<td class="r">${cellHtml(row, "payment", "num")}</td>`
    + `<td class="c">${clearedHtml(row)}</td>`
    + `<td class="r">${cellHtml(row, "deposit", "num")}</td>`
    + `<td class="r bal">${moneyHtml(shownBalance(kind, row.balance))}</td>`
    + `</tr><tr class="l2">`
    + `<td>${splitToggleHtml(row.id, row)}</td><td></td><td>${category}</td>`
    + `<td colspan="4">${cellHtml(row, "memo")}</td>`
    + `</tr>${state.splitOpen === row.id ? splitLinesHtml(row) : ""}</tbody>`;
}

// ---- editing ------------------------------------------------------------------

function openEditor(cell, value) {
  if (state.editor && state.editor.id === NEW) {
    // Moving within the blank row keeps what was typed.
    setDraftValue(state.editor.field, state.editor.input.value);
    closeEditor();
    redrawDraft();
  }
  if (state.editor) closeEditor(false);
  const id = rowId(cell.closest("tbody.txn"));
  const field = cell.dataset.field;
  const row = rowById(id);
  if (!row) return;
  const original = fieldText(row, field);
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.value = value ?? original;
  if (field === "payee") input.setAttribute("list", "payee-list");
  if (field === "category") input.setAttribute("list", "category-list");
  if (id === NEW && PLACEHOLDERS[field]) input.placeholder = PLACEHOLDERS[field];
  if (field === "cleared") input.maxLength = 1;
  cell.classList.add("editing");
  cell.replaceChildren(input);
  state.editor = { id, field, input, cell, original };
  input.focus();
  if (value === undefined) input.select();

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      commitEditor(null);
    } else if (e.key === "Tab") {
      e.preventDefault();
      commitEditor(e.shiftKey ? -1 : 1);
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeEditor(false);
    }
  });
  input.addEventListener("blur", () => {
    if (state.editor && state.editor.input === input) commitEditor(null, true);
  });
}

// Put the cell back as it was.
function closeEditor() {
  const ed = state.editor;
  if (!ed) return;
  state.editor = null;
  ed.cell.classList.remove("editing", "saving");
  ed.cell.textContent = ed.original;
}

// The next value to edit after (id, field), moving forward (1) or back (-1).
function neighbour(id, field, step) {
  if (id === NEW) {
    // Stay in the blank row; past the memo are its split lines, if open, and
    // then its Enter button.
    const row = rowById(NEW);
    let f = TAB_ORDER.indexOf(field);
    for (;;) {
      f += step;
      if (f >= TAB_ORDER.length) {
        return state.splitOpen === NEW ? { split: "dsplit:0:category" } : { button: true };
      }
      if (f < 0) return null;
      if (!lockReason(row, TAB_ORDER[f])) return { id: NEW, field: TAB_ORDER[f] };
    }
  }
  const rows = state.register.rows;
  let r = rows.findIndex((row) => row.id === id);
  let f = TAB_ORDER.indexOf(field);
  for (;;) {
    f += step;
    if (f >= TAB_ORDER.length) { f = 0; r += 1; }
    if (f < 0) { f = TAB_ORDER.length - 1; r -= 1; }
    if (r >= rows.length && !state.register.account.is_archived) {
      return { id: NEW, field: "date" };  // on into the blank row
    }
    if (r < 0 || r >= rows.length) return null;
    if (!lockReason(rows[r], TAB_ORDER[f])) return { id: rows[r].id, field: TAB_ORDER[f] };
  }
}

async function commitEditor(step, fromBlur = false) {
  const ed = state.editor;
  if (!ed) return;
  const value = ed.input.value;
  const next = step ? neighbour(ed.id, ed.field, step) : null;

  if (ed.id === NEW) {
    // The blank row is kept in the page until it is recorded.
    state.editor = null;
    setDraftValue(ed.field, value);
    redrawDraft();
    ed.cell.classList.remove("editing");
    if (step === null && !fromBlur) {
      if (!(await recordDraft()) && !state.editor) {
        const cell = findCell(NEW, ed.field);
        if (cell) openEditor(cell);
      }
    } else if (next && next.button) {
      document.querySelector(`tbody.txn[data-id="${NEW}"] button[data-action="record"]`)
        .focus();
    } else if (next && next.split) {
      openSplitEditor(findSplitCell(next.split));
    } else if (next) {
      openEditor(findCell(next.id, next.field));
    }
    return;
  }

  // The Clr column sends a status; C and c are the same.
  const sent = ed.field === "cleared" ? parseClrMark(value) : value;
  if (ed.field === "cleared" ? sent === rowById(ed.id).cleared
      : value.trim() === ed.original.trim()) {
    closeEditor();
    if (next) openEditor(findCell(next.id, next.field));
    return;
  }

  state.editor = null;
  ed.cell.classList.add("saving");
  ed.input.readOnly = true;
  try {
    if (sent === null) throw new Error("Clr takes C, R, or nothing.");
    await save(`/api/transactions/${ed.id}`,
               { account_id: state.accountId, [ed.field]: sent });
  } catch (err) {
    toast(err.message);
    ed.cell.classList.remove("saving");
    if (fromBlur || state.editor) {
      // The person has moved on: put the old value back.
      ed.cell.classList.remove("editing");
      ed.cell.textContent = ed.original;
    } else {
      // Enter or Tab: stay in the value so it can be corrected.
      state.editor = ed;
      ed.input.readOnly = false;
      ed.input.focus();
      ed.input.select();
    }
    return;
  }
  state.pendingFocus = next;
  await refreshAfterChange(ed.id);
}

async function toggleCleared(cell) {
  const id = rowId(cell.closest("tbody.txn"));
  if (id === NEW) {
    const draft = currentDraft();
    draft.cleared = draft.cleared === "cleared" ? "uncleared" : "cleared";
    redrawDraft();
    return;
  }
  const row = rowById(id);
  if (!row || row.cleared === "reconciled") return;
  try {
    await save(`/api/transactions/${id}`, {
      account_id: state.accountId,
      cleared: row.cleared === "cleared" ? "uncleared" : "cleared",
    });
  } catch (err) {
    toast(err.message);
    return;
  }
  await refreshAfterChange(id);
}

// Balances change with almost any edit, so reload the rows on screen and the
// account list. Payees or categories may have been added too.
// extra: transactions added, so the same earliest row stays on screen.
async function refreshAfterChange(id, { extra = 0, scroll = "keep" } = {}) {
  const count = Math.max(PAGE, state.register.rows.length + extra);
  try {
    await loadAccounts();
    await loadRegister({ count, scroll });
    loadChoices();
  } catch (err) {
    toast(err.message);
    return;
  }
  const tb = document.querySelector(`tbody.txn[data-id="${id}"]`);
  if (tb) tb.classList.add("flash");
}

// ---- row menu (right-click) ---------------------------------------------------

// The items of a transaction's menu, with the reason an item cannot be used.
function rowMenuItems(row) {
  const archived = state.register.account.is_archived;
  return [
    { action: "duplicate", label: "Duplicate",
      disabled: archived ? "This account is archived." : null },
    { action: "move", label: "Move to another account…",
      disabled: row.locked ? `${reconciledWhere(row)}: it cannot be moved.` : null },
    { separator: true },
    { action: "delete", label: "Delete",
      disabled: row.locked ? `${reconciledWhere(row)}: it cannot be deleted.` : null },
  ];
}

// A split line's menu. line: {split: id} or {draftIndex}.
function splitMenuItems(row, line) {
  let disabled = null;
  if (line.split !== undefined) {
    if (row.locked) disabled = `${reconciledWhere(row)}: its lines cannot be deleted.`;
    else if (row.splits.length <= 1) {
      disabled = "This is the transaction's only line; change its category instead.";
    }
  }
  return [{ action: "delete-split", label: "Delete split line", disabled }];
}

// line: a split line of the transaction, for its own menu.
function openRowMenu(tbody, x, y, line = null) {
  closeRowMenu();
  const id = rowId(tbody);
  const row = rowById(id);
  if (!row) return;
  const menu = $("row-menu");
  menu.innerHTML = (line ? splitMenuItems(row, line) : rowMenuItems(row)).map((item) => item.separator ? "<hr>"
    : `<button type="button" role="menuitem" data-action="${item.action}"`
      + (item.disabled ? ` disabled title="${escapeHtml(item.disabled)}"` : "")
      + `>${escapeHtml(item.label)}</button>`).join("");
  tbody.classList.add("menu-open");
  state.menu = { id, tbody, line };

  // Show it at the pointer, kept inside the window.
  menu.style.left = "0px";
  menu.style.top = "0px";
  menu.hidden = false;
  const { width, height } = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(0, Math.min(x, window.innerWidth - width - 4))}px`;
  menu.style.top = `${Math.max(0, y + height > window.innerHeight ? y - height : y)}px`;
  const first = menu.querySelector("button:not(:disabled)");
  (first || menu).focus();
}

function closeRowMenu() {
  if (!state.menu) return;
  state.menu.tbody.classList.remove("menu-open");
  state.menu = null;
  $("row-menu").hidden = true;
}

function runRowMenu(action) {
  const { id, line } = state.menu;
  closeRowMenu();
  if (action === "delete-split") {
    if (line.split !== undefined) deleteSplitLine(id, line.split);
    else deleteDraftSplitLine(line.draftIndex);
  } else if (action === "delete") deleteTransaction(id);
  else if (action === "duplicate") duplicateTransaction(id);
  else if (action === "move") moveTransaction(id);
}

// Up and Down move between the items that can be used; Escape closes.
function rowMenuKey(e) {
  const items = [...$("row-menu").querySelectorAll("button:not(:disabled)")];
  if (e.key === "Escape" || e.key === "Tab") {
    e.preventDefault();
    closeRowMenu();
  } else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && items.length) {
    e.preventDefault();
    const at = items.indexOf(document.activeElement);
    const step = e.key === "ArrowDown" ? 1 : -1;
    items[(at + step + items.length) % items.length].focus();
  }
}

// Ask first, saying what goes with it: the other side of a transfer, every
// split, and (on a secondary installation) that the primary keeps its copy.
async function deleteTransaction(id) {
  const row = rowById(id);
  if (!row) return;
  const column = row.amount < 0 ? $("col-out").textContent : $("col-in").textContent;
  const lines = [`${formatDate(row.date)}   ${row.payee || "(no payee)"}`
    + `   ${column} ${money(Math.abs(row.amount))}`];
  if (!row.simple && row.splits.length) {
    lines.push("It is a split transaction: every split is deleted.");
  } else if (row.category.startsWith("[")) {
    lines.push(`It is a transfer: it is also removed from ${row.category}.`);
  }
  if (!state.isPrimary) {
    lines.push("This is a secondary installation. The deletion is not sent to the "
      + "primary: if the primary already has this transaction, it comes back with "
      + "the next copy of the primary's database.");
  }
  if (!window.confirm(`Delete this transaction?\n\n${lines.join("\n\n")}`)) return;
  if (state.editor && state.editor.id === id) closeEditor();
  try {
    await save(`/api/transactions/${id}`, undefined, "DELETE");
  } catch (err) {
    toast(err.message);
    return;
  }
  await refreshAfterChange(id, { extra: -1 });
}

// The copy has the same date; it comes last among that date's transactions.
async function duplicateTransaction(id) {
  let result;
  try {
    result = await save(`/api/transactions/${id}/duplicate`, {}, "POST");
  } catch (err) {
    toast(err.message);
    return;
  }
  await refreshAfterChange(result.id, { extra: 1 });
}

// Which account to move a transaction to: open real accounts, in the
// sidebar's groups, except this one and the other side of a transfer.
function moveTargets(row) {
  const groups = [];
  for (const group of GROUPS) {
    const members = state.accounts
      .filter((a) => group.subtypes.includes(a.subtype) && !a.is_archived
        && a.id !== state.accountId && row.category !== `[${a.path}]`)
      .sort((a, b) => group.subtypes.indexOf(a.subtype) - group.subtypes.indexOf(b.subtype));
    if (members.length) groups.push({ title: group.title, members });
  }
  return groups;
}

function askMoveTarget(row) {
  const dialog = $("move-dialog");
  const groups = moveTargets(row);
  $("move-what").textContent = `${formatDate(row.date)}   ${row.payee || "(no payee)"}`
    + `   ${money(Math.abs(row.amount))}, from ${state.register.account.path}`;
  $("move-to").innerHTML = groups.map((g) => `<optgroup label="${escapeHtml(g.title)}">`
    + g.members.map((a) => `<option value="${a.id}">${escapeHtml(a.path)}</option>`).join("")
    + "</optgroup>").join("");
  dialog.returnValue = "";
  dialog.showModal();
  $("move-to").focus();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      resolve(dialog.returnValue === "move" && $("move-to").value
        ? Number($("move-to").value) : null);
    }, { once: true });
  });
}

async function moveTransaction(id) {
  const row = rowById(id);
  if (!row) return;
  if (!moveTargets(row).length) {
    toast("There is no other open account to move it to.");
    return;
  }
  const to = await askMoveTarget(row);
  if (to === null) return;
  if (state.editor && state.editor.id === id) closeEditor();
  try {
    await save(`/api/transactions/${id}/move`,
               { account_id: state.accountId, to_account_id: to }, "POST");
  } catch (err) {
    toast(err.message);
    return;
  }
  const target = state.accounts.find((a) => a.id === to);
  await refreshAfterChange(id, { extra: -1 });
  toast(`Moved to ${target ? target.path : "the other account"}.`, "info");
}

// ---- payee and category suggestions -------------------------------------------

async function loadChoices() {
  const choices = await api("/api/choices");
  const options = (list) => list.map((v) => `<option value="${escapeHtml(v)}">`).join("");
  $("payee-list").innerHTML = options(choices.payees);
  $("category-list").innerHTML = options(choices.categories);
  $("budget-category-list").innerHTML = options(choices.budget_categories.map((c) => c.path));
  bstate.categoryKinds = new Map(choices.budget_categories.map(
    (c) => [c.path.toLowerCase(), c.kind]));
}

// ---- close --------------------------------------------------------------------

// Save what is being typed, wait for changes still on their way, stop the
// server, then close the window.
async function closeApp() {
  const btn = $("close-btn");
  btn.disabled = true;
  if (state.editor) await commitEditor(null, true);
  if (state.view === "account" && state.register && !(await closeSplit())) {
    btn.disabled = false;
    return;
  }
  await Promise.allSettled([...state.saves]);
  if (!(await budgetBeforeClose()) || !(await recordUnfinished())) {
    btn.disabled = false;
    return;
  }
  try {
    await api("/api/shutdown", { method: "POST", body: "{}" });
  } catch (err) {
    toast(`Could not stop the server: ${err.message}`);
    btn.disabled = false;
    return;
  }
  document.body.innerHTML =
    '<div class="stopped">Household Finance has stopped. You can close this window.</div>';
  // Browsers only let a page close a window that a script opened, or a tab
  // with nothing else in its history; otherwise the message above stays.
  window.close();
}

// Ask about new transactions typed but not recorded. False means stay open.
async function recordUnfinished() {
  for (const [accountId, draft] of state.drafts) {
    if (!draftTouched(draft)) continue;
    const acct = state.accounts.find((a) => a.id === accountId);
    const name = acct ? acct.path : "an account";
    if (!window.confirm(`A new transaction in ${name} has not been recorded.\n\n`
        + "OK records it. Cancel throws it away.")) continue;
    if (accountId !== state.accountId) await selectAccount(accountId);
    if (!(await recordDraft())) return false;
  }
  return true;
}

// ---- start --------------------------------------------------------------------

function wireEvents() {
  $("account-list").addEventListener("click", (e) => {
    const btn = e.target.closest("button.account");
    if (!btn) return;
    const view = btn.dataset.view;
    const shown = view === "budget" ? showBudget() : view === "report" ? showReport()
      : view === "status" ? showStatus() : selectAccount(Number(btn.dataset.id));
    shown.catch((err) => toast(err.message));
  });

  $("show-archived").checked = state.showArchived;
  $("show-archived").addEventListener("change", (e) => {
    state.showArchived = e.target.checked;
    localStorage.setItem("showArchived", state.showArchived ? "1" : "0");
    renderAccounts();
  });

  // Keep the editor open while the Enter or Clear button is pressed, so its
  // value is not lost to the blur that the click would cause.
  document.querySelector("table.register").addEventListener("mousedown", (e) => {
    if (e.target.closest(".draft-buttons button")) e.preventDefault();
  });

  document.querySelector("table.register").addEventListener("click", (e) => {
    const tbody = e.target.closest("tbody.txn");
    if (e.target.closest('button[data-action="split"]')) {
      toggleSplit(rowId(tbody));
      return;
    }
    if (e.target.closest('button[data-action="split-record"]')) {
      if (sstate.editor) commitSplitEditor(null);
      else recordSplitLine(rowId(tbody));
      return;
    }
    const action = e.target.closest(".draft-buttons button");
    if (action) {
      if (action.dataset.action === "clear") clearDraft();
      else if (state.editor && state.editor.id === NEW) commitEditor(null);
      else {
        if (sstate.editor) closeSplitEditor(true);
        recordDraft();
      }
      return;
    }
    const line = e.target.closest(".scell.editable");
    if (line) {
      if (!line.classList.contains("editing")) openSplitEditor(line);
      return;
    }
    if (e.target.closest(".cell.split.locked") && tbody) {
      toggleSplit(rowId(tbody));
      return;
    }
    const clr = e.target.closest(".cell[data-clr]");
    if (clr) {
      if (!clr.classList.contains("editing")) toggleCleared(clr);
      return;
    }
    const cell = e.target.closest(".cell.editable");
    if (cell && !cell.classList.contains("editing")) openEditor(cell);
  });

  // The page's own menu replaces the browser's on a transaction. The blank
  // row, a value being typed, and Shift+right-click keep the browser's menu.
  document.querySelector("table.register").addEventListener("contextmenu", (e) => {
    if (e.shiftKey || e.target.closest("input")) return;
    const tbody = e.target.closest("tbody.txn");
    if (!tbody) return;
    const line = e.target.closest("tr.sl");
    if (line) {
      if (line.classList.contains("draft")) return;  // a blank line
      e.preventDefault();
      openRowMenu(tbody, e.clientX, e.clientY, line.dataset.split
        ? { split: Number(line.dataset.split) } : { draftIndex: Number(line.dataset.dsplit) });
      return;
    }
    if (tbody.dataset.id === NEW) return;
    e.preventDefault();
    openRowMenu(tbody, e.clientX, e.clientY);
  });
  const menu = $("row-menu");
  menu.addEventListener("click", (e) => {
    const item = e.target.closest("button[data-action]");
    if (item && !item.disabled) runRowMenu(item.dataset.action);
  });
  menu.addEventListener("keydown", rowMenuKey);
  menu.addEventListener("contextmenu", (e) => e.preventDefault());
  // Any press outside the menu closes it; a right-click on another row then
  // opens that row's menu.
  document.addEventListener("mousedown", (e) => {
    if (state.menu && !menu.contains(e.target)) closeRowMenu();
  }, true);
  $("register-scroll").addEventListener("scroll", closeRowMenu);
  window.addEventListener("resize", closeRowMenu);
  window.addEventListener("blur", closeRowMenu);

  $("close-btn").addEventListener("click", closeApp);

  $("load-earlier-btn").addEventListener("click", () => {
    const count = state.register.rows.length + PAGE;
    loadRegister({ count, scroll: "earlier" }).catch((err) => toast(err.message));
  });
  wireBudgetEvents();
  wireReportEvents();
  wireStatusEvents();
}

async function start() {
  wireEvents();
  try {
    const [session] = await Promise.all([api("/api/session"), loadAccounts()]);
    $("session").textContent = [
      session.user ? `Signed in as ${session.user}` : "No user chosen",
      session.database,
      session.is_primary ? "primary" : "satellite",
    ].join(" · ");
    state.isPrimary = session.is_primary;
    const added = session.budget_added.filter((a) => a.entry_id !== null);
    if (added.length) {
      const what = added.map((a) => `${a.schedule}, ${formatDate(a.date)}`).join("; ");
      toast(`Budget allocations added: ${what}.`, "info");
    }
    loadChoices().catch((err) => toast(err.message));
    const saved = Number(localStorage.getItem("accountId"));
    // An address naming a report wins over the view last used.
    const view = location.hash === STATUS_HASH ? "status"
      : readReportHash() ? "report" : localStorage.getItem("view");
    if (view === "report") await showReport();
    else if (view === "status") await showStatus();
    else if (view === "budget") await showBudget();
    else if (state.accounts.some((a) => a.id === saved)) await selectAccount(saved);
  } catch (err) {
    toast(err.message);
  }
}

// budget.js, report.js and status.js are loaded after this file; all have run by
// DOMContentLoaded.
document.addEventListener("DOMContentLoaded", start);
