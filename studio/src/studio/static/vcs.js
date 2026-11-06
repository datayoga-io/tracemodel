"use strict";
// tracemodel studio: version control, borrowing GitHub's shapes. A branch menu in the header, a bar and drawer
// to review and commit changes, History (the commits), and Compare (a branch against main: review, merge).
// Loaded before app.js; it uses app.js's api(), esc(), notify(), refreshAll() and DEF when it runs.

var TAB = 'model';
var BRANCHES = [];

function vcsRefresh() {
  var bn = document.querySelector('#branch .bn');
  if (bn && DEF) bn.textContent = DEF.branch;
  return api('GET', '/api/branches').then(function (b) {
    BRANCHES = b;
    renderBanner();
    if (TAB === 'history') renderHistory();
    if (TAB === 'compare') renderCompare();
  });
}

function currentBranch() { return BRANCHES.filter(function (b) { return b.current; })[0] || null; }

function renderBanner() {
  var el = document.getElementById('branch-banner'), b = currentBranch();
  if (!b || b.default) { el.hidden = true; el.innerHTML = ''; return; }
  el.hidden = false;
  el.innerHTML = 'You are on <b class="num">' + esc(b.name) + '</b>, ' + b.ahead + ' commit' + (b.ahead === 1 ? '' : 's') + ' ahead of main. ' +
    '<button class="link" type="button" data-tab="compare">Compare and merge</button>';
}

// ---- tabs ----
function setTab(name) {
  closeBranchMenu();
  TAB = name;
  Array.prototype.forEach.call(document.querySelectorAll('#tabs button'), function (b) {
    if (b.dataset.tab === name) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  });
  document.getElementById('model-tab').hidden = name !== 'model';
  var v = document.getElementById('vcs');
  v.hidden = name === 'model';
  if (name !== 'model') { sel = null; v.innerHTML = '<p class="hint">Loading…</p>'; vcsRefresh(); }
  else if (typeof render === 'function') { sel = null; bumpGrid(); render(); }
}

// ---- the branch menu ----
function closeBranchMenu() {
  var m = document.getElementById('branch-menu');
  if (m) m.remove();
  var b = document.getElementById('branch');
  if (b) b.setAttribute('aria-expanded', 'false');
}

function openBranchMenu() {
  if (document.getElementById('branch-menu')) { closeBranchMenu(); return; }
  var btn = document.getElementById('branch');
  btn.setAttribute('aria-expanded', 'true');
  var menu = document.createElement('div');
  menu.id = 'branch-menu';
  menu.className = 'popmenu';
  menu.setAttribute('role', 'dialog');
  menu.setAttribute('aria-label', 'Switch branches');
  menu.innerHTML = '<div class="pm-h">Switch branches</div>' +
    '<input id="branch-filter" type="text" placeholder="Find or create a branch…" autocomplete="off" aria-label="Find or create a branch">' +
    '<div class="notice" id="branch-msg" role="alert" hidden></div><div id="branch-rows" class="pm-rows"></div>';
  btn.parentNode.appendChild(menu);
  menuRows();
  document.getElementById('branch-filter').focus();
  vcsRefresh().then(menuRows);
}

function branchMsg(text) {
  var e = document.getElementById('branch-msg');
  if (e) { e.textContent = text || ''; e.hidden = !text; }
}

function menuRows() {
  var box = document.getElementById('branch-rows'), f = document.getElementById('branch-filter');
  if (!box || !f) return;
  var q = f.value.trim(), cur = currentBranch();
  var html = BRANCHES.filter(function (b) { return !q || b.name.toLowerCase().indexOf(q.toLowerCase()) >= 0; }).map(function (b) {
    return '<button type="button" class="branch-row' + (b.current ? ' cur' : '') + '" data-branch="' + esc(b.name) + '">' +
      '<span class="tick">' + (b.current ? '✓' : '') + '</span><span class="nm num">' + esc(b.name) + '</span>' +
      (b.default ? '<span class="chip">default</span>' : b.ahead ? '<span class="chip">' + b.ahead + ' ahead</span>' : '') +
      (b.message ? '<small>' + esc(b.author) + ' · ' + esc(b.message) + '</small>' : '') + '</button>';
  }).join('');
  if (q && !BRANCHES.some(function (b) { return b.name === q; })) {
    html += '<button type="button" class="branch-row create" data-create="' + esc(q) + '"><span class="tick">+</span>Create branch <b class="num">' + esc(q) +
      '</b> from <span class="num">' + esc(cur ? cur.name : 'main') + '</span></button>';
  }
  box.innerHTML = html || '<p class="hint">No branches match.</p>';
}

function afterBranchChange() {
  closeBranchMenu();
  sel = null;
  return refreshAll();
}

function switchBranch(name) {
  api('POST', '/api/checkout', { name: name }).then(afterBranchChange).catch(function (e) { branchMsg(e.message); });
}

function createBranch(name) {
  api('POST', '/api/branches', { name: name }).then(function () { notify('Created and switched to ' + name + '.', true); return afterBranchChange(); })
    .catch(function (e) { branchMsg(e.message); });
}

document.addEventListener('click', function (e) {
  var t = e.target;
  if (t.closest('#branch')) { openBranchMenu(); return; }
  var row = t.closest('.branch-row');
  if (row && row.dataset.branch !== undefined) { if (!row.classList.contains('cur')) switchBranch(row.dataset.branch); else closeBranchMenu(); return; }
  if (row && row.dataset.create !== undefined) { createBranch(row.dataset.create); return; }
  var tab = t.closest('[data-tab]');
  if (tab) { setTab(tab.dataset.tab); return; }
  if (!t.closest('#branch-menu')) closeBranchMenu();
});
document.addEventListener('input', function (e) { if (e.target.id === 'branch-filter') { branchMsg(''); menuRows(); } });
document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape' && document.getElementById('branch-menu')) { closeBranchMenu(); var b = document.getElementById('branch'); if (b) b.focus(); }
  if (e.key === 'Enter' && e.target.id === 'branch-filter') {
    var q = e.target.value.trim(), exact = BRANCHES.filter(function (b) { return b.name === q; })[0];
    if (exact) { if (!exact.current) switchBranch(q); else closeBranchMenu(); } else if (q) createBranch(q);
  }
});

// Filled in by the History and Compare tasks.
function renderHistory() { document.getElementById('vcs').innerHTML = ''; }
function renderCompare() { document.getElementById('vcs').innerHTML = ''; }
