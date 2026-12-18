"use strict";

// Account list on the left, the chosen account's register on the right.
// Every value in a register row can be clicked and typed over; Enter or Tab
// saves it, Escape puts it back.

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

// Tab order of the values in a row.
const FIELDS = ["date", "check_number", "payee", "payment", "deposit", "category", "memo"];

const state = {
  accounts: [],
  accountId: null,
  register: null,      // last /register response
  editor: null,        // the open editor: {id, field, input, cell, original}
  pendingFocus: null,  // {id, field} to open after the next render
  showArchived: localStorage.getItem("showArchived") === "1",
  saves: new Set(),    // changes sent to the server and not yet answered
};

const $ = (id) => document.getElementById(id);

// ---- helpers ------------------------------------------------------------------

// Send a change, remembering it until the server answers, so Close can wait.
function save(path, body) {
  const request = api(path, { method: "PATCH", body: JSON.stringify(body) });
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

// Liability balances are stored negative (credits); show what is owed as positive.
function shownBalance(kind, cents) {
  return kind === "liability" ? -cents : cents;
}

let toastTimer = null;
function toast(message) {
  const el = $("toast");
  el.textContent = message;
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
      if (a.id === state.accountId) classes.push("selected");
      if (a.is_archived) classes.push("archived");
      html += `<button type="button" class="${classes.join(" ")}" data-id="${a.id}"`
        + ` title="${escapeHtml(a.path)}${a.is_archived ? " (archived)" : ""}">`
        + `<span class="name">${escapeHtml(a.path)}</span>`
        + `${moneyHtml(shownBalance(a.kind, a.balance))}</button>`;
    }
    html += "</div>";
  }
  $("account-list").innerHTML = html;
  const net = state.accounts.reduce((sum, a) => sum + a.balance, 0);
  $("networth").innerHTML = moneyHtml(net);
}

// ---- register -----------------------------------------------------------------

async function selectAccount(id) {
  if (state.editor) closeEditor(false);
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

  // Remember an editor that is open while the rows are redrawn.
  let reopen = null;
  if (state.editor) {
    const ed = state.editor;
    reopen = { id: ed.id, field: ed.field, value: ed.input.value,
               start: ed.input.selectionStart, end: ed.input.selectionEnd };
    state.editor = null;
  }

  const table = document.querySelector("table.register");
  table.querySelectorAll("tbody.txn").forEach((tb) => tb.remove());
  $("register-empty").hidden = reg.rows.length > 0;
  table.insertAdjacentHTML("beforeend", reg.rows.map((r) => rowHtml(r, acct.kind)).join(""));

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
}

function rowById(id) {
  return state.register.rows.find((r) => r.id === id);
}

function findCell(id, field) {
  return document.querySelector(`tbody.txn[data-id="${id}"] .cell[data-field="${field}"]`);
}

// Why a value cannot be typed over, or null if it can.
function lockReason(row, field) {
  switch (field) {
    case "date":
      return row.locked ? "Reconciled: the date cannot be changed." : null;
    case "category":
    case "payment":
    case "deposit":
      if (row.locked) return "Reconciled: the amount and category cannot be changed.";
      if (!row.simple) return "Split transaction: change it in the split editor.";
      return null;
    default:
      return null;
  }
}

// The text a value shows, and the text its editor starts with.
function fieldText(row, field) {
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
  const mark = { uncleared: "", cleared: "c", reconciled: "R" }[row.cleared];
  const title = { uncleared: "Not cleared. Click to mark cleared.",
                  cleared: "Cleared. Click to mark not cleared.",
                  reconciled: "Reconciled" }[row.cleared];
  return `<span class="cell clr ${row.cleared}" data-clr="1" title="${title}">${mark}</span>`;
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
    + `<td></td><td></td><td>${category}</td>`
    + `<td colspan="4">${cellHtml(row, "memo")}</td>`
    + `</tr></tbody>`;
}

// ---- editing ------------------------------------------------------------------

function openEditor(cell, value) {
  if (state.editor) closeEditor(false);
  const id = Number(cell.closest("tbody.txn").dataset.id);
  const field = cell.dataset.field;
  const row = rowById(id);
  const original = fieldText(row, field);
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.value = value ?? original;
  if (field === "payee") input.setAttribute("list", "payee-list");
  if (field === "category") input.setAttribute("list", "category-list");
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
  const rows = state.register.rows;
  let r = rows.findIndex((row) => row.id === id);
  let f = FIELDS.indexOf(field);
  for (;;) {
    f += step;
    if (f >= FIELDS.length) { f = 0; r += 1; }
    if (f < 0) { f = FIELDS.length - 1; r -= 1; }
    if (r < 0 || r >= rows.length) return null;
    if (!lockReason(rows[r], FIELDS[f])) return { id: rows[r].id, field: FIELDS[f] };
  }
}

async function commitEditor(step, fromBlur = false) {
  const ed = state.editor;
  if (!ed) return;
  const value = ed.input.value;
  const next = step ? neighbour(ed.id, ed.field, step) : null;

  if (value.trim() === ed.original.trim()) {
    closeEditor();
    if (next) openEditor(findCell(next.id, next.field));
    return;
  }

  state.editor = null;
  ed.cell.classList.add("saving");
  ed.input.readOnly = true;
  try {
    await save(`/api/transactions/${ed.id}`,
               { account_id: state.accountId, [ed.field]: value });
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
  const id = Number(cell.closest("tbody.txn").dataset.id);
  const row = rowById(id);
  if (row.cleared === "reconciled") return;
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
async function refreshAfterChange(id) {
  const count = Math.max(PAGE, state.register.rows.length);
  try {
    await loadAccounts();
    await loadRegister({ count, scroll: "keep" });
    loadChoices();
  } catch (err) {
    toast(err.message);
    return;
  }
  const tb = document.querySelector(`tbody.txn[data-id="${id}"]`);
  if (tb) tb.classList.add("flash");
}

// ---- payee and category suggestions -------------------------------------------

async function loadChoices() {
  const choices = await api("/api/choices");
  const options = (list) => list.map((v) => `<option value="${escapeHtml(v)}">`).join("");
  $("payee-list").innerHTML = options(choices.payees);
  $("category-list").innerHTML = options(choices.categories);
}

// ---- close --------------------------------------------------------------------

// Save what is being typed, wait for changes still on their way, stop the
// server, then close the window.
async function closeApp() {
  const btn = $("close-btn");
  btn.disabled = true;
  if (state.editor) await commitEditor(null, true);
  await Promise.allSettled([...state.saves]);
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

// ---- start --------------------------------------------------------------------

function wireEvents() {
  $("account-list").addEventListener("click", (e) => {
    const btn = e.target.closest("button.account");
    if (btn) selectAccount(Number(btn.dataset.id)).catch((err) => toast(err.message));
  });

  $("show-archived").checked = state.showArchived;
  $("show-archived").addEventListener("change", (e) => {
    state.showArchived = e.target.checked;
    localStorage.setItem("showArchived", state.showArchived ? "1" : "0");
    renderAccounts();
  });

  document.querySelector("table.register").addEventListener("click", (e) => {
    const clr = e.target.closest(".cell[data-clr]");
    if (clr) {
      toggleCleared(clr);
      return;
    }
    const cell = e.target.closest(".cell.editable");
    if (cell && !cell.classList.contains("editing")) openEditor(cell);
  });

  $("close-btn").addEventListener("click", closeApp);

  $("load-earlier-btn").addEventListener("click", () => {
    const count = state.register.rows.length + PAGE;
    loadRegister({ count, scroll: "earlier" }).catch((err) => toast(err.message));
  });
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
    loadChoices().catch((err) => toast(err.message));
    const saved = Number(localStorage.getItem("accountId"));
    if (state.accounts.some((a) => a.id === saved)) await selectAccount(saved);
  } catch (err) {
    toast(err.message);
  }
}

start();
