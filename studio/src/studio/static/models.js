"use strict";
// tracemodel studio: the model picker. A studio started on a DuckDB file lists its models here; the one chosen is
// opened on the server and the page loads it. Loaded after app.js and uses its api() and notify().

(function () {
  var pick = document.getElementById('model-picker');
  function fmt(n) { return Number(n).toLocaleString('en-US'); }
  MODEL_OPENED.then(function () { return api('GET', '/api/models'); }).then(function (r) {
    MODEL_NAME = r.current; if (window.saveHash) saveHash();
    if (!r.models.length) return;
    pick.innerHTML = r.models.map(function (m) {
      return '<option value="' + esc(m.name) + '"' + (m.name === r.current ? ' selected' : '') + '>' + esc(m.title) + ' · ' + fmt(m.cells) + ' cells</option>';
    }).join('');
    pick.hidden = false;
  }).catch(function () { /* a repo or the sample: no picker */ });
  pick.addEventListener('change', function () {
    var name = pick.value;
    pick.disabled = true;
    api('POST', '/api/models/open', { name: name }).then(function () {
      history.replaceState(null, '', '#model=' + encodeURIComponent(name));   // the new model opens on its own first table
      location.reload();
    })
      .catch(function (e) { pick.disabled = false; notify(e.message); });
  });
})();
