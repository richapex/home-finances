"use strict";

// Budget vs. actual: for each income and expense category, how much was
// budgeted, how much came in or went out, and the difference, over a date
// range (all time by default). It uses the helpers in app.js (api, toast,
// money, moneyHtml, formatDate, escapeHtml, ...). See design-notes.md,
// section 8.
//
// Amounts are shown amounts: income and spending are both positive.
// Under/over is negative (red) on the unfavorable side: it is budgeted -
// actual for spending, so over budget is negative, and actual - budgeted for
// income, so income short of its budget is negative.
//
// Parent categories include their subcategories, and their ▸ button folds
// them away. The settings are kept between visits and are also in the
// address (#budget-report?range=...), so a bookmark opens the same report.

const RANGE_NAMES = {
  all: "All time", "this-month": "This month", "last-month": "Last month",
  "this-year": "This year", "last-year": "Last year", "last-12": "Last 12 months",
  custom: "Custom",
};

const REPORT_HASH = "#budget-report";

const rstate = {
  range: "all",
  from: "",            // typed, for a custom range
  to: "",
  showEmpty: false,    // also list categories with nothing in the range
  showArchived: false,
  collapsed: new Set(JSON.parse(localStorage.getItem("reportCollapsed") || "[]")),
  data: null,          // last /api/reports/budget response
  loading: 0,          // counts requests, so only the latest is shown
};

(function restoreReportSettings() {
  try {
    Object.assign(rstate, JSON.parse(localStorage.getItem("budgetReport") || "{}"));
  } catch { /* ignore a damaged value */ }
})();

function iso(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-`
    + `${String(d.getDate()).padStart(2, "0")}`;
}

// The from and to dates sent for the chosen range. Empty means open-ended:
// from the beginning, or through today.
function reportDates() {
  const now = new Date();
  const y = now.getFullYear(), m = now.getMonth();
  switch (rstate.range) {
    case "this-month": return { from: iso(new Date(y, m, 1)), to: iso(new Date(y, m + 1, 0)) };
    case "last-month": return { from: iso(new Date(y, m - 1, 1)), to: iso(new Date(y, m, 0)) };
    case "this-year": return { from: `${y}-01-01`, to: `${y}-12-31` };
    case "last-year": return { from: `${y - 1}-01-01`, to: `${y - 1}-12-31` };
    case "last-12": {
      const from = new Date(y - 1, m, now.getDate() + 1);
      return { from: iso(from), to: iso(now) };
    }
    case "custom": return { from: rstate.from.trim(), to: rstate.to.trim() };
    default: return { from: "", to: "" };
  }
}

function saveReportSettings() {
  const { range, from, to, showEmpty, showArchived } = rstate;
  localStorage.setItem("budgetReport", JSON.stringify({ range, from, to, showEmpty,
                                                        showArchived }));
  const params = new URLSearchParams({ range });
  if (range === "custom") {
    if (from.trim()) params.set("from", from.trim());
    if (to.trim()) params.set("to", to.trim());
  }
  if (showEmpty) params.set("empty", "1");
  if (showArchived) params.set("archived", "1");
  history.replaceState(null, "", `${REPORT_HASH}?${params}`);
}

// Settings from the address, if it names this report. True if it does.
function readReportHash() {
  const hash = location.hash;
  if (hash !== REPORT_HASH && !hash.startsWith(`${REPORT_HASH}?`)) return false;
  const params = new URLSearchParams(hash.slice(REPORT_HASH.length + 1));
  const range = params.get("range");
  if (range in RANGE_NAMES) rstate.range = range;
  rstate.from = params.get("from") || "";
  rstate.to = params.get("to") || "";
  rstate.showEmpty = params.get("empty") === "1";
  rstate.showArchived = params.get("archived") === "1";
  return true;
}

// ---- showing the report -------------------------------------------------------

async function showReport() {
  if (state.view === "account" && state.register && !(await closeSplit())) return;
  if (state.editor) closeEditor(false);
  closeRowMenu();
  leaveView("report");
  state.view = "report";
  localStorage.setItem("view", "report");
  renderAccounts();
  $("empty").hidden = true;
  $("register-view").hidden = true;
  $("budget-view").hidden = true;
  $("report-view").hidden = false;
  syncReportControls();
  saveReportSettings();
  await loadReport();
}

function leaveReport() {
  $("report-view").hidden = true;
  if (location.hash.startsWith(REPORT_HASH)) {
    history.replaceState(null, "", location.pathname + location.search);
  }
}

function syncReportControls() {
  $("report-range").value = rstate.range;
  $("report-custom").hidden = rstate.range !== "custom";
  $("report-from").value = rstate.from;
  $("report-to").value = rstate.to;
  $("report-empty").checked = rstate.showEmpty;
  $("report-archived").checked = rstate.showArchived;
}

async function loadReport() {
  const { from, to } = reportDates();
  const params = new URLSearchParams();
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  if (rstate.showArchived) params.set("archived", "true");
  const ticket = ++rstate.loading;
  const data = await api(`/api/reports/budget?${params}`);
  if (ticket !== rstate.loading || state.view !== "report") return;
  rstate.data = data;
  renderReport();
}

// Reload after a setting changed; errors (such as a date that is not one)
// are shown, and the last report stays.
function reloadReport() {
  saveReportSettings();
  loadReport().catch((err) => toast(err.message));
}

// ---- drawing ------------------------------------------------------------------

function underOverHtml(budgeted, actual, kind) {
  const diff = kind === "income" ? actual - budgeted : budgeted - actual;
  return `<span class="num${diff < 0 ? " bad" : ""}">${money(diff)}</span>`;
}

function amountCells(budgeted, actual, kind) {
  return `<td class="r">${moneyHtml(budgeted)}</td><td class="r">${moneyHtml(actual)}</td>`
    + `<td class="r">${underOverHtml(budgeted, actual, kind)}</td>`;
}

function hasActivity(r) {
  return r.budgeted !== 0 || r.actual !== 0;
}

function renderReport() {
  const data = rstate.data;
  const sub = data.from
    ? `${formatDate(data.from)} – ${formatDate(data.to)}`
    : `All time, through ${formatDate(data.to)}`;
  $("report-sub").textContent = sub;

  const byId = new Map();
  for (const s of data.sections) for (const r of s.rows) byId.set(r.id, r);
  // Hidden if an ancestor is folded away.
  const folded = (r) => {
    for (let p = byId.get(r.parent_id); p; p = byId.get(p.parent_id)) {
      if (rstate.collapsed.has(p.id)) return true;
    }
    return false;
  };

  let html = "";
  for (const s of data.sections) {
    const title = s.kind === "income" ? "Income" : "Spending";
    html += `<tr class="section"><th colspan="4">${title}</th></tr>`;
    for (const r of s.rows) {
      if (!rstate.showEmpty && !hasActivity(r)) continue;
      if (folded(r)) continue;
      const open = r.has_children && !rstate.collapsed.has(r.id);
      const toggle = r.has_children
        ? `<button type="button" class="fold" data-fold="${r.id}"`
          + ` aria-expanded="${open}" title="${open ? "Fold" : "Show"} subcategories">`
          + `${open ? "▾" : "▸"}</button>`
        : `<span class="fold-space"></span>`;
      const classes = ["cat", `d${Math.min(r.depth, 4)}`];
      if (r.has_children) classes.push("parent");
      if (r.archived) classes.push("archived");
      html += `<tr class="${classes.join(" ")}"><td title="${escapeHtml(r.path)}`
        + `${r.archived ? " (archived)" : ""}">${toggle}${escapeHtml(r.name)}</td>`
        + `${amountCells(r.budgeted, r.actual, r.kind)}</tr>`;
      // A parent's own amounts, besides its subcategories', once it is open.
      if (open && (r.own_budgeted !== 0 || r.own_actual !== 0)) {
        html += `<tr class="cat own d${Math.min(r.depth + 1, 4)}"><td>`
          + `<span class="fold-space"></span>${escapeHtml(r.name)} (itself)</td>`
          + `${amountCells(r.own_budgeted, r.own_actual, r.kind)}</tr>`;
      }
    }
    const arch = s.archived;
    if (arch.count || (rstate.showEmpty && (arch.budgeted || arch.actual))) {
      html += `<tr class="cat archived-sum"><td title="Archived categories are added`
        + ` together here; tick Archived categories to list them.">`
        + `<span class="fold-space"></span>Archived categories (${arch.count})</td>`
        + `${amountCells(arch.budgeted, arch.actual, s.kind)}</tr>`;
    }
    html += `<tr class="total"><td>Total ${title.toLowerCase()}</td>`
      + `${amountCells(s.budgeted, s.actual, s.kind)}</tr>`;
  }
  html += `<tr class="net"><td>Net (income less spending)</td>`
    + `${amountCells(data.net.budgeted, data.net.actual, "income")}</tr>`;
  $("report-body").innerHTML = html;
}

// ---- events -------------------------------------------------------------------

function wireReportEvents() {
  $("report-range").addEventListener("change", (e) => {
    rstate.range = e.target.value;
    $("report-custom").hidden = rstate.range !== "custom";
    if (rstate.range === "custom") {
      // Start from the dates the previous range covered.
      const shown = rstate.data;
      if (!rstate.from && shown && shown.from) rstate.from = formatDate(shown.from);
      if (!rstate.to && shown) rstate.to = formatDate(shown.to);
      syncReportControls();
      $("report-from").focus();
    }
    reloadReport();
  });
  for (const id of ["report-from", "report-to"]) {
    $(id).addEventListener("change", (e) => {
      rstate[id === "report-from" ? "from" : "to"] = e.target.value;
      reloadReport();
    });
    $(id).addEventListener("keydown", (e) => {
      if (e.key === "Enter") e.target.blur();
    });
  }
  $("report-empty").addEventListener("change", (e) => {
    rstate.showEmpty = e.target.checked;
    saveReportSettings();
    if (rstate.data) renderReport();
  });
  $("report-archived").addEventListener("change", (e) => {
    rstate.showArchived = e.target.checked;
    reloadReport();
  });
  $("report-body").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-fold]");
    if (!btn) return;
    const id = Number(btn.dataset.fold);
    if (rstate.collapsed.has(id)) rstate.collapsed.delete(id);
    else rstate.collapsed.add(id);
    localStorage.setItem("reportCollapsed", JSON.stringify([...rstate.collapsed]));
    renderReport();
  });
  // A bookmark or a typed address that names the report.
  window.addEventListener("hashchange", () => {
    if (readReportHash()) showReport().catch((err) => toast(err.message));
  });
}
