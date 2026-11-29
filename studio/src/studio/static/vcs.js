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
  if (window.saveHash) saveHash();
  Array.prototype.forEach.call(document.querySelectorAll('#tabs button'), function (b) {
    if (b.dataset.tab === name) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  });
  document.getElementById('model-tab').hidden = name !== 'model';
  var qt = document.getElementById('query-tab');
  if (qt) qt.hidden = name !== 'query';
  if (name !== 'model') selCell = null;
  var v = document.getElementById('vcs');
  v.hidden = name === 'model' || name === 'query';
  if (name === 'query') { sel = null; if (window.queryOpen) queryOpen(); }
  else if (name !== 'model') { sel = null; v.innerHTML = '<p class="hint">Loading…</p>'; vcsRefresh(); }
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

// A number as people read it: no float noise (215.20000000000002), at most four decimals.
function shown(v) { return typeof v === 'number' ? v.toLocaleString('en-US', { maximumFractionDigits: 4 }) : String(v); }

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
        (r.before !== null && r.before !== undefined ? '<div class="diff-before num">' + esc(shown(r.before)) + '</div>' : '') +
        (r.after !== null && r.after !== undefined ? '<div class="diff-after num">' + esc(shown(r.after)) + '</div>' : '') + '</div>';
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
// ---- History: the commits of the checked-out branch, newest first; one opens to show what it changed ----
function ago(iso) {
  var t = Date.parse(iso);
  if (isNaN(t)) return iso;
  var s = Math.max(0, (Date.now() - t) / 1000);
  var u = [[31536000, 'year'], [2592000, 'month'], [86400, 'day'], [3600, 'hour'], [60, 'minute']];
  for (var i = 0; i < u.length; i++) if (s >= u[i][0]) return plural(Math.floor(s / u[i][0]), u[i][1]) + ' ago';
  return 'just now';
}

function renderHistory() {
  var v = document.getElementById('vcs'), b = currentBranch();
  var name = b ? b.name : (DEF ? DEF.branch : 'main');
  return api('GET', '/api/log?branch=' + encodeURIComponent(name)).then(function (log) {
    if (TAB !== 'history') return;
    v.innerHTML = '<div class="vcs-h"><h2>Commits on <span class="num">' + esc(name) + '</span></h2><span class="sub">' + plural(log.length, 'commit') + '</span></div>' +
      '<div class="commits">' + (log.length ? log.map(function (c) {
        var lines = String(c.message).split('\n'), summary = lines[0];
        return '<div class="commit" data-commit-box="' + esc(c.id) + '"><button type="button" class="commit-row" data-commit-id="' + esc(c.id) + '" aria-expanded="false">' +
          '<span class="cm">' + esc(summary) + '</span><span class="sub">' + esc(c.author) + ' · <time title="' + esc(c.at) + '">' + esc(ago(c.at)) + '</time> · ' + plural(c.changes, 'change') + '</span>' +
          '<span class="chip num" data-copy="' + esc(c.id) + '" title="Copy the commit id">' + esc(c.id) + '</span></button></div>';
      }).join('') : '<p class="hint">No commits yet.</p>') + '</div>';
  });
}

function toggleCommit(id) {
  var box = document.querySelector('[data-commit-box="' + id.replace(/["\\]/g, '') + '"]');
  if (!box) return;
  var row = box.querySelector('.commit-row'), open = box.querySelector('.commit-detail');
  if (open) { open.remove(); row.setAttribute('aria-expanded', 'false'); return; }
  row.setAttribute('aria-expanded', 'true');
  api('GET', '/api/commits/' + encodeURIComponent(id)).then(function (c) {
    var d = document.createElement('div');
    d.className = 'commit-detail';
    var more = String(c.message).split('\n').slice(1).join('\n').trim();
    d.innerHTML = (more ? '<p class="cmsg">' + esc(more) + '</p>' : '') + diffRows(c.rows);
    box.appendChild(d);
  }).catch(function (e) { notify(e.message); });
}

document.addEventListener('click', function (e) {
  var chip = e.target.closest('[data-copy]');
  if (chip) {
    try { navigator.clipboard.writeText(chip.dataset.copy); notify('Copied ' + chip.dataset.copy, true); } catch (err) { /* no clipboard here */ }
    e.stopPropagation(); return;
  }
  var row = e.target.closest('[data-commit-id]');
  if (row) toggleCommit(row.dataset.commitId);
});
// ---- Compare: a branch against main, as a pull request reads: its changes, who ruled on each, and a merge ----
var COMPARE = null;   // the branch being compared

function compareBranch() {
  var others = BRANCHES.filter(function (b) { return !b.default; });
  if (COMPARE && others.some(function (b) { return b.name === COMPARE; })) return COMPARE;
  var cur = currentBranch();
  var pick = cur && !cur.default ? cur : others.filter(function (b) { return b.ahead; })[0] || others[0];
  return COMPARE = pick ? pick.name : null;
}

function changeRow(i) {
  var state = i.decision || 'undecided';
  var actions = i.own ? '<span class="sub">accepted by you</span>'
    : '<button type="button" class="btn sm" data-accept="1">Accept</button><button type="button" class="btn sm" data-reject="1">Reject</button><button type="button" class="btn sm" data-comment="1">Comment</button>';
  return '<div class="change-row ' + esc(state) + '" data-target="' + esc(i.target) + '">' +
    '<div class="dr-t"><span class="num">' + esc(i.title) + '</span> <span class="chip">' + esc(i.change) + '</span> <span class="chip st ' + esc(state) + '">' + esc(state) + '</span>' +
    ' <span class="sub">by ' + esc(i.author) + (i.by && !i.own ? ' · ' + esc(state) + ' by ' + esc(i.by) : '') + '</span><span class="grow"></span>' + actions + '</div>' +
    (i.before !== null && i.before !== undefined ? '<div class="diff-before num">' + esc(shown(i.before)) + '</div>' : '') +
    (i.after !== null && i.after !== undefined ? '<div class="diff-after num">' + esc(shown(i.after)) + '</div>' : '') +
    (i.note ? '<div class="cnote">' + esc(i.note) + '</div>' : '') +
    i.comments.map(function (c) { return '<div class="comment">' + esc(c) + '</div>'; }).join('') + '</div>';
}

function renderCompare() {
  var v = document.getElementById('vcs'), name = compareBranch();
  if (!name) { v.innerHTML = '<p class="hint">There is no other branch to compare. Make one from the branch menu.</p>'; return Promise.resolve(); }
  return api('GET', '/api/compare?branch=' + encodeURIComponent(name)).then(function (c) {
    if (TAB !== 'compare' || name !== COMPARE) return;   // an answer for a branch no longer chosen
    v.dataset.branch = name;
    var opts = BRANCHES.filter(function (b) { return !b.default; }).map(function (b) {
      return '<option value="' + esc(b.name) + '"' + (b.name === name ? ' selected' : '') + '>' + esc(b.name) + '</option>';
    }).join('');
    var accepted = c.items.filter(function (i) { return i.decision === 'accepted'; }).length;
    var badge = c.mergeable ? ['ready', 'Ready to merge'] : c.conflicts.length ? ['bad', 'Conflicts'] : ['wait', 'Needs review'];
    var defs = c.items.filter(function (i) { return i.kind !== 'value'; }), vals = c.items.filter(function (i) { return i.kind === 'value'; });
    var html = '<div class="pr-h"><div><h2>Compare</h2><div class="pr-t"><span class="num">main</span> ← <select id="compare-branch" aria-label="Branch to compare">' + opts + '</select></div>' +
      '<div class="sub">' + plural(c.ahead, 'commit') + ' ahead · ' + plural(c.items.length, 'change') + ' · ' + accepted + ' accepted</div></div>' +
      '<span class="badge ' + badge[0] + '">' + badge[1] + '</span></div>';
    html += '<div class="pr-bar"><button type="button" class="btn" id="accept-all">Accept all</button><button type="button" class="btn" id="reject-all">Reject all</button></div>';
    if (defs.length) html += '<h3 class="dg">Definitions <span class="chip">' + defs.length + '</span></h3>' + defs.map(changeRow).join('');
    if (vals.length) html += '<h3 class="dg">Values <span class="chip">' + vals.length + '</span></h3>' + vals.map(changeRow).join('');
    if (!c.items.length) html += '<p class="hint">' + esc(name) + ' changes nothing against main.</p>';
    if (c.calculated.length) {
      html += '<h3 class="dg">Calculated cells it moves <span class="chip">' + c.calculated.length + '</span></h3>' + c.calculated.slice(0, 30).map(function (k) {
        return '<div class="calc-row"><span class="num">' + esc(k.title) + '</span> <span class="diff-before num">' + esc(k.before === null ? '—' : shown(k.before)) + '</span> <span class="diff-after num">' + esc(k.after === null ? '—' : shown(k.after)) + '</span>' +
          (k.waiting.length ? ' <span class="sub">rests on ' + plural(k.waiting.length, 'undecided change') + '</span>' : '') + '</div>';
      }).join('') + (c.calculated.length > 30 ? '<p class="hint">and ' + (c.calculated.length - 30) + ' more</p>' : '');
    }
    if (c.conflicts.length) {
      html += '<h3 class="dg">Conflicts with main <span class="chip">' + c.conflicts.length + '</span></h3>' + c.conflicts.map(function (k) {
        return '<div class="change-row conflict"><div class="dr-t"><span class="num">' + esc(k.title) + '</span></div><div class="sub">was ' + esc(k.base) + ' · the branch says ' + esc(k.ours) + ' · main says ' + esc(k.theirs) + '</div></div>';
      }).join('');
    }
    html += '<div class="merge-box" id="merge-box"><input id="merge-msg" type="text" placeholder="Merge message (optional)" value="Merge ' + esc(name) + '" aria-label="Merge message">' +
      '<button type="button" class="btn primary" id="merge-go"' + (c.mergeable ? '' : ' disabled') + '>Merge into main</button>' +
      (c.reason ? '<span class="sub">' + esc(c.reason) + '</span>' : '<span class="sub">Lands the ' + plural(accepted, 'accepted change') + ' on main as one commit.</span>') + '</div>';
    v.innerHTML = html;
  }).catch(function (e) { v.innerHTML = '<div class="notice">' + esc(e.message) + '</div>'; });
}

function ruleOn(action, scopes, note) {
  return api('POST', '/api/review', { branch: document.getElementById('vcs').dataset.branch, action: action, scopes: scopes, note: note || '' });
}

function askComment(target) {
  openDialog('Comment on ' + target, '<form id="dlg-form" class="dlg-form">' + field('Comment', '<textarea id="c-note" rows="4"></textarea>', 'A comment does not accept or reject the change.') +
    '<div class="notice" id="dlg-err" hidden></div><div class="dlg-actions"><button type="button" class="btn" data-dlg-cancel>Cancel</button><button type="submit" class="btn primary">Comment</button></div></form>',
    function (root) {
      root.querySelector('#dlg-form').addEventListener('submit', function (e) {
        e.preventDefault();
        ruleOn('comment', [target], root.querySelector('#c-note').value).then(function () { closeDialog(); return renderCompare(); }).catch(function (err) { dlgError(err.message); });
      });
    });
}

document.addEventListener('click', function (e) {
  var t = e.target;
  var row = t.closest('.change-row[data-target]');
  if (row && t.closest('[data-accept]')) { ruleOn('accept', [row.dataset.target]).then(renderCompare).catch(function (x) { notify(x.message); }); return; }
  if (row && t.closest('[data-reject]')) { ruleOn('reject', [row.dataset.target]).then(renderCompare).catch(function (x) { notify(x.message); }); return; }
  if (row && t.closest('[data-comment]')) { askComment(row.dataset.target); return; }
  if (t.id === 'accept-all' || t.id === 'reject-all') {
    ruleOn(t.id === 'accept-all' ? 'accept' : 'reject', ['*']).then(renderCompare).catch(function (x) { notify(x.message); }); return;
  }
  if (t.id === 'merge-go') {
    var name = document.getElementById('vcs').dataset.branch, msg = document.getElementById('merge-msg').value;
    api('POST', '/api/merge', { branch: name, message: msg }).then(function (r) {
      notify('Merged ' + plural(r.landed.length, 'change') + ' into main' + (r.commit ? ' as ' + r.commit.id : '') + '.', true);
      return refreshAll();
    }).catch(function (x) { notify(x.message); });
  }
});
document.addEventListener('change', function (e) { if (e.target.id === 'compare-branch') { COMPARE = e.target.value; renderCompare(); } });
