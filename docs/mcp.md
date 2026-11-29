# The MCP server

`tracemodel-mcp` serves one tracemodel repo to an AI agent over [MCP](https://modelcontextprotocol.io), so the agent
reads and changes it with a few tools instead of running Python. It needs the MCP SDK, which the core library doesn't:

```bash
pip install "pytracemodel[mcp]"
tracemodel-mcp --repo ./model-repo --author agent
```

`--repo` is the repo directory (made if it doesn't exist). `--author` is who the commits are by, and the actor the write
checks see. The server talks over stdio, so a client starts it. For Claude Code:

```bash
claude mcp add tracemodel -- tracemodel-mcp --repo ./model-repo --author agent
```

Any MCP client takes the same command and arguments.

## A model in a persistent store

The server can serve one model of a [persistent store](guide/saving.md) instead of a repo. The model is never loaded: the agent reads
through the store's queries (a page of cells, one cell, the failing checks) and writes through `Store.apply`, so a model of
137,000 cells answers a read in milliseconds and the server holds about 200 MB.

```bash
tracemodel-mcp --store ./models.store --model retail --author agent        # --model may be left out for a store of one model
```

The tools are the same, with these differences:

- `apply` is `Store.apply` with the batch as one commit, refused as a whole if an op is invalid, the policy denies one, or a
  check that passed would fail. A change of values takes milliseconds; a change of dimensions, items, formulas or checks calculates the whole
  model again (about 5 seconds on 137,000 cells).
- `query` `table` and `evaluate` need every value, so they work on a store of up to 200,000 cells and say so beyond that; `slice` and
  `cell` work at any size.
- `log` lists a store's commits (a store has no branches), `show` gives the values a commit entered, and `history` one cell's values;
  `diff` is not available.
- `check` counts and lists the failing check runs.

Another process may write to the store; each call reads its latest commit. `--read-only` opens the store read-only.

## The tools

| Tool | What it does |
|---|---|
| `describe` | A compact description. No scope: an outline, about 300 tokens for 12 items and 6 checks. `dimensions`, `items` or `checks`: the full list. `item:NAME`, `dimension:NAME`, `check:ID` or `value:ITEM[dim=label,...]`: that object as the op that makes it, to copy and edit. `ops`: the shape of every op `apply` takes. |
| `query` | Read values: a `cell` (value and source), a `slice` (many cells in one call: `items` and/or `coords`, e.g. `coords={"use": "offices"}` for every item with that dim; `sources=True` adds sources), a `table`, `precedents`, `dependents` (`deep=True` follows them all the way), or `evaluate` a formula. |
| `check` | Run the checks; failures first, then the count that passed. |
| `log` | The history: `log`, `show` a commit, `diff` two, or the `history` of one value or item. |
| `apply` | Change the model: a batch of ops committed as one commit, all of them or none. |
| `status` | The repo, branch, head, author, and which flags are on. |

Long results are cut, and say how to narrow them. Library errors come back as tool errors with the library's own message.

### `apply`

Each op is `{kind, key, new}`. `describe(scope="ops")` shows one real example of every kind. The server fills in the
old state itself, so an agent can't state a wrong "before"; an op that does give `old` is refused if it isn't current.
A batch is refused, and nothing is committed, when:

- an op is invalid (the message names which);
- the policy denies one (see below);
- it makes a check fail that passed before. A model that already has failing checks can still be edited, and a check the batch itself adds is never refused (add checks before the values exist if you like; the result lists the ones still failing).

A commit is made as `--author`, on the branch the repo has checked out, and is accepted by that author.

If another process commits to the same repo, the server notices (the log file changed) and reads it again before the next
call.

## Intent and the usage log

The server can record what an agent says it is trying to do, so that its transcripts can be reviewed later to see where
the tools and docs fall short. It is off by default.

```bash
tracemodel-mcp --repo ./model-repo --author agent --intent --log ./usage.jsonl
```

- `--log FILE` appends one JSON line per tool call: time, session, actor, tool, arguments, result size, the error if
  there was one, and whether a write was denied. It is separate from the repo's own log, which stays an audit trail of
  changes, and the server never reads it back.
- `--intent` gives every tool an optional `intent` string, 12 words or fewer, to give on the first call of a task and when
  the goal changes. The server carries the last one forward, so later calls are logged with it too (marked inherited).
  An agent is never refused for leaving it out. It needs `--log`, since that is the only place it is kept.
- Arguments are logged as type and size, for example `str(12)`, so the log can be handed to a review agent without the
  model's data in it. What the agent was doing is kept: the mode of `query` and `log`, the kind of `scope` (not which
  object), and the kind of each op (not its key or values). Errors are logged by their class. `--log-values` keeps
  everything, error messages and the commit message included.
- The log must be outside the repo directory, and a log that can't be written never changes what a tool call returns
  (a note goes to stderr once).

## Who may change what

For now the server is unbound, as an agent works on a local repo: it writes to the branch the repo has checked out, and
its commits are accepted by their author. There is no review step. Every write passes one policy, a function
`(actor, op)` that returns to allow and raises `Denied` to refuse (`tracemodel.mcp.authorize`: the `Authorize` type, and
the built-in `allow_all` and `deny_all`); `build_server(..., authorize=policy)` takes your own. `--read-only` uses
`deny_all` and leaves `apply` out of the tool list. Roles (RBAC, #39) and attribute rules (ABAC, #40), with an ownership
file in the style of CODEOWNERS, will be policies of this kind and nothing else changes.

The policy sees each op as the agent sent it, before it is applied, so it knows what is asked, not everything it
causes: removing an item also clears its values. And the guard on checks (a batch may not make a passing check fail)
looks at failing runs; removing or redefining a check is a change the policy has to decide on.

Until then, point the server at a repo you are happy for the agent to change, or use `--read-only`.

## From Python

For a store, `build_store_server(open_store("models.store", write=True), "retail", "agent")` takes the same options.

```python
import tracemodel as tm
from tracemodel.mcp.server import Options, build_server

server = build_server(tm.Repo.open("model-repo", "agent"), Options(read_only=True), path="model-repo")
server.run("stdio")
```
