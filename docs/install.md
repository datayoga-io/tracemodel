# Install

Python 3.12 or later. Two dependencies: [RestrictedPython](https://github.com/zopefoundation/RestrictedPython),
which runs formulas safely, and [orjson](https://github.com/ijl/orjson), which makes loads into a store fast (not needed in
Pyodide, see below). The Excel export needs openpyxl.

```bash
pip install pytracemodel
pip install "pytracemodel[excel]"    # with model.to_excel
```

For the fewest dependencies (a wheel-less platform, a locked-down image), skip orjson. The store then uses the standard
library's `json` and gives the same results, only slower to load. Python extras can only add packages, so there is no
extra for this; install without dependencies and add the one that is required:

```bash
pip install --no-deps pytracemodel restrictedpython
```

```python
import tracemodel as tm
```

## In the browser (Pyodide)

orjson is skipped automatically there (the dependency is marked `sys_platform != 'emscripten'`), so a plain install
works and needs no flags. The store uses the standard library's `json`, which gives the same results, only slower to
load:

```python
import micropip
await micropip.install("pytracemodel")
import tracemodel as tm
```

This is meant for Pyodide only; everywhere else orjson is installed. Pyodide ships its own orjson, so for the faster
loads run `await pyodide.loadPackage("orjson")` before the import. The persistent store also needs `sqlite3`, which
older Pyodide builds (0.28) ship as a package, so run `await pyodide.loadPackage("sqlite3")` first; newer ones have it built
in. Models without a store do not need it. It runs on any Pyodide with Python 3.12 or later.
