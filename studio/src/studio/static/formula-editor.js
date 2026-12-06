"use strict";
// tracemodel studio: the formula editor. Monaco (the editor of VS Code), loaded once from a pinned CDN version, with
// completions for the model's own names; if it can't be loaded (offline, blocked) a plain textarea stands in, so a
// formula can always be edited. The model checks a formula when it is saved, not the editor.

var FormulaEditor = (function () {
  var BASE = 'https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min';
  var loading = null;

  function load() {
    if (window.monaco) return Promise.resolve(window.monaco);
    if (loading) return loading;
    loading = new Promise(function (resolve, reject) {
      var timer = setTimeout(function () { reject(new Error('Monaco took too long to load')); }, 6000);
      var s = document.createElement('script');
      s.src = BASE + '/vs/loader.js';
      s.onerror = function () { clearTimeout(timer); reject(new Error('Monaco could not be loaded')); };
      s.onload = function () {
        // Workers must come from this origin or a blob: this one imports Monaco's worker from the CDN.
        window.MonacoEnvironment = {
          getWorkerUrl: function () {
            return 'data:text/javascript;charset=utf-8,' + encodeURIComponent("self.MonacoEnvironment = { baseUrl: '" + BASE + "/' }; importScripts('" + BASE + "/vs/base/worker/workerMain.js');");
          }
        };
        window.require.config({ paths: { vs: BASE + '/vs' } });
        window.require(['vs/editor/editor.main'], function () { clearTimeout(timer); complete(window.monaco); resolve(window.monaco); },
          function (e) { clearTimeout(timer); reject(e instanceof Error ? e : new Error('Monaco failed to start')); });
      };
      document.head.appendChild(s);
    });
    loading.catch(function () { loading = null; });   // the next dialog tries again
    return loading;
  }

  // What can be typed where: item names after lambda (the formula's parameters: lambda revenue, cost: revenue - cost), dimension names after .sel( , and a dimension's labels after dim='.
  function complete(monaco) {
    monaco.languages.registerCompletionItemProvider('python', {
      triggerCharacters: ["'", '"', '(', ',', ' '],
      provideCompletionItems: function (model, pos) {
        var before = model.getValueInRange({ startLineNumber: pos.lineNumber, startColumn: 1, endLineNumber: pos.lineNumber, endColumn: pos.column });
        var word = model.getWordUntilPosition(pos);
        var range = { startLineNumber: pos.lineNumber, endLineNumber: pos.lineNumber, startColumn: word.startColumn, endColumn: word.endColumn };
        var K = monaco.languages.CompletionItemKind, out = [], m;
        if (/lambda\s+(\w+\s*,\s*)*\w*$/.test(before)) {
          Object.keys(typeof ITEMS === 'object' ? ITEMS : {}).forEach(function (n) {
            out.push({ label: n, kind: K.Field, insertText: n, range: range, detail: ITEMS[n].description || '', documentation: ITEMS[n].kind === 'calc' ? 'calculated' : 'entered' });
          });
        } else if ((m = /\.sel\([^)]*\b(\w+)=['"]\w*$/.exec(before)) && typeof DIMS === 'object' && DIMS[m[1]]) {
          DIMS[m[1]].forEach(function (l) { out.push({ label: l, kind: K.EnumMember, insertText: l, range: range, detail: (typeof DESC === 'object' && DESC[m[1]] && DESC[m[1]][l]) || '' }); });
        } else if (/\.(sel|labels)\([^)=]*$/.test(before) || /\.sel\([^)]*,\s*\w*$/.test(before)) {
          Object.keys(typeof DIMS === 'object' ? DIMS : {}).forEach(function (d) {
            out.push({ label: d, kind: K.Property, insertText: /\.sel\(/.test(before) ? d + '=' : d, range: range, detail: (typeof DIM_TITLE === 'object' && DIM_TITLE[d]) || '' });
          });
        }
        return { suggestions: out };
      }
    });
  }

  function textarea(host, value, opts) {
    host.innerHTML = '';
    var t = document.createElement('textarea');
    t.className = 'formula-fallback';
    t.rows = 8;
    t.spellcheck = false;
    t.value = value;
    t.setAttribute('aria-label', 'Formula');
    if (opts.onChange) t.addEventListener('input', function () { opts.onChange(t.value); });
    host.appendChild(t);
    return { kind: 'textarea', getValue: function () { return t.value; }, setValue: function (v) { t.value = v; }, focus: function () { t.focus(); }, dispose: function () { host.innerHTML = ''; } };
  }

  // mount(host, value, {height, onChange}) -> Promise of {kind, getValue, setValue, focus, dispose}
  function mount(host, value, opts) {
    opts = opts || {};
    host.innerHTML = '<p class="hint">Loading the editor…</p>';
    return load().then(function (monaco) {
      host.innerHTML = '';
      var box = document.createElement('div');
      box.className = 'formula-monaco';
      box.style.height = (opts.height || 220) + 'px';
      host.appendChild(box);
      var dark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches && document.documentElement.dataset.theme !== 'light';
      var ed = monaco.editor.create(box, {
        value: value, language: 'python', theme: dark ? 'vs-dark' : 'vs', minimap: { enabled: false }, wordWrap: 'on', lineNumbers: 'off',
        scrollBeyondLastLine: false, automaticLayout: true, fontFamily: '"IBM Plex Mono", ui-monospace, monospace', fontSize: 13, tabSize: 4,
        renderLineHighlight: 'none', glyphMargin: false, folding: false, lineDecorationsWidth: 8, lineNumbersMinChars: 0, ariaLabel: 'Formula', quickSuggestions: { strings: true, other: true }
      });
      if (opts.onChange) ed.onDidChangeModelContent(function () { opts.onChange(ed.getValue()); });
      return { kind: 'monaco', getValue: function () { return ed.getValue(); }, setValue: function (v) { ed.setValue(v); }, focus: function () { ed.focus(); }, dispose: function () { ed.dispose(); } };
    }).catch(function () { return textarea(host, value, opts); });
  }

  return { mount: mount };
})();
