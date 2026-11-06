# Studio: version-control UI, Monaco formulas, UX polish: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The studio gets a GitHub-style version-control workflow (branch switcher, a review-and-commit drawer, history, compare-and-merge), Monaco for editing formulas, and the usability fixes from the self-assessment.

**Architecture:** `tracemodel.Repo` already has branches, review (`accept`/`reject`/`comment`), `approve` and `log`; `Studio` (service.py) wraps them as plain data and `app.py` serves them. The page (static `app.js`, vanilla JS, no build) gets one new file per concern, so `app.js` does not grow further: `vcs.js` (branch menu, changes drawer, history, compare) and `formula-editor.js` (Monaco, loaded from a CDN, falling back to a textarea).

**Tech Stack:** FastAPI, pydantic, Tabulator 6.4.0 (vendored), Monaco editor 0.52.2 from `cdn.jsdelivr.net/npm`, pytest, Playwright (UI smoke test only).

**Spec:** the user's request of 2026-11-06 ("monaco editor for code formula editing", "borrow the ui concepts from github or gitlab") and the 16-point UX list from the Chrome self-assessment in this session. There is no separate spec file.

## Global Constraints

- Branch `feat/studio-model`; no PR, no push (the user has not asked). Commit per task.
- Everything goes through `tracemodel`'s public API; no new library code. (`m._deps` stays the one noted exception.)
- No build step, no npm: plain scripts in `studio/src/studio/static/`. Monaco is pinned: `https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min/vs`.
- Names from the user (branch names, commit messages, labels) are escaped when shown (`esc()`); branch names travel in a JSON body or query string, never in a path.
- The studio user is a person: `self_approve=True`. A change by another author on a repo with `self_approve=False` (an agent) is what review decides.
- Neutral examples only; no customer data (memory: neutral-examples).
- One feature per PR still holds for any PR later; this branch is the studio.

## Review Focus

- Check out another branch while changes are pending: refused with the library's message, shown in the menu; nothing changes.
- A new branch named with a space, slash, empty text, or an existing name: refused with a message; a name like `feat/x` works.
- Delete the checked-out branch or `main`: refused.
- Commit with an empty or whitespace summary: the Commit button stays disabled, and the API refuses.
- Merge a branch with nothing accepted, or one that conflicts on an accepted object: the Merge button says why and the API returns 422 with the library's text.
- A commit message or branch name containing `<img onerror=...>` renders as text everywhere.
- Monaco unreachable (offline): the formula dialog still works through the textarea, and saving still goes through the model's check.

---

### Task 1: Branches API

**Files:**
- Modify: `studio/src/studio/service.py`, `studio/src/studio/app.py`
- Test: `studio/tests/test_api.py`

**Interfaces:**
- Consumes: `Repo.branches() -> list[str]`, `new_branch(name)`, `checkout(name)`, `drop_branch(name)`, `branch_point(branch, onto)`, `log(branch) -> list[CommitInfo]`, `head_of(branch)`.
- Produces: `Studio.branches() -> list[dict]` with keys `name, head (8 chars), current (bool), default (name == "main"), ahead (commits since leaving main; 0 for main), author, at, message` of the last commit; `Studio.create_branch(name)`, `Studio.checkout(name)`, `Studio.delete_branch(name)` (refuse `main` and the checked-out one with `tm.LogError`). Routes: `GET /api/branches`, `POST /api/branches {name}` (makes it from the checked-out branch and checks it out), `POST /api/checkout {name}`, `DELETE /api/branches?name=`.

- [ ] **Step 1: Write failing tests** `test_branches_lists_main_and_current`, `test_create_branch_checks_it_out_and_lists_ahead_zero`, `test_checkout_with_pending_changes_is_refused_422_and_stays_put`, `test_branch_names_with_space_empty_or_duplicate_are_422`, `test_delete_current_or_main_is_422_and_other_branch_is_removed`, `test_a_slash_in_a_branch_name_works`. Assert on `GET /api/model` `branch` after each.
- [ ] **Step 2: Run** `cd studio && uv run pytest tests/test_api.py -k branch -q` — Expected: FAIL (404).
- [ ] **Step 3: Implement** the four `Studio` methods (hold `self.lock`) and the routes with `BranchIn(BaseModel): name: str`.
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Commit** `feat(studio): branches API`.

### Task 2: Pending changes, history and commit detail

**Files:** Modify `service.py`, `app.py`; Test `test_api.py`.

**Interfaces:**
- Consumes: `Repo.status() -> list[Op]` (`op.kind`, `op.target`, `op.key`, `op.old`, `op.new`), `Repo.log(branch)`, `Repo.show(commit) -> CommitInfo` (`.ops`).
- Produces: `_change_row(op) -> dict` with `target, kind` (`value|item|dimension|check|label`, from `op.target.split(":")[0]`), `change` (`added|changed|removed`, from `old`/`new` being None), `title` (readable: `item[coords]` for a value, else the target), `before`, `after` (plain data, for a value the entry's `value` or `formula`); `Studio.changes() -> {"branch", "rows": [...]}`; `Studio.log(branch=None)` rows gain `ops` count and `branch`; `Studio.commit_detail(id) -> {**commit, "rows": [...]}`. Routes: `GET /api/changes`, `GET /api/log?branch=`, `GET /api/commits/{id}`.

- [ ] **Step 1: Write failing tests** `test_changes_lists_a_pending_value_with_before_and_after`, `test_changes_is_empty_after_commit`, `test_commit_detail_has_rows_of_that_commit`, `test_log_of_another_branch`, `test_unknown_commit_is_404`.
- [ ] **Step 2: Run** `-k "changes or commit_detail or log"` — Expected: FAIL.
- [ ] **Step 3: Implement** `_change_row` and the three methods; an unknown commit id raises `HTTPException(404)` in the route.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(studio): pending changes, history, commit detail`.

### Task 3: Compare, review and merge API, and a proposal in the sample

**Files:** Modify `service.py`, `app.py`, `sample.py`; Test `test_api.py`.

**Interfaces:**
- Consumes: `Repo.review(branch, onto) -> Report` (`items: Item(target, change, before, after, author, commit, decision, by, level, note, comments)`, `calculated`), `Repo.conflicts(branch, onto)`, `Repo.accept/reject/comment(branch, *scopes, note=, by=, onto=)`, `Repo.approve(branch, onto, message=, check=True) -> Approved(commit, landed, left)`, `Repo.as_author(name, self_approve=False)`.
- Produces: `Studio.compare(branch, onto="main") -> {"branch","onto","ahead","items":[row+{author,commit,decision,by,note,comments,own}],"calculated":[{target,change,before,after,waiting}],"conflicts":[{target,base,ours,theirs}],"mergeable":bool,"reason":str}` where `own` is `item.author == repo.author`, and `mergeable` is true when something is accepted and nothing accepted conflicts (`reason` says otherwise); `Studio.rule(branch, action, scopes, note)` (action in accept/reject/comment; `comment` takes one scope); `Studio.merge(branch, message) -> {"commit","landed","left"}`. Routes: `GET /api/compare?branch=&onto=`, `POST /api/review {branch, action, scopes, note}`, `POST /api/merge {branch, message}`. `sample.proposal(repo)` makes branch `agent/price-review` by author `agent` (a second `Repo` via `as_author("agent", self_approve=False)` over the same log) with two value changes and one item description change, then leaves the studio on `main`; `sample_studio` calls it.

- [ ] **Step 1: Write failing tests** on a repo with an `agent` branch: `test_compare_lists_the_branch_changes_undecided`, `test_accepting_marks_them_and_merge_lands_one_commit_on_main`, `test_own_changes_are_flagged_own`, `test_merge_with_nothing_accepted_is_422`, `test_conflict_is_listed_and_merge_refused`, `test_a_rejected_change_stays_on_the_branch`, `test_comment_needs_a_note`, `test_sample_studio_has_a_proposal_branch`.
- [ ] **Step 2: Run** `-k "compare or merge or proposal or comment or conflict or rejected"` — Expected: FAIL.
- [ ] **Step 3: Implement** per Interfaces; `Studio.merge` refuses (library `LogError`, 422) when changes are pending, as `approve` does.
- [ ] **Step 4: Run** the full studio suite `cd studio && uv run pytest -q` — Expected: all PASS.
- [ ] **Step 5: Commit** `feat(studio): compare, review and merge API; a proposal branch in the sample`.

### Task 4: Page scaffolding and the branch switcher

**Files:**
- Create: `studio/src/studio/static/vcs.js`
- Modify: `static/index.html` (script tag; `<nav id="tabs">` with Model | History | Compare; `#branch` becomes a button; `#vcs` container), `static/app.css`, `static/app.js` (`refreshAll`/`boot` call `vcsRefresh()`; `render` hides the grid sections when a non-Model tab is open)
- Test: `studio/tests/test_ui.py`

**Interfaces:**
- Consumes: Task 1 routes; `api(method, url, body)`, `esc`, `notify`, `refreshAll` from `app.js`.
- Produces: globals `TAB` (`'model'|'history'|'compare'`), `setTab(name)`, `vcsRefresh()` (reloads branches and re-renders the open tab), `openBranchMenu()`. The menu is a GitHub-style popover: a filter input, the branch rows (check mark on the current one, "N ahead" chip), "Create branch from `<current>`" row when the filter text is a new name, and a footer link "View all branches". Switching or creating shows the library's refusal message inside the menu. After a successful checkout: `refreshAll()`, `sel = null`, `bumpGrid()`.
- `test_ui.py` starts `uvicorn` on a free port in a fixture and drives Chrome through Playwright (`pytest.importorskip("playwright")`, `channel="chrome"`, `--no-sandbox`); it fails the test on any console error.

- [ ] **Step 1: Write failing UI tests** `test_branch_menu_lists_branches_and_switches`, `test_creating_a_branch_with_a_slash_name`, `test_switching_with_pending_changes_shows_the_refusal_in_the_menu`, `test_page_has_no_console_errors`.
- [ ] **Step 2: Run** `cd studio && uv run --with playwright pytest tests/test_ui.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** `vcs.js` (menu, tabs, `setTab`), the HTML and CSS; keep it ES5 style like `app.js`.
- [ ] **Step 4: Run** the UI tests and the API suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(studio): branch switcher and tabs`.

### Task 5: The changes drawer and sticky commit bar

**Files:** Modify `vcs.js`, `index.html`, `app.css`, `app.js` (`renderHeader` drops the inline commit input; the `data-commit` / `data-discard` handlers move to `vcs.js`); Test `test_ui.py`.

**Interfaces:**
- Consumes: Task 2 `GET /api/changes`; existing `POST /api/commit {message}` and `POST /api/discard`.
- Produces: a bar fixed to the bottom of the window while `CHANGES > 0`: "N pending changes on `<branch>`", "Review changes", "Discard". "Review changes" opens a right-hand drawer (GitHub Desktop style): a list of changed objects grouped by kind, each with a red-before / green-after line, then a Summary input (counter to 72 characters, required), a Description textarea (sent as `message + "\n\n" + description`), and a primary "Commit to `<branch>`" button (Ctrl/Cmd+Enter). "Discard all changes" asks first. Leaving the page with pending changes triggers `beforeunload`.

- [ ] **Step 1: Write failing UI tests** `test_editing_a_cell_shows_the_bar_and_the_drawer_diff`, `test_commit_is_disabled_without_a_summary`, `test_commit_clears_the_bar_and_adds_to_history_and_discard_asks_first`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** bar and drawer; message text and values pass through `esc()`.
- [ ] **Step 4: Run** UI and API tests — Expected: PASS.
- [ ] **Step 5: Commit** `feat(studio): review changes drawer and commit bar`.

### Task 6: History tab

**Files:** Modify `vcs.js`, `app.css`; Test `test_ui.py`.

**Interfaces:**
- Consumes: Task 2 `GET /api/log?branch=`, `GET /api/commits/{id}`.
- Produces: `renderHistory()`: the current branch's commits, newest first, each row: summary, author, relative time (title attribute carries the exact time), short-id chip that copies on click, "N changes"; clicking a row expands its change rows (same red/green rendering as the drawer, shared helper `diffRows(rows)`).

- [ ] **Step 1: Write failing UI tests** `test_history_lists_commits_and_expands_one`, `test_a_message_with_markup_is_text`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(studio): history tab`.

### Task 7: Compare tab (pull request)

**Files:** Modify `vcs.js`, `app.css`; Test `test_ui.py`.

**Interfaces:**
- Consumes: Task 3 routes.
- Produces: `renderCompare()`: a branch picker (every branch but `main`, defaulting to the checked-out one, else the first with commits ahead) against `main`; a header with the title, a status badge (Ready to merge / Nothing accepted / Conflicts), "N commits ahead"; a "Changes" list grouped as Definitions and Values, each row with the diff, author, a decision chip, and Accept / Reject / Comment buttons (hidden for `own` rows, which show "accepted by you"); a "Calculated cells it moves" section with the undecided changes each rests on; a conflicts panel (base / branch / main); a merge box (message input, "Merge into main" primary button, disabled with the reason beside it). "Accept all" and "Reject all" use scope `*`. After a merge: toast with the new commit id, then `refreshAll()` and `vcsRefresh()`. Comment opens a dialog with a required note.

- [ ] **Step 1: Write failing UI tests** `test_compare_shows_the_agent_branch_and_merge_is_disabled_until_accepted`, `test_accept_all_then_merge_lands_on_main_and_history_shows_it`, `test_reject_keeps_a_change_off_main`, `test_comment_requires_a_note`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(studio): compare and merge tab`.

### Task 8: Monaco formula editor

**Files:**
- Create: `studio/src/studio/static/formula-editor.js`
- Modify: `index.html` (script tag), `app.js` (`openEditFormula`, and the add-column dialog's formula field), `app.css`; Test `test_ui.py`

**Interfaces:**
- Produces: `FormulaEditor.mount(host: HTMLElement, value: string, opts?: {height?: number, onChange?: (text) => void}) -> Promise<{getValue(): string, setValue(text), dispose(), kind: 'monaco'|'textarea'}>`. It loads the Monaco AMD loader once from the pinned CDN; on a script error or a 4 s timeout it mounts a `<textarea class="formula-fallback">` instead. Language `python`, no minimap, word wrap on, theme following `prefers-color-scheme`, font `IBM Plex Mono`. A completion provider reads the page's `ITEMS` and `DIMS`: inside `x['` it offers item names (detail: description), after `.sel(` it offers dimension names, inside `.sel(dim='` it offers that dimension's labels. The dialog's Save reads `getValue()`; Escape inside the editor does not close the dialog; the dialog's "Save formula" error (the model refusing the formula) shows under the editor.

- [ ] **Step 1: Write failing UI tests** `test_formula_dialog_uses_monaco_and_saves` (type a formula, save, the column's formula changes, the bar says 1 pending change) and `test_formula_dialog_falls_back_to_a_textarea_when_the_cdn_is_blocked` (Playwright `route("**/cdn.jsdelivr.net/**", abort)`; the same save works).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** `formula-editor.js` and wire the dialogs.
- [ ] **Step 4: Run** UI tests — Expected: PASS (the Monaco test is skipped with a message when the CDN is unreachable from the machine).
- [ ] **Step 5: Commit** `feat(studio): Monaco for editing formulas`.

### Task 9: Usability fixes from the self-assessment

**Files:** Modify `app.js`, `index.html`, `app.css`; Test `test_ui.py`.

**Interfaces:** Items map to the assessment's numbering.
- (1) A failing cell gets a tinted background, a "!" marker and a `title` with the check's reason (`cellFormatter`, `failing()`).
- (3) The cell panel's formula shows 4 lines with "Show more" / "Show less", a Copy button, and "Edit formula…" for calculated cells.
- (4) `.wrap` loses its fixed max width; the grid panel takes the remaining width between the sidebar and the cell panel.
- (6) The two intro paragraphs and "Assumptions" move into one `<details id="about">` closed by default, titled "About this example".
- (7) The checks banner becomes "N checks failing" (green "All checks pass") that expands into the per-check list with the existing Show buttons.
- (8) `setTab` and view changes clear `sel` and the cell panel.
- (12) Column headers get a `title` with the full name and unit.
- (13) "+ Add ..." rows become button-styled links.
- (14) `#toast` gets `aria-live="polite"`.
- (15) `?` opens a shortcuts dialog (Enter edit, Esc cancel, Ctrl+Enter commit, `?`); `:focus-visible` rings on buttons, links, rows.
- Not done here: (2) is Task 5; (5) a model builder from an empty repo and (16) source fields wait for the library change (#29) and a later feature.

- [ ] **Step 1: Write failing UI tests** `test_failing_cell_is_marked_with_a_reason`, `test_checks_banner_is_a_summary_that_expands`, `test_formula_in_the_panel_collapses_and_expands`, `test_switching_view_clears_the_cell_panel`, `test_question_mark_opens_the_shortcuts`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(studio): usability fixes`.

### Task 10: Docs, review and the browser pass

**Files:** Modify `studio/README.md`; no new tests.

- [ ] **Step 1:** Document the workflow (branches, drawer, history, compare, merge; Monaco needs network, else the textarea) in `studio/README.md`, and add `studio/tests/test_ui.py`'s run command.
- [ ] **Step 2:** Run `cd studio && uv run pytest -q` and `uv run --with playwright pytest tests/test_ui.py -q` and `uvx ruff check studio` — Expected: all PASS / "All checks passed".
- [ ] **Step 3:** Restart the server, walk the whole flow in Chrome (edit a cell, review changes, commit, create a branch, compare the agent branch, accept, merge, edit a formula in Monaco), and screenshot each step.
- [ ] **Step 4:** Run `/compound-engineering:ce-code-review` on the branch; apply safe fixes locally.
- [ ] **Step 5: Commit** `docs(studio): version control, Monaco, usability`.
