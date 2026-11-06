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

// ---- pending changes: a bar at the foot of the window, and a drawer to review and commit them ----
var DRAWER_OPEN = false;

function plural(n, word) { return n + ' ' + word + (n === 1 ? '' : 's'); }

function renderChangeBar() {
  var bar = document.getElementById('changebar');
  if (!bar) return;
  bar.hidden = !CHANGES;
  if (!CHANGES) { if (DRAWER_OPEN) closeDrawer(); return; }
  bar.innerHTML = '<span class="pend-pill">' + plural(CHANGES, 'pending change') + '</span> on <b class="num">' + esc(DEF ? DEF.branch : '') + '</b>' +
    '<span class="grow"></span><button class="btn" type="button" data-discard-ask="1">Discard</button>' +
    '<button class="btn primary" type="button" id="review-changes" data-review="1">Review changes</button>';
  if (DRAWER_OPEN) loadDrawer(true);
}

// One change as GitHub shows a changed line: what it was struck through, what it is now.
function diffRows(rows) {
  var groups = [['value', 'Values'], ['item', 'Columns'], ['dimension', 'Rows and labels'], ['check', 'Checks']];
  var known = groups.map(function (g) { return g[0]; });
  var html = '';
  groups.concat([['other', 'Other']]).forEach(function (g) {
    var mine = rows.filter(function (r) { return g[0] === 'other' ? known.indexOf(r.kind) < 0 : r.kind === g[0]; });
    if (!mine.length) return;
    html += '<h3 class="dg">' + g[1] + ' <span class="chip">' + mine.length + '</span></h3>';
    mine.forEach(function (r) {
      html += '<div class="diff-row ' + esc(r.change) + '"><div class="dr-t"><span class="num">' + esc(r.title) + '</span> <span class="chip">' + esc(r.change) + '</span>' +
        (r.note ? ' <span class="sub">' + esc(r.note) + '</span>' : '') + '</div>' +
        (r.before !== null && r.before !== undefined ? '<div class="diff-before num">' + esc(r.before) + '</div>' : '') +
        (r.after !== null && r.after !== undefined ? '<div class="diff-after num">' + esc(r.after) + '</div>' : '') + '</div>';
    });
  });
  return html || '<p class="hint">Nothing changed.</p>';
}

function openDrawer() { DRAWER_OPEN = true; loadDrawer(false); }
function closeDrawer() { DRAWER_OPEN = false; var d = document.getElementById('drawer'); d.hidden = true; d.innerHTML = ''; }

function loadDrawer(keepText) {
  var d = document.getElementById('drawer');
  var sum = keepText && document.getElementById('commit-summary') ? document.getElementById('commit-summary').value : '';
  var desc = keepText && document.getElementById('commit-desc') ? document.getElementById('commit-desc').value : '';
  return api('GET', '/api/changes').then(function (c) {
    d.hidden = false;
    d.innerHTML = '<div class="drawer-h"><h2>Review changes</h2><button class="link" type="button" data-drawer-close="1" aria-label="Close">Close</button></div>' +
      '<div class="drawer-list">' + diffRows(c.rows) + '</div>' +
      '<form class="drawer-f" id="commit-form"><label class="fld"><span>Summary</span><input id="commit-summary" type="text" maxlength="72" autocomplete="off" placeholder="What changed and why" value="' + esc(sum) + '"><small id="sum-count"></small></label>' +
      '<label class="fld"><span>Description</span><textarea id="commit-desc" rows="3" placeholder="Optional">' + esc(desc) + '</textarea></label>' +
      '<div class="notice" id="commit-err" hidden></div>' +
      '<button class="btn primary wide" type="submit" id="commit-go">Commit to ' + esc(c.branch) + '</button>' +
      '<button class="link" type="button" data-discard-ask="1">Discard all changes</button></form>';
    summaryChanged();
    var f = document.getElementById('commit-summary');
    if (!keepText && f) f.focus();
  }).catch(function (e) { d.hidden = false; d.innerHTML = '<div class="notice">' + esc(e.message) + '</div>'; });
}

function summaryChanged() {
  var f = document.getElementById('commit-summary'), go = document.getElementById('commit-go');
  if (!f || !go) return;
  go.disabled = !f.value.trim();
  document.getElementById('sum-count').textContent = f.value.length + ' / 72';
}

function commitFromDrawer() {
  var sum = document.getElementById('commit-summary').value.trim(), desc = document.getElementById('commit-desc').value.trim();
  if (!sum) return;
  api('POST', '/api/commit', { message: desc ? sum + '\n\n' + desc : sum })
    .then(function (c) { closeDrawer(); return refreshAll().then(function () { notify('Committed ' + c.id + ': ' + sum, true); }); })
    .catch(function (e) { var el = document.getElementById('commit-err'); if (el) { el.textContent = e.message; el.hidden = false; } });
}

function askDiscard() {
  openDialog('Discard ' + plural(CHANGES, 'change') + '?', '<p>This puts the model back to its last commit. It cannot be undone.</p>' +
    '<div class="dlg-actions"><button type="button" class="btn" data-dlg-cancel>Keep them</button><button type="button" class="btn danger" id="dlg-go">Discard</button></div>',
    function () {
      document.getElementById('dlg-go').addEventListener('click', function () {
        api('POST', '/api/discard').then(function () { closeDialog(); closeDrawer(); return refreshAll(); }).catch(function (e) { notify(e.message); });
      });
    });
}

document.addEventListener('click', function (e) {
  var t = e.target;
  if (t.closest('[data-review]')) { openDrawer(); return; }
  if (t.closest('[data-drawer-close]')) { closeDrawer(); return; }
  if (t.closest('[data-discard-ask]')) { askDiscard(); return; }
});
document.addEventListener('input', function (e) { if (e.target.id === 'commit-summary') summaryChanged(); });
document.addEventListener('submit', function (e) { if (e.target.id === 'commit-form') { e.preventDefault(); commitFromDrawer(); } });
document.addEventListener('keydown', function (e) {
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && e.target.closest && e.target.closest('#commit-form')) { e.preventDefault(); commitFromDrawer(); }
  if (e.key === 'Escape' && DRAWER_OPEN && !document.getElementById('branch-menu') && document.getElementById('dlg').hidden) closeDrawer();
});
window.addEventListener('beforeunload', function (e) { if (CHANGES) { e.preventDefault(); e.returnValue = ''; } });

// Filled in by the History and Compare tasks.
function renderHistory() { document.getElementById('vcs').innerHTML = ''; }
function renderCompare() { document.getElementById('vcs').innerHTML = ''; }
