"use strict";

// The split editor in an account register (see ledger.py, "The split
// editor"). A transaction's Split button (or a click on "--Split--") opens
// its lines inline, under its row. Only one transaction is open at a time:
// opening another closes the first.
//
// Each line is a category (or a [transfer]), a memo, and an amount in the
// register's Payment or Deposit column: its effect on this account. The
// transaction's amount is the lines' total. Lines are typed over like the
// rest of the register: Enter or Tab saves, Escape puts the value back.
// A blank line at the end adds a line; right-click a line to delete it.
//
// Lines of an existing transaction are saved as they are typed. The blank row
// for a new transaction can be split too: its lines stay in the page (in
// draft.splits) until the transaction is recorded.
//
// Cell keys: "split:ID:field" (a saved line), "snew:TXN:field" (the blank line
// of a saved transaction), "dsplit:INDEX:field" (a line of the new
// transaction; INDEX = the number of lines is its blank line).

const SPLIT_FIELDS = ["category", "memo", "payment", "deposit"];

const sstate = {
  editor: null,        // the open editor: {key, input, cell, original}
  newLine: null,       // what is typed in the blank line of the open transaction
  pendingFocus: null,  // a cell key to open after the next render
};

function blankSplitLine() {
  return { category: "", memo: "", payment: "", deposit: "" };
}

function splitKeyParts(key) {
  const [type, id, field] = key.split(":");
  return { type, id, field };
}

// ---- drawing -----------------------------------------------------------------

function sCell(key, text, { locked = null, cls = "", placeholder = "" } = {}) {
  const classes = ["cell", "scell", locked ? "locked" : "editable", cls].filter(Boolean);
  return `<span class="${classes.join(" ")}" data-skey="${key}"`
    + ` data-value="${escapeHtml(text)}"`
    + (placeholder ? ` data-placeholder="${escapeHtml(placeholder)}"` : "")
    + ` title="${escapeHtml(locked || text || placeholder)}">${escapeHtml(text)}</span>`;
}

// One line's cells. values: {category, memo, payment, deposit} as text.
function splitLineCells(prefix, values, { locked = null, archived = false,
                                          placeholders = false } = {}) {
  const ph = (text) => (placeholders ? text : "");
  return "<td></td><td></td>"
    + `<td><div class="desc">`
    + sCell(`${prefix}:category`, values.category, {
      locked, cls: `cat${archived ? " archived" : ""}`, placeholder: ph("Category") })
    + sCell(`${prefix}:memo`, values.memo, { cls: "memo", placeholder: ph("Memo") })
    + "</div></td>"
    + `<td class="r">${sCell(`${prefix}:payment`, values.payment, { locked, cls: "num" })}</td>`
    + "<td></td>"
    + `<td class="r">${sCell(`${prefix}:deposit`, values.deposit, { locked, cls: "num" })}</td>`;
}

function effectText(cents) {
  return { payment: cents < 0 ? money(-cents) : "", deposit: cents > 0 ? money(cents) : "" };
}

// The lines of a saved transaction, and its blank line.
function splitLinesHtml(row) {
  const locked = row.locked ? `${reconciledWhere(row)}: only the memos can be changed.` : null;
  let html = row.splits.map((s) => `<tr class="sl" data-split="${s.id}">`
    + splitLineCells(`split:${s.id}`, { category: s.category, memo: s.memo,
                                         ...effectText(s.amount) },
                     { locked, archived: s.archived })
    + "<td></td></tr>").join("");
  if (!row.locked) {
    const line = sstate.newLine || blankSplitLine();
    html += `<tr class="sl draft" data-snew="${row.id}">`
      + splitLineCells(`snew:${row.id}`, line, { placeholders: true })
      + `<td class="r draft-buttons"><button type="button" data-action="split-record"`
      + ` title="Add this line (Enter)">Enter</button></td></tr>`;
  }
  return html;
}

// The lines of the new transaction, and its blank line.
function draftSplitLinesHtml(draft) {
  return draft.splits.map((ln, i) => draftSplitLineHtml(ln, i, false)).join("")
    + draftSplitLineHtml(blankSplitLine(), draft.splits.length, true);
}

function draftSplitLineHtml(line, index, blank) {
  return `<tr class="sl${blank ? " draft" : ""}" data-dsplit="${index}">`
    + splitLineCells(`dsplit:${index}`, line, { placeholders: blank }) + "<td></td></tr>";
}

// The new transaction's total, from its lines (cents; its effect on the account).
function draftSplitTotal(draft) {
  let total = 0;
  for (const ln of draft.splits) {
    try {
      total += amountCents(ln.deposit) - amountCents(ln.payment);
    } catch { /* not an amount yet; the server will say so */ }
  }
  return total;
}

function amountCents(text) {
  const t = (text || "").replace(/[$,\s]/g, "");
  if (t === "") return 0;
  if (!/^-?\d*\.?\d*$/.test(t)) throw new Error("not an amount");
  return Math.round(Number(t) * 100);
}

function splitToggleHtml(id, row) {
  const open = state.splitOpen === id;
  const isSplit = row.draft ? row.draft.splits.length > 0 : !row.simple;
  return `<button type="button" class="split-btn${open ? " open" : ""}${isSplit ? " has" : ""}"`
    + ` data-action="split" aria-expanded="${open}"`
    + ` title="${open ? "Hide the split lines" : "Show and change the split lines"}">`
    + `Split ${open ? "▾" : "▸"}</button>`;
}

// ---- opening and closing -----------------------------------------------------

// Open id's lines (a transaction id or NEW), closing any other first.
async function toggleSplit(id) {
  const opening = state.splitOpen !== id;
  if (!(await closeSplit())) return;
  if (opening) {
    state.splitOpen = id;
    if (id === NEW) startDraftSplit();
  }
  renderRegister();
  const tbody = document.querySelector(`tbody.txn[data-id="${id}"]`);
  if (!tbody) return;
  // Bring the lines into view, keeping the row itself on screen.
  if (opening) tbody.lastElementChild.scrollIntoView({ block: "nearest" });
  tbody.firstElementChild.scrollIntoView({ block: "nearest" });
  tbody.querySelector("button.split-btn").focus({ preventScroll: true });
}

// Opening the new transaction's lines: what is typed in its row becomes the
// first line.
function startDraftSplit() {
  const draft = currentDraft();
  if (draft.splits.length) return;
  if (draft.category || draft.payment || draft.deposit) {
    draft.splits.push({ category: draft.category, memo: "", payment: draft.payment,
                        deposit: draft.deposit });
  }
}

// Close the open transaction's lines: save what is being typed, and ask about
// a blank line that was typed in but not added. False means stay open.
async function closeSplit() {
  if (sstate.editor) await commitSplitEditor(null, true);
  const id = state.splitOpen;
  if (id !== null && id !== NEW && splitLineTouched(sstate.newLine)) {
    if (window.confirm("A new split line has not been added.\n\n"
        + "OK adds it. Cancel throws it away.")) {
      if (!(await recordSplitLine(id))) return false;
    }
  }
  sstate.newLine = null;
  state.splitOpen = null;
  return true;
}

function splitLineTouched(line) {
  return !!line && SPLIT_FIELDS.some((f) => line[f].trim() !== "");
}

// ---- editing -----------------------------------------------------------------

function findSplitCell(key) {
  return key && document.querySelector(`table.register .scell[data-skey="${key}"]`);
}

function openSplitEditor(cell, value) {
  if (state.editor) commitEditor(null, true);
  if (sstate.editor) closeSplitEditor(true);
  const key = cell.dataset.skey;
  const { field } = splitKeyParts(key);
  const original = cell.dataset.value;
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.value = value ?? original;
  if (field === "category") input.setAttribute("list", "category-list");
  if (cell.dataset.placeholder) input.placeholder = cell.dataset.placeholder;
  cell.classList.add("editing");
  cell.replaceChildren(input);
  sstate.editor = { key, input, cell, original };
  input.focus();
  if (value === undefined) input.select();

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      commitSplitEditor(null);
    } else if (e.key === "Tab") {
      e.preventDefault();
      commitSplitEditor(e.shiftKey ? -1 : 1);
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeSplitEditor();
    }
  });
  input.addEventListener("blur", () => {
    if (sstate.editor && sstate.editor.input === input) commitSplitEditor(null, true);
  });
}

// Put the cell back. keep: a blank line's typed value is kept.
function closeSplitEditor(keep = false) {
  const ed = sstate.editor;
  if (!ed) return;
  sstate.editor = null;
  if (keep && splitKeyParts(ed.key).type !== "split") {
    keepSplitValue(ed);
    return;
  }
  ed.cell.classList.remove("editing", "saving");
  ed.cell.textContent = ed.original;
}

// The key of the next line value, or {button} past the last one.
function splitNeighbour(key, step) {
  const tbody = findSplitCell(key)?.closest("tbody.txn");
  if (!tbody) return null;
  const cells = [...tbody.querySelectorAll("tr.sl .scell.editable")];
  const next = cells[cells.findIndex((c) => c.dataset.skey === key) + step];
  if (next) return next.dataset.skey;
  if (step > 0) {
    return { button: tbody.querySelector('button[data-action="split-record"]')
      || tbody.querySelector('button[data-action="record"]') };
  }
  return null;
}

// Keep what was typed in a blank line, or in a line of the new transaction,
// and show it in place (replacing cells would lose a click).
function keepSplitValue(ed) {
  const { type, id, field } = splitKeyParts(ed.key);
  const value = ed.input.value.trim();
  let line;
  if (type === "snew") {
    sstate.newLine = sstate.newLine || blankSplitLine();
    line = sstate.newLine;
  } else {
    const draft = currentDraft();
    const index = Number(id);
    if (index === draft.splits.length) {
      if (value === "") {
        ed.cell.classList.remove("editing");
        ed.cell.textContent = "";
        return;
      }
      draft.splits.push(blankSplitLine());
      // This row is now that line; a new blank line goes after it.
      const tr = ed.cell.closest("tr");
      tr.classList.remove("draft");
      tr.insertAdjacentHTML("afterend",
        draftSplitLineHtml(blankSplitLine(), draft.splits.length, true));
    }
    line = draft.splits[index];
  }
  line[field] = value;
  // A line has one amount.
  const other = field === "payment" ? "deposit" : field === "deposit" ? "payment" : null;
  if (other && value) {
    line[other] = "";
    const cell = findSplitCell(`${type}:${id}:${other}`);
    if (cell) {
      cell.textContent = "";
      cell.dataset.value = "";
    }
  }
  ed.cell.classList.remove("editing", "saving");
  ed.cell.textContent = value;
  ed.cell.dataset.value = value;
  ed.cell.title = value || ed.cell.dataset.placeholder || "";
  if (type === "dsplit") redrawDraft();
}

async function commitSplitEditor(step, fromBlur = false) {
  const ed = sstate.editor;
  if (!ed) return;
  const { type, id, field } = splitKeyParts(ed.key);
  const value = ed.input.value;

  if (type !== "split") {
    sstate.editor = null;
    keepSplitValue(ed);
    const next = step ? splitNeighbour(ed.key, step) : null;
    if (step === null && !fromBlur) {
      const ok = type === "snew" ? await recordSplitLine(Number(id)) : await recordDraft();
      if (!ok && !sstate.editor) {
        const cell = findSplitCell(ed.key);
        if (cell) openSplitEditor(cell);
      }
    } else if (next && next.button) {
      next.button.focus();
    } else if (next) {
      openSplitEditor(findSplitCell(next));
    }
    return;
  }

  const next = step ? splitNeighbour(ed.key, step) : null;
  if (value.trim() === ed.original.trim()) {
    closeSplitEditor();
    if (next && next.button) next.button.focus();
    else if (next) openSplitEditor(findSplitCell(next));
    return;
  }
  sstate.editor = null;
  ed.cell.classList.add("saving");
  ed.input.readOnly = true;
  const txnId = Number(ed.cell.closest("tbody.txn").dataset.id);
  try {
    await save(`/api/splits/${id}`, { account_id: state.accountId, [field]: value });
  } catch (err) {
    toast(err.message);
    ed.cell.classList.remove("saving");
    if (fromBlur || sstate.editor || state.editor) {
      ed.cell.classList.remove("editing");
      ed.cell.textContent = ed.original;
    } else {
      sstate.editor = ed;
      ed.input.readOnly = false;
      ed.input.focus();
      ed.input.select();
    }
    return;
  }
  sstate.pendingFocus = next && !next.button ? next : null;
  await refreshAfterChange(txnId);
}

// Add the blank line of transaction id. The blank line is ready for another.
async function recordSplitLine(id) {
  const line = sstate.newLine;
  if (!splitLineTouched(line)) return true;
  try {
    await save(`/api/transactions/${id}/splits`, { account_id: state.accountId, ...line }, "POST");
  } catch (err) {
    toast(err.message);
    return false;
  }
  sstate.newLine = null;
  if (state.splitOpen === id) sstate.pendingFocus = `snew:${id}:category`;
  await refreshAfterChange(id);
  return true;
}

// ---- deleting a line ---------------------------------------------------------

async function deleteSplitLine(txnId, splitId) {
  const row = rowById(txnId);
  const line = row && row.splits.find((s) => s.id === splitId);
  if (!line) return;
  const amount = line.amount < 0 ? `${$("col-out").textContent} ${money(-line.amount)}`
    : `${$("col-in").textContent} ${money(line.amount)}`;
  if (!window.confirm(`Delete the ${line.category} line (${amount})?`)) return;
  if (sstate.editor) closeSplitEditor();
  try {
    await save(`/api/splits/${splitId}?account_id=${state.accountId}`, undefined, "DELETE");
  } catch (err) {
    toast(err.message);
    return;
  }
  await refreshAfterChange(txnId);
}

function deleteDraftSplitLine(index) {
  const draft = currentDraft();
  if (index >= draft.splits.length) return;
  if (sstate.editor) closeSplitEditor(true);
  draft.splits.splice(index, 1);
  renderRegister();
}

// ---- before redrawing the register -------------------------------------------

// Remember an open line editor while the rows are redrawn; reopen it after.
function saveSplitEditorForRender() {
  if (!sstate.editor) return null;
  const ed = sstate.editor;
  sstate.editor = null;
  return { key: ed.key, value: ed.input.value, start: ed.input.selectionStart,
           end: ed.input.selectionEnd };
}

function restoreSplitEditorAfterRender(saved) {
  if (saved) {
    const cell = findSplitCell(saved.key);
    if (cell) {
      openSplitEditor(cell, saved.value);
      sstate.editor.input.setSelectionRange(saved.start, saved.end);
    }
  } else if (sstate.pendingFocus) {
    const cell = findSplitCell(sstate.pendingFocus);
    sstate.pendingFocus = null;
    if (cell) {
      openSplitEditor(cell);
      cell.scrollIntoView({ block: "nearest" });
    }
  }
}
