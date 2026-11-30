"use strict";
// tracemodel studio: the Query tab. Drag dimensions and measures (items) into wells, see the answer, keep it as a view.
// A query is {measures, rows, columns, where, how}; the server answers with a pivot (see query.py). Loaded after app.js and vcs.js,
// and uses their api(), esc(), notify(), DEF, DIMS, ITEMS, dimName(), titleOf(), memberLabel() and renderItems().

(function () {
  var HOWS = [['sum', 'Sum'], ['count', 'Count'], ['min', 'Min'], ['max', 'Max'], ['avg', 'Average']];
  var SHOW_MEASURES = 60;      // measures listed at a time in the palette (a model can have thousands: search narrows them)
  var SHOW_LABELS = 200;       // labels listed at a time in a filter (a dimension can have thousands)
  var SHOW_ROWS = 1000;        // rows drawn at a time
  var Q = blank();             // the query being built
  var WELLS = { measures: 'Measures', rows: 'Rows', columns: 'Columns', filters: 'Filters' };
  var WELL_HINT = { measures: 'items to show', rows: 'down the left', columns: 'across the top', filters: 'keep only some labels' };
  var filterDims = [];         // the dimensions in the Filters well (their labels are Q.where[d])
  var built = false, token = 0, timer = null, result = null, running = false, popup = null, confirmDrop = null;
  var search = { d: '', m: '' };

  function blank() { return { id: null, title: '', measures: [], rows: [], columns: [], where: {}, how: 'sum' }; }
  function $(id) { return document.getElementById(id); }
  function fmtN(n) { return Number(n).toLocaleString('en-US'); }
  function fmtV(v) {
    if (v === null || v === undefined) return '';
    if (Number.isInteger(v)) return v.toLocaleString('en-US');
    return v.toLocaleString('en-US', { maximumFractionDigits: Math.abs(v) < 1 ? 4 : 2 });
  }
  function dimsAll() { return Object.keys(DEF.dimensions || {}); }
  function itemsAll() { return Object.keys(DEF.items || {}); }
  function plainWhere() {   // the filters that choose something
    var w = {};
    filterDims.forEach(function (d) { if (Q.where[d] && Q.where[d].length) w[d] = Q.where[d]; });
    return w;
  }
  function spec() { return { measures: Q.measures, rows: Q.rows, columns: Q.columns, where: plainWhere(), how: Q.how }; }

  // ---- the page ----
  function build() {
    $('query-tab').innerHTML =
      '<div class="qwrap">' +
      '<aside class="qside" aria-label="Dimensions and measures">' +
      '<div class="qsec">Dimensions <span class="hint">drag to Rows, Columns or Filters</span></div>' +
      '<input id="q-dsearch" class="side-search" type="search" placeholder="Search dimensions" aria-label="Search dimensions">' +
      '<div class="qlist" id="q-dims"></div>' +
      '<div class="qsec">Measures <span class="hint">drag to Measures</span></div>' +
      '<input id="q-msearch" class="side-search" type="search" aria-label="Search measures">' +
      '<div class="qlist" id="q-meas"></div>' +
      '<div class="qsec">Saved views</div><div class="qlist" id="q-saved"></div>' +
      '</aside>' +
      '<section class="qmain" aria-label="Query">' +
      '<div class="qwells" id="q-wells"></div>' +
      '<div class="qbar" id="q-bar"></div>' +
      '<div class="qnotes" id="q-notes" role="status"></div>' +
      '<div class="qresult" id="q-result"></div>' +
      '</section></div>';
    built = true;
    renderPalette(); renderSaved(); renderWells(); renderBar(); renderResult();
  }

  function renderPalette() {
    var q = search.d.trim().toLowerCase();
    $('q-dims').innerHTML = dimsAll().filter(function (d) { return !q || (d + ' ' + dimName(d)).toLowerCase().indexOf(q) >= 0; }).map(function (d) {
      return '<div class="qchip" draggable="true" data-qk="d" data-qn="' + esc(d) + '" title="' + esc(d) + ' · ' + fmtN((DIMS[d] || []).length) + ' labels">' +
        '<span class="grip" aria-hidden="true">⋮⋮</span><span class="nm">' + esc(dimName(d)) + '</span><span class="lvl">' + fmtN((DIMS[d] || []).length) + '</span>' +
        '<button class="mb" type="button" data-qadd="d:' + esc(d) + '" aria-haspopup="true" aria-label="Add ' + esc(dimName(d)) + '">+</button></div>';
    }).join('') || '<div class="well-empty">No dimension matches.</div>';
    var all = itemsAll(), m = search.m.trim().toLowerCase();
    var hits = m ? all.filter(function (n) { return (n + ' ' + titleOf(n)).toLowerCase().indexOf(m) >= 0; }) : all;
    var shown = hits.slice(0, SHOW_MEASURES);
    $('q-msearch').placeholder = 'Search ' + fmtN(all.length) + ' measures';
    $('q-meas').innerHTML = shown.map(function (n) {
      var on = Q.measures.indexOf(n) >= 0;
      return '<div class="qchip' + (on ? ' used' : '') + '" draggable="true" data-qk="m" data-qn="' + esc(n) + '" title="' + esc(n) + '">' +
        '<span class="grip" aria-hidden="true">⋮⋮</span><span class="nm">' + esc(titleOf(n)) + '</span><span class="lvl">' + esc(ITEMS[n].dims.join(' · ')) + '</span>' +
        '<button class="mb" type="button" data-qadd="m:' + esc(n) + '" aria-label="Add ' + esc(titleOf(n)) + '">+</button></div>';
    }).join('') + (hits.length > shown.length ? '<div class="sechint">Showing ' + fmtN(shown.length) + ' of ' + fmtN(hits.length) + ': search to narrow them.</div>' : '') +
      (!hits.length ? '<div class="well-empty">No measure matches.</div>' : '');
  }

  function renderSaved() {
    var list = (DEF && DEF.queries) || [];
    $('q-saved').innerHTML = list.map(function (v) {
      return '<button class="item" type="button" data-query="' + esc(v.id) + '" aria-current="' + (Q.id === v.id) + '"><span class="nm" title="' + esc(v.title) + '">' + esc(v.title) + '</span>' +
        '<span class="ds">' + v.query.measures.length + (v.query.measures.length === 1 ? ' measure' : ' measures') + (v.query.rows.length ? ' by ' + esc(v.query.rows.join(', ')) : '') + '</span></button>';
    }).join('') || '<div class="sechint">None yet. Build a query and save it as a view.</div>';
  }

  function chip(well, name) {
    var isDim = well !== 'measures', label = isDim ? dimName(name) : titleOf(name);
    var f = well === 'filters' ? (Q.where[name] && Q.where[name].length ? Q.where[name].length + '/' + fmtN((DIMS[name] || []).length) : 'choose') : '';
    return '<div class="qchip in-well" draggable="true" data-qk="' + (isDim ? 'd' : 'm') + '" data-qn="' + esc(name) + '" data-qfrom="' + well + '">' +
      '<span class="grip" aria-hidden="true">⋮⋮</span><span class="nm" title="' + esc(name) + '">' + esc(label) + '</span>' +
      (well === 'filters' ? '<button class="fb' + (f !== 'choose' ? ' on' : '') + '" type="button" data-qfilter="' + esc(name) + '" aria-haspopup="true" aria-label="Choose labels of ' + esc(label) + '">' + FILTER_ICON + f + '</button>' : '') +
      '<button class="mb" type="button" data-qdrop="' + well + ':' + esc(name) + '" aria-label="Remove ' + esc(label) + '">×</button></div>';
  }
  function renderWells() {
    var lists = { measures: Q.measures, rows: Q.rows, columns: Q.columns, filters: filterDims };
    $('q-wells').innerHTML = Object.keys(WELLS).map(function (w) {
      var body = lists[w].map(function (n) { return chip(w, n); }).join('') || '<div class="well-empty">Drop ' + (w === 'measures' ? 'a measure' : 'a dimension') + ' here</div>';
      return '<div class="well qwell" data-qwell="' + w + '"><div class="well-h"><h2>' + WELLS[w] + '</h2><span class="hint">' + WELL_HINT[w] + '</span></div><div class="well-body">' + body + '</div></div>';
    }).join('');
  }

  function renderBar() {
    var saved = Q.id && ((DEF.queries || []).filter(function (v) { return v.id === Q.id; })[0]);
    $('q-bar').innerHTML =
      '<label class="qhow">Combine cells by <select id="q-how" aria-label="How to combine cells">' + HOWS.map(function (h) {
        return '<option value="' + h[0] + '"' + (Q.how === h[0] ? ' selected' : '') + '>' + h[1] + '</option>';
      }).join('') + '</select></label>' +
      '<button class="btn primary" type="button" id="q-run"' + (Q.measures.length ? '' : ' disabled') + ' title="The answer updates as you build the query; Run re-asks it">Run</button>' +
      '<span class="qstatus" id="q-status"></span><span class="sp"></span>' +
      '<input id="q-title" class="qtitle" type="text" maxlength="120" placeholder="Name this view" aria-label="Name of the view" value="' + esc(Q.title) + '">' +
      (saved ? '<button class="btn" type="button" id="q-update">Update view</button><button class="btn" type="button" id="q-savenew">Save as new view</button>' +
        '<button class="btn danger-ghost" type="button" id="q-delete">' + (confirmDrop === Q.id ? 'Click again to delete' : 'Delete view') + '</button>'
        : '<button class="btn" type="button" id="q-save"' + (Q.measures.length ? '' : ' disabled') + '>Save as view</button>');
    showStatus();
  }
  function showStatus() {
    var s = $('q-status');
    if (!s) return;
    if (running) { s.textContent = 'Running…'; return; }
    if (!result) { s.textContent = ''; return; }
    s.textContent = fmtN(result.data.length) + ' rows × ' + fmtN(result.columns.length) + ' columns · ' + fmtN(result.scanned) + ' cells read · ' + result.ms + ' ms';
  }

  function renderResult() {
    var el = $('q-result'), notes = $('q-notes');
    notes.innerHTML = '';
    if (!Q.measures.length) { el.innerHTML = '<div class="qhelp"><b>Drag a measure into Measures</b> to see its cells. Add dimensions to Rows and Columns to pivot them, and to Filters to keep only some labels.</div>'; return; }
    if (!result) { el.innerHTML = ''; return; }
    var r = result;
    notes.innerHTML = r.notes.map(function (n) { return '<div class="notice">' + esc(n) + '</div>'; }).join('');
    if (!r.data.length) { el.innerHTML = '<div class="qhelp">No cell matches.</div>'; return; }
    var head = '<tr>' + r.rows.map(function (d) { return '<th class="rh">' + esc(dimName(d)) + '</th>'; }).join('') + (r.rows.length ? '' : '<th class="rh"></th>') +
      r.columns.map(function (c) {
        var m = c.header[c.header.length - 1], parts = c.header.slice(0, -1).map(function (l, i) { return l === '' ? '—' : memberLabel(r.query.columns[i], l); });
        return '<th title="' + esc(c.header.join(' · ')) + '">' + (parts.length ? '<span class="ch">' + esc(parts.join(' · ')) + '</span>' : '') + '<span class="cm">' + esc(titleOf(m)) + '</span></th>';
      }).join('') + '</tr>';
    var shown = r.data.slice(0, SHOW_ROWS);
    var body = shown.map(function (row) {
      return '<tr>' + row.key.map(function (l, i) { return '<th class="rl">' + (l === '' ? '—' : esc(memberLabel(r.rows[i], l))) + '</th>'; }).join('') + (r.rows.length ? '' : '<th class="rl">All</th>') +
        row.values.map(function (v) { return '<td class="num">' + esc(fmtV(v)) + '</td>'; }).join('') + '</tr>';
    }).join('');
    el.innerHTML = '<div class="qscroll"><table class="qtable"><thead>' + head + '</thead><tbody>' + body + '</tbody></table></div>' +
      (r.data.length > shown.length ? '<div class="sechint">Showing the first ' + fmtN(shown.length) + ' of ' + fmtN(r.data.length) + ' rows: filter to narrow them.</div>' : '');
  }

  // ---- asking ----
  function changed() {
    result = null; confirmDrop = null;
    renderPalette(); renderWells(); renderBar(); renderResult();
    clearTimeout(timer);
    if (Q.measures.length) timer = setTimeout(run, 150);
  }
  function run() {
    clearTimeout(timer);
    if (!Q.measures.length) return;
    var mine = ++token;
    running = true; showStatus();
    api('POST', '/api/query', spec()).then(function (r) {
      if (mine !== token) return;
      running = false; result = r; showStatus(); renderResult();
    }).catch(function (e) {
      if (mine !== token) return;
      running = false; result = null; showStatus(); renderResult(); notify(e.message);
    });
  }

  // ---- building the query ----
  function without(list, n) { return list.filter(function (x) { return x !== n; }); }
  function put(well, kind, name) {
    if (well === 'measures') {
      if (kind !== 'm') { notify('Measures are items. Drop a dimension in Rows, Columns or Filters.'); return false; }
      if (Q.measures.indexOf(name) < 0) Q.measures.push(name);
      return true;
    }
    if (kind !== 'd') { notify('Drop a measure in Measures. Rows, Columns and Filters take dimensions.'); return false; }
    if (well === 'filters') { if (filterDims.indexOf(name) < 0) filterDims.push(name); return true; }
    var other = well === 'rows' ? 'columns' : 'rows';
    Q[other] = without(Q[other], name);
    if (Q[well].indexOf(name) < 0) Q[well].push(name);
    return true;
  }
  function take(well, name) {
    if (well === 'measures') Q.measures = without(Q.measures, name);
    else if (well === 'filters') { filterDims = without(filterDims, name); delete Q.where[name]; }
    else Q[well] = without(Q[well], name);
  }
  function dropAt(well, payload) {
    var p = payload.split(':');   // "m:name", "d:name", or "w:fromWell:kind:name" for a chip moved between wells
    var kind, name, from = null;
    if (p[0] === 'w') { from = p[1]; kind = p[2]; name = p.slice(3).join(':'); } else { kind = p[0]; name = p.slice(1).join(':'); }
    if (from === well) return;
    if (!put(well, kind, name)) return;
    if (from && from !== 'filters' && well !== 'filters') take(from, name);   // a move: the filter stays when a chip leaves rows or columns
    if (from === 'filters' && well !== 'filters') take('filters', name);
    changed();
    if (well === 'filters') openFilter(name);
  }

  // ---- a filter's labels: a fixed list beside its button, with a search ----
  function openFilter(d) { popup = { dim: d, q: '' }; drawPopup(); }
  function closeFilter() { var p = document.querySelector('.qpop'); if (p) p.remove(); popup = null; }
  function drawPopup() {
    var old = document.querySelector('.qpop'), scroll = old && old.querySelector('.list') ? old.querySelector('.list').scrollTop : 0;
    if (old) old.remove();
    if (!popup) return;
    var d = popup.dim, all = DIMS[d] || [], q = popup.q.trim().toLowerCase(), cur = Q.where[d] || [];
    var hits = q ? all.filter(function (c) { return (c + ' ' + memberLabel(d, c)).toLowerCase().indexOf(q) >= 0; }) : all;
    var shown = hits.slice(0, SHOW_LABELS);
    var el = document.createElement('div');
    el.className = 'pickpop qpop'; el.setAttribute('role', 'dialog'); el.setAttribute('aria-label', 'Filter ' + dimName(d));
    el.innerHTML = '<div class="mh"><span>Filter ' + esc(dimName(d)) + '</span><span><button class="link" type="button" data-qpall="1">Select shown</button> · <button class="link" type="button" data-qpnone="1">None</button></span></div>' +
      '<input class="qpsearch" type="search" placeholder="Search ' + fmtN(all.length) + ' labels" aria-label="Search labels" value="' + esc(popup.q) + '">' +
      '<div class="list">' + shown.map(function (c) {
        return '<label><input type="checkbox" data-qpval="' + esc(c) + '"' + (cur.indexOf(c) >= 0 ? ' checked' : '') + '>' + esc(memberLabel(d, c)) + '</label>';
      }).join('') + '</div><div class="ph">' + (hits.length > shown.length ? 'Showing ' + fmtN(shown.length) + ' of ' + fmtN(hits.length) + ': search to narrow them. ' : '') +
      (cur.length ? fmtN(cur.length) + ' chosen.' : 'Nothing chosen: every label is kept.') + '</div>';
    document.body.appendChild(el);
    el.querySelector('.list').scrollTop = scroll;
    var btn = document.querySelector('[data-qfilter="' + CSS.escape(d) + '"]');
    if (btn) {
      var a = btn.getBoundingClientRect(), w = el.offsetWidth, h = el.offsetHeight, m = 8;
      el.style.left = Math.max(m, Math.min(a.right - w, innerWidth - w - m)) + 'px';
      var top = a.bottom + 4;
      if (top + h > innerHeight - m) top = Math.max(m, a.top - h - 4);
      el.style.top = top + 'px';
    }
    var s = el.querySelector('.qpsearch');
    if (document.activeElement !== s && popup.focus !== false) { s.focus(); s.setSelectionRange(s.value.length, s.value.length); }
  }
  function setLabels(d, labels) {
    if (labels.length) Q.where[d] = labels; else delete Q.where[d];
    changed(); drawPopup();
  }

  // ---- keeping the query as a view ----
  function loadQuery(id) {
    var v = ((DEF && DEF.queries) || []).filter(function (x) { return x.id === id; })[0];
    if (!v) { notify('That view is no longer saved.'); return; }
    Q = { id: v.id, title: v.title, measures: v.query.measures.slice(), rows: v.query.rows.slice(), columns: v.query.columns.slice(),
          where: JSON.parse(JSON.stringify(v.query.where || {})), how: v.query.how || 'sum' };
    filterDims = Object.keys(Q.where);
    closeFilter();
    if (!built) build();
    changed(); renderSaved();
  }
  function refreshSaved() {
    return api('GET', '/api/queries').then(function (list) { DEF.queries = list; renderSaved(); if (typeof renderItems === 'function') renderItems(); });
  }
  function save(asNew) {
    var title = $('q-title').value;
    api('POST', '/api/queries', { title: title, query: spec(), id: asNew ? null : Q.id }).then(function (kept) {
      Q.id = kept.id; Q.title = kept.title;
      return refreshSaved().then(function () { renderBar(); notify('Saved the view ' + kept.title + '. It is listed under Views.', true); });
    }).catch(function (e) { notify(e.message); });
  }
  function drop() {
    if (confirmDrop !== Q.id) { confirmDrop = Q.id; renderBar(); setTimeout(function () { if (confirmDrop === Q.id) { confirmDrop = null; renderBar(); } }, 4000); return; }
    var gone = Q.id;
    api('DELETE', '/api/queries/' + encodeURIComponent(gone)).then(function () {
      Q.id = null; confirmDrop = null;
      return refreshSaved().then(function () { renderBar(); notify('Deleted the view.', true); });
    }).catch(function (e) { notify(e.message); });
  }

  // ---- events ----
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (popup && !t.closest('.qpop') && !t.closest('[data-qfilter]')) closeFilter();
    var b = t.closest('button');
    if (!b || !t.closest('#query-tab, .qpop, .qmenu')) return;
    var ds = b.dataset;
    if (ds.qadd) {
      closeMenu();
      var p = ds.qadd.split(':'), kind = p[0], name = p.slice(1).join(':');
      if (kind === 'm') { put('measures', 'm', name); changed(); return; }
      openMenu(b, name);
      return;
    }
    if (ds.qmenu) { closeMenu(); put(ds.qmenu, 'd', ds.qname); changed(); if (ds.qmenu === 'filters') openFilter(ds.qname); return; }
    if (ds.qdrop) { var q = ds.qdrop.split(':'); take(q[0], q.slice(1).join(':')); closeFilter(); changed(); return; }
    if (ds.qfilter) { if (popup && popup.dim === ds.qfilter) closeFilter(); else openFilter(ds.qfilter); return; }
    if (ds.qpall !== undefined) { var d = popup.dim, shownLabels = [].slice.call(document.querySelectorAll('.qpop [data-qpval]')).map(function (x) { return x.dataset.qpval; }); setLabels(d, Q.where[d] ? Q.where[d].concat(shownLabels.filter(function (c) { return Q.where[d].indexOf(c) < 0; })) : shownLabels); return; }
    if (ds.qpnone !== undefined) { setLabels(popup.dim, []); return; }
    if (ds.query) { loadQuery(ds.query); return; }
    if (b.id === 'q-run') { run(); return; }
    if (b.id === 'q-save') { save(true); return; }
    if (b.id === 'q-update') { save(false); return; }
    if (b.id === 'q-savenew') { save(true); return; }
    if (b.id === 'q-delete') { drop(); return; }
  });
  document.addEventListener('change', function (e) {
    var t = e.target;
    if (t.id === 'q-how') { Q.how = t.value; changed(); return; }
    if (t.matches && t.matches('.qpop [data-qpval]') && popup) {
      var d = popup.dim, cur = (Q.where[d] || []).slice(), at = cur.indexOf(t.dataset.qpval);
      if (t.checked && at < 0) cur.push(t.dataset.qpval); else if (!t.checked && at >= 0) cur.splice(at, 1);
      popup.focus = false;
      if (cur.length) Q.where[d] = cur; else delete Q.where[d];
      changed(); drawPopup();
    }
  });
  document.addEventListener('input', function (e) {
    var t = e.target;
    if (t.id === 'q-dsearch') { search.d = t.value; renderPalette(); }
    else if (t.id === 'q-msearch') { search.m = t.value; renderPalette(); }
    else if (t.id === 'q-title') { Q.title = t.value; }
    else if (t.classList && t.classList.contains('qpsearch') && popup) { popup.q = t.value; popup.focus = true; drawPopup(); }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && (popup || document.querySelector('.qmenu'))) { closeFilter(); closeMenu(); }
    if (e.key === 'Enter' && e.target.id === 'q-title') { e.preventDefault(); save(!Q.id); }
  });

  // a small menu to place a dimension without dragging it
  function closeMenu() { var m = document.querySelector('.qmenu'); if (m) m.remove(); }
  function openMenu(btn, name) {
    var m = document.createElement('div');
    m.className = 'wmenu qmenu'; m.setAttribute('role', 'menu');
    m.innerHTML = '<div class="mh">Add ' + esc(dimName(name)) + ' to</div>' + ['rows', 'columns', 'filters'].map(function (w) {
      return '<button type="button" role="menuitem" data-qmenu="' + w + '" data-qname="' + esc(name) + '">' + WELLS[w] + '</button>';
    }).join('');
    document.body.appendChild(m);
    var a = btn.getBoundingClientRect(), w = m.offsetWidth, h = m.offsetHeight;
    m.style.left = Math.max(8, Math.min(a.right - w, innerWidth - w - 8)) + 'px';
    m.style.top = (a.bottom + 4 + h > innerHeight - 8 ? Math.max(8, a.top - h - 4) : a.bottom + 4) + 'px';
  }
  document.addEventListener('click', function (e) { if (!e.target.closest('.qmenu') && !e.target.closest('[data-qadd]')) closeMenu(); });

  document.addEventListener('dragstart', function (e) {
    var c = e.target.closest && e.target.closest('.qchip');
    if (!c) return;
    var from = c.dataset.qfrom;
    e.dataTransfer.setData('text/plain', from ? 'w:' + from + ':' + c.dataset.qk + ':' + c.dataset.qn : c.dataset.qk + ':' + c.dataset.qn);
    e.dataTransfer.effectAllowed = from ? 'move' : 'copy';
    c.classList.add('dragging');
  });
  document.addEventListener('dragend', function (e) { var c = e.target.closest && e.target.closest('.qchip'); if (c) c.classList.remove('dragging'); });
  document.addEventListener('dragover', function (e) {
    var w = e.target.closest && e.target.closest('[data-qwell]');
    if (!w) return;
    e.preventDefault();
    w.classList.add('over');
  });
  document.addEventListener('dragleave', function (e) { var w = e.target.closest && e.target.closest('[data-qwell]'); if (w && !w.contains(e.relatedTarget)) w.classList.remove('over'); });
  document.addEventListener('drop', function (e) {
    var w = e.target.closest && e.target.closest('[data-qwell]');
    if (!w) return;
    e.preventDefault();
    w.classList.remove('over');
    var payload = e.dataTransfer.getData('text/plain');
    if (payload) dropAt(w.dataset.qwell, payload);
  });
  window.addEventListener('resize', function () { if (popup) drawPopup(); });

  // ---- what the rest of the page calls ----
  window.queryOpen = function () {
    if (!DEF) return;
    if (!built) build(); else { renderPalette(); renderSaved(); renderWells(); renderBar(); renderResult(); }
    if (Q.measures.length && !result) run();
  };
  window.queryLoad = loadQuery;
})();
