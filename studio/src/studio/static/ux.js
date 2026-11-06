"use strict";
// tracemodel studio: small page behaviours that belong to no one view: the formula in the cell panel, the checks
// summary, and the keyboard shortcuts sheet. Loaded after app.js.

document.addEventListener('click', function (e) {
  var t = e.target;
  var toggle = t.closest('[data-formula-toggle]');
  if (toggle) {
    var f = document.getElementById('fline'), open = f.classList.toggle('collapsed') === false;
    toggle.textContent = open ? 'Show less' : 'Show more';
    return;
  }
  if (t.closest('[data-formula-copy]')) {
    var text = document.getElementById('fline').textContent;
    try { navigator.clipboard.writeText(text); notify('Copied the formula.', true); } catch (err) { /* no clipboard here */ }
    return;
  }
  var edit = t.closest('[data-edit-formula]');
  if (edit) { openEditFormula(edit.dataset.editFormula); return; }
  if (t.closest('.chk-summary')) { checksOpen = !checksOpen; renderChecks(); return; }
});

var SHORTCUTS = [
  ['Enter', 'Edit the selected cell'],
  ['Esc', 'Cancel an edit, or close a menu or dialog'],
  ['Tab / Shift+Tab', 'Move to the next or previous cell'],
  ['Ctrl+Enter', 'Commit, from the commit summary'],
  ['?', 'Show this sheet']
];

document.addEventListener('keydown', function (e) {
  if (e.key !== '?' || e.ctrlKey || e.metaKey) return;
  var tag = (e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target.closest && e.target.closest('.monaco-editor'))) return;
  e.preventDefault();
  openDialog('Keyboard shortcuts', '<table class="shortcuts">' + SHORTCUTS.map(function (s) {
    return '<tr><th scope="row"><kbd>' + esc(s[0]) + '</kbd></th><td>' + esc(s[1]) + '</td></tr>';
  }).join('') + '</table><div class="dlg-actions"><button type="button" class="btn" data-dlg-cancel>Close</button></div>');
});
