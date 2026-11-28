# tracemodel studio

A grid over a tracemodel model: an API and a web page, kept apart from the library. It opens on a
sample model (a development's payment forecast) and shows it the way the library holds it:
every value with its source, who entered it and what it replaced; every calculated cell with its
formula and what it read; the checks, and what fails them. Changes made in the grid are
uncommitted changes in a tracemodel `Repo`, until you commit them.

```
cd studio
uv run tracemodel-studio            # http://127.0.0.1:8000
uv run tracemodel-studio --port 8765 --author "your name"
uv run tracemodel-studio path/to/repo   # a repo made with tm.Repo.open; its title and views come from studio.json beside its log
uv run tracemodel-studio --sqlite models.sqlite              # open the models kept in a SQLite store (no extra package)
uv run tracemodel-studio --sqlite models.sqlite --import runs/a runs/b   # first add folders holding model.json and values.jsonl (--no-log: make the store without its log)
uv run pytest                       # the API tests
uv run --with playwright python -m pytest tests/test_ui.py   # the page, in Chrome (skipped without it)
```

The studio needs the pointer work in the library (`tm.Ref`, and formulas that follow a pointer),
which the sample uses.

## Models in a SQLite store

`--sqlite FILE` opens the models kept in a `tracemodel.store.sqlite.SqliteStore`: the same grid, checks and cell detail, with a
model picker beside the title. You never write SQL, and the model is never loaded: the studio reads only its definition
(dimensions, items, checks), and every number on the page is a query on the store (`read_cells` for the items of the table
on screen, `read_cell` for a cell's detail, `check_failures` for the checks). The store is read-only here (a change is refused
with a reason), and `--import DIR...` is how a model gets in: a folder holding `model.json` and `values.jsonl` is stored
under the folder's name, and importing the same name again replaces it. A new store keeps a JSONL log beside it by default, which
it can be rebuilt from (`--no-log` makes one without).

The store has one line of commits, so the history tab lists them, and there are no branches, reviews or changes to commit.
The page asks for the cells of the table it shows, and fetches another table's the first time you open it, so a model of
thousands of items costs what the table on screen costs. A table with more than a dozen items starts with its items down and its period (or last dimension) across;
move anything from Layout.

A store also holds the history of a model: a cell entered again by a later commit keeps its earlier values, and the cell detail
shows them with the commit's message.

Models with huge, sparse dimensions are fine. An item with more than 1,000 combinations of labels sends only the cells that
exist (the page treats the rest as blank), a dimension with more than 60 labels starts as a filter set to the member with the
most data, and the page opens on a table without such dimensions. Laying a huge dimension out as rows or columns is still slow.

A table with more than 40 items shows a page of them at a time (previous, next, and a search box), and the page fetches the
cells of that page only, so opening a table of thousands of items costs what one screen of it costs.

One server shows one model at a time, and the picker changes it for every page open on that server.

## The Query tab

The Query tab is a generic place to ask for any cells, in any model, without a table or a layout made for them. Drag a **measure**
(an item) into Measures, **dimensions** into Rows and Columns to pivot them, and into Filters to keep only some of their labels (a
filter opens a searchable list of the labels, which can be thousands). The answer appears as you build it, with how many cells were
read and how long it took. The `+` beside a chip places it without dragging; **Combine cells by** says what to do when several cells
land in one place (sum, count, min, max, average).

- A dimension that is not one of a measure's own is blank for it, and a filter on a dimension a measure lacks does not apply to that
  measure. Text is counted but not summed. A query stops after 200,000 cells, 5,000 rows or 200 columns and says so.
- **Save as view** keeps the query under a name. It is listed under Views in the Model tab (tagged *query*) and in the Query tab, and
  opens there. A repo keeps them in its `studio.json` (`queries`), a SQLite store in `<store>.studio.json`, beside it and per model.
  They are the studio's own: the model is never written, so a read-only store can have them too.
- The API is `POST /api/query` with `{measures, rows, columns, where, how}`. Over a store the filters and the cap go straight to
  `read_cells`, so a filter is a seek and a measure costs the cells that match.

## What's here

| Path | What it is |
| --- | --- |
| `src/studio/sample.py` | The sample model, built in a repo as a short history of commits by three authors: the dimensions, items with their formulas, the checks, and the values with their sources. The studio's title and saved views for it (the tables come from the model). |
| `src/studio/service.py` | What the grid asks of a model, as plain data. Everything goes through the library's public API, except one read of a calculated cell's exact reads (`Model._deps`), noted in the code. |
| `src/studio/query.py` | The Query tab's engine (a checked query, the pivot, the cap) and where saved queries are kept. |
| `src/studio/storestudio.py` | The same, for a model kept in a store: the definition from the store, every number a query on it. |
| `src/studio/app.py` | The FastAPI app: the API below, and the page. |
| `src/studio/static/` | The page: `index.html`, `app.css`, and `app.js` (the grid), `vcs.js` (branches, changes, history, compare), `formula-editor.js` (Monaco) and `ux.js`. No build step, no framework. The grid is [Tabulator](https://tabulator.info) 6.4.0 (MIT), kept in `static/vendor/` so the page works offline. |

## The API

| Call | Does |
| --- | --- |
| `GET /api/model` | The definition: dimensions with their labels, items (dimensions, kind, type, pointer target, unit, formula), checks, and the tables and views the grid offers. |
| `GET /api/cells` | Every cell of every item: its value (`null` when missing, with `nil` for a cell entered as nil), and the cells with changes not yet committed. |
| `GET /api/cell?item=&coords=` | One cell: its source and history (author, time, commit, earlier values) and who approved it, or its formula and the cells it read. |
| `GET /api/checks` | Each check with its failing runs: the cells to mark, and why. |
| `PUT /api/value` | Change a cell: `{item, coords, value}`, `nil: true` to enter nil, `value: null` to clear. A refused value is a 422 with the model's reason. |
| `POST /api/discard` | Drop the uncommitted changes. |
| `POST /api/commit` | Commit them: `{message}`. |
| `GET /api/log?branch=` | The commits of a branch (the checked-out one by default), newest first. |
| `GET /api/changes` | The uncommitted changes, one row per object, with what it was and what it is now. |
| `GET /api/commits/{id}` | One commit with its changes. |
| `GET /api/branches` | The branches, the checked-out one marked, and how many commits each has that `main` lacks. |
| `POST /api/branches` | `{name}`: a branch from the checked-out one, which is then checked out. A name has no spaces; `feat/x` is fine. |
| `POST /api/checkout` | `{name}`: check out a branch. Refused while changes are pending. |
| `DELETE /api/branches?name=` | Delete a branch (not `main`, not the checked-out one). |
| `GET /api/compare?branch=&onto=main` | What a branch changes against `main`, object by object with who decided each, the calculated cells it moves, any conflicts, and whether it can merge and why not. |
| `POST /api/review` | `{branch, action, scopes, note}`: `accept`, `reject` or `comment` on changes (their `target`s from compare, or `"*"` for all). Nobody's ruling counts on their own change. |
| `POST /api/merge` | `{branch, message}`: land the accepted changes on `main` as one commit. Refused, with the library's reason, when a check newly fails, an accepted change conflicts, or changes are pending. |

## Version control

The page borrows GitHub's shapes for what the library already does (a repo is a log with branches, review and approve):

- **Branch menu** (top left): the branches with how far ahead of `main` each is; type a name to create one. Switching is refused, with the reason, while changes are pending. A banner says when you are not on `main`.
- **Pending changes**: a bar at the foot of the window counts them. *Review changes* opens a drawer listing each one as before/after, with a summary and description to commit, as in GitHub Desktop. *Discard* asks first.
- **History**: the commits of the branch; open one to see what it changed.
- **Compare**: a branch against `main`, as a pull request reads. Each change by someone else can be accepted, rejected or commented on; your own are accepted by you. *Merge into main* lands what was accepted as one commit, re-running the checks. The sample has such a branch, `agent/price-review`, made by an agent.

Formulas are edited in [Monaco](https://microsoft.github.io/monaco-editor/) (the VS Code editor), loaded from jsDelivr at a pinned version, with completions for the model's item and dimension names. Offline, it falls back to a plain textarea; the model checks the formula when you save either way.

## How the page works

- The model's dimensions are flat: project, contract, engagement, line. A relation is a pointer
  item: a line points at its engagement, an engagement at its project and its contract. The grid
  builds its tree by following those pointers, so Layout decides what groups under what.
- A **model table** holds the items that share their dimensions. A **view** is a saved layout over
  items from the tables and holds no data of its own.
- Layout and filters are the page's: it fetches every cell, works out which rows and columns there
  are (nesting, Items as a field, date parts, hide empty) and hands Tabulator a tree of rows and
  nested column groups. Tabulator draws it and does the editing: a double-click or Enter edits a
  cell, a pointer opens a list of the labels it can point at, and the edit goes to the model.
- The date parts (`payment_date.dt.year`, `.dt.fiscal_quarter` ...) are read from the date values in
  the page, with the fiscal year fixed to start in April.
- A calculated cell is never stored; the model works it out, and the page asks again after every
  change.

## Not yet

- Loading and saving a model: the sample is built when the server starts.
- Branches, review and approval in the page. The repo has them; the API doesn't expose them.
- The fiscal calendar is the page's own, not the library's.
- Collapsing a group of columns: Tabulator can't, so only row groups collapse.
- One user, and no authentication. The server is for working locally.
