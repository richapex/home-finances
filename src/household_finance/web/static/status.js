"use strict";

// Budget status: the categories that currently have a budget allocation, with
// the monthly and annual allocation, the last 12 months' actual amount, and
// the all-time under/over (positive is under budget). Subcategories without
// an allocation of their own are merged into the category above them; the
// category's tooltip lists them. It has no settings. It uses the helpers in
// app.js. See design-notes.md, section 8.

const STATUS_HASH = "#budget-status";

async function showStatus() {
  if (state.view === "account" && state.register && !(await closeSplit())) return;
  if (state.editor) closeEditor(false);
  closeRowMenu();
  leaveView("status");
  state.view = "status";
  localStorage.setItem("view", "status");
  renderAccounts();
  $("empty").hidden = true;
  $("register-view").hidden = true;
  $("status-view").hidden = false;
  history.replaceState(null, "", STATUS_HASH);
  const data = await api("/api/reports/budget-status");
  if (state.view === "status") renderStatus(data);
}

function leaveStatus() {
  $("status-view").hidden = true;
  if (location.hash === STATUS_HASH) {
    history.replaceState(null, "", location.pathname + location.search);
  }
}

function statusCells(r) {
  return [r.monthly, r.annual, r.actual, r.remaining]
    .map((amount) => `<td class="r">${moneyHtml(amount)}</td>`).join("");
}

function renderStatus(data) {
  $("status-sub").textContent = "Categories with a current budget allocation · "
    + `under / over is all time, through ${formatDate(data.to)}`;
  $("status-actual").title = `${formatDate(data.from)} – ${formatDate(data.to)}`;
  let html = "";
  for (const s of data.sections) {
    const title = s.kind === "income" ? "Income" : "Spending";
    html += `<tr class="section"><th colspan="5">${title}</th></tr>`;
    for (const r of s.rows) {
      const tip = r.merged.length ? `${r.path}\nIncludes: ${r.merged.join(", ")}` : r.path;
      html += `<tr class="cat"><td title="${escapeHtml(tip)}">${escapeHtml(r.path)}</td>`
        + `${statusCells(r)}</tr>`;
    }
    html += `<tr class="total"><td>Total ${title.toLowerCase()}</td>${statusCells(s)}</tr>`;
  }
  $("status-body").innerHTML = html
    || `<tr><td colspan="5" class="muted">No category has a current budget allocation.</td></tr>`;
}

function wireStatusEvents() {
  // A bookmark or a typed address that names the report.
  window.addEventListener("hashchange", () => {
    if (location.hash === STATUS_HASH) showStatus().catch((err) => toast(err.message));
  });
}
