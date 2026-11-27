"""Writes: one commit calculated outside the lock, appended under it, and the repair of an index that fell behind.

A commit (the plan's KTD5 and KTD6), in the order it happens:

1. Read the index as of the branch head (no lock): its definition, the cells the commit touches, the edges.
2. Validate the ops through the model's verbs on a private model, then derive the commit's rows with the same
   `IndexBuilder` that builds an index from a log, resumed over the index on disk (`persisted.PersistedState`), so a
   commit written here and a log built from scratch cannot differ. Nothing is shared between calls or threads.
3. Take the writer lock (bounded wait: `StoreBusy`), read the log records past the offset the index covered, and decide.
   Nothing moved, or only other branches did: recompute the record ids (cheap) and append. The branch moved: a conflict
   when the same cell or definition was changed differently, `StaleRef` when the caller named a base that is no longer
   the head, else (no base given and nothing the commit touches changed) go back to 1, up to `retries` times.
4. Append `[*changes, commit, ref]` to the log (fsync'd), then the derived block to the tail (not fsync'd), release the
   lock, and compact if the tail has grown past its limits.

A crash between the log and the tail leaves the index behind; the next writer repairs it from the log before its own
work, calculating outside the lock and taking it only to append the repaired blocks.

A commit may also move other branches (`also`: a rebase moves the branch it lands as well as the one it lands on), and
`Writer.write` appends any other group of records, a ref move (a branch made, dropped or fast-forwarded) or reviews,
by the same protocol: under the lock it reads where the index stands (each branch's head and the last id of the log's
chains), has the caller name the records from that, checks every ref move's `expected` against the heads as they are
(`StaleRef`, nothing written), derives the rows, and appends the log first and the tail second. Such a group changes no
cell, so there is nothing to calculate outside the lock and the whole of it happens inside.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import ops as tm_ops
from ..errors import DefinitionError, TraceModelError
from ..lockfile import DEFAULT_TIMEOUT, WriterLock
from ..log import FORMAT as LOG_FORMAT
from ..log import (
    ROOT,
    Change,
    Commit,
    LogError,
    LogFile,
    Record,
    Ref,
    StaleRef,
    _data,
    _line,
    make_change,
    make_commit,
    make_ref,
)
from ..model import _value_from_data
from ..ops import Op
from ..repo import CommitInfo, Conflict, Conflicted
from ..values import NIL
from . import compact
from . import index as ix
from .events import emit
from .persisted import PersistedState, Tips, read_tips

DEFAULT_RETRIES = 5     # races between a writer's last read of the head and its lock that are retried on their own
MAX_REPAIRS = 8         # turns spent repairing an index that keeps moving under us
_hook: Callable[[str], None] | None = None   # tests set this to act at a step: "calculated", "locked", "log_appended",
#                                              "tail_appended", "repair_calculated"


def _step(name: str) -> None:
    if _hook is not None:
        _hook(name)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# == errors ====================================================================
class CommitConflicted(Conflicted):
    """A commit refused because someone changed a cell or definition it changes, differently, since its base. Names every
    one in `conflicts`; nothing was written."""

    def __init__(self, branch: str, base: str, head: str, conflicts: list[Conflict]):
        LogError.__init__(self, f"commit on {branch!r} from {base[:8] or 'no commit'} conflicts with {head[:8]} at "
                          f"{len(conflicts)} object(s): " + "; ".join(map(str, conflicts)))
        self.branch, self.onto, self.conflicts, self.base, self.head = branch, head, conflicts, base, head


class CommitRetriesExceeded(LogError):
    """The branch kept moving between the commit's calculation and its lock, more often than the retries allow."""


class _Again(Exception):
    """Start the turn over: the index was behind (`repair`), or the branch moved but nothing the commit touches did (`race`)."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


# == what a commit touches =====================================================
@dataclass
class _Targets:
    """What a commit changes (`mine`: target -> its last op) and what it rests on (`aux`: the items and dimensions its
    value ops name), with where to find each one's state in the index."""

    mine: dict[str, Op]
    aux: set[str]
    cells: dict[str, tuple[str, tuple[str, ...]]]   # value target -> (item, labels in the item's dim order)
    defs: dict[str, tuple[str, str]]                # definition target -> (kind, name)

    @property
    def all(self) -> set[str]:
        return {*self.mine, *self.aux}


def _targets(ops: list[Op], dims_of: Mapping[str, list[str]]) -> _Targets:
    mine = {op.target: op for op in ops}
    cells: dict[str, tuple[str, tuple[str, ...]]] = {}
    defs: dict[str, tuple[str, str]] = {}
    aux: set[str] = set()
    for op in ops:
        if op.kind.startswith("value."):
            item, coords = op.key["item"], op.key["coords"]
            dims = dims_of.get(item)
            if dims is not None and all(d in coords for d in dims):
                cells[op.target] = (item, tuple(str(coords[d]) for d in dims))
            aux.add(f"item:{item}")
            defs[f"item:{item}"] = ("item", item)
            for d in dims or ():
                aux.add(f"dimension:{d}")
                defs[f"dimension:{d}"] = ("dimension", d)
        else:
            defs[op.target] = (ix._DEFINITION_KIND[op.kind.split(".")[0]], op.key)
    return _Targets(mine, aux - mine.keys(), cells, defs)


def op_state(op: Op) -> Any:
    """The object `op` leaves, in the shape the index states are in (None: it is gone)."""
    if op.kind == "value.clear":
        return None
    if op.kind == "value.set":
        new = op.new
        return ({**{k: v for k, v in new.items() if k != "source"}, "source": new.get("source")} if "formula" in new
                else {"value": new["value"], "source": new.get("source")})
    return op.new


def _states(p: PersistedState, top: str, t: _Targets) -> dict[str, Any]:
    """The state of every target as of the commit `top`."""
    p.set_lineage(top)
    try:
        cells = p.entry_states(list(t.cells.values()))
        defs = p.definition_states(set(t.defs.values()))
    finally:
        p.set_lineage(ROOT)
    return {**{k: cells.get(c) for k, c in t.cells.items()}, **{k: defs.get(d) for k, d in t.defs.items()}}


def _decide(branch: str, base: str, head: str, explicit: bool, t: _Targets, before: dict[str, Any],
            theirs: dict[str, Any]) -> None:
    """The branch is at `head`, not `base`: raise what that means for a commit that changes `t.mine` (cell by cell, as
    `Repo.rebase` decides), or return when it means nothing so far (no base was given and nothing it touches changed)."""
    conflicts = []
    for target, op in t.mine.items():
        b, o, th = before.get(target), op_state(op), theirs.get(target)
        if not tm_ops.same(b, o) and not tm_ops.same(b, th) and not tm_ops.same(o, th):
            conflicts.append(Conflict(target, b, o, th))
    if conflicts:
        raise CommitConflicted(branch, base, head, conflicts)
    if explicit or any(not tm_ops.same(before.get(k), theirs.get(k)) for k in t.all):
        raise StaleRef(branch, base, head)


# == the plan ==================================================================
@dataclass
class _Plan:
    """A commit worked out against the index: its records and derived rows, with the ids a later offset or head would change."""

    ops: list[Op]
    author: str
    at: str
    message: str
    info: dict[str, Any] | None
    branch: str
    head: str
    start: int                  # the log offset the index covered
    last_change: str            # the chain heads and counters the ids and ordinals were made from
    last_ref: str
    records: list[Record]
    rows: list[dict[str, Any]]
    targets: _Targets
    before: dict[str, Any]      # the targets' states at the head
    also: tuple[tuple[str, str], ...] = ()   # other branches the commit moves, each from the commit it holds


def _unwrap(e: ix.IndexBuildError) -> BaseException:
    """What the builder wrapped: a refusal of the write (a circular formula) is the caller's error, not the index's."""
    return e.__cause__ if isinstance(e.__cause__, TraceModelError) else e


def _private_definition(p: PersistedState, head: str) -> ix._Def:
    p.set_lineage(head)
    try:
        return ix._Def.build({}, *p.definition())
    finally:
        p.set_lineage(ROOT)


def _validate(p: PersistedState, head: str, ops: list[Op]) -> None:
    """Run the ops through the model's verbs on a private model of the definition at the head, with the entered values
    of the cells they name, so each is checked as `Repo` checks it. Raises the verb's error."""
    scratch = _private_definition(p, head).model
    keys = []
    for op in ops:
        if op.kind.startswith("value.") and isinstance(op.key, dict) and op.key.get("item") in scratch.items:
            item = scratch.items[op.key["item"]]
            if isinstance(op.key.get("coords"), dict) and all(d in op.key["coords"] for d in item.dims):
                keys.append((item.name, tuple(str(op.key["coords"][d]) for d in item.dims)))
    p.set_lineage(head)
    try:
        stored = p.entered(keys)
    finally:
        p.set_lineage(ROOT)
    for (name, labels), got in stored.items():
        if got is ix._CLEARED:
            continue
        value = NIL if got[1] is None and got[0] == "v" else _value_from_data(got[1]) if got[0] == "f" else got[1]
        scratch.seed(entered=[(name, dict(zip(scratch.items[name].dims, labels, strict=True)), value)])
    for op in ops:
        try:
            with scratch.transaction():
                tm_ops.apply(scratch, op)
        except TraceModelError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            raise DefinitionError(f"{op!r} is not a change that applies: {type(e).__name__}: {e}") from None


def _derive(p: PersistedState, report: ix.HealthReport, last_id: str, records: list[Record], start: int,
            one_block: bool) -> list[tuple[list[dict[str, Any]], int, str, str]]:
    """The blocks of rows `records` make over the index `p`, which covers the log up to `start`."""
    blocks: list[tuple[list[dict[str, Any]], int, str, str]] = []
    b = ix.IndexBuilder(lambda rows, offset, last, lid: blocks.append((rows, offset, last, lid)), base=p)
    if one_block:
        b.block_commits = b.block_rows = 2 ** 62
    b.resume(start, last_id, report.last_commit, p.counts, p.last, p.heads)
    try:
        b.feed(records, start)
        b.flush()
    except ix.IndexBuildError as e:
        raise _unwrap(e) from None
    return blocks


def _resolve(p: PersistedState, base: str) -> str:
    """A commit from its id or a unique prefix ("" is no commit)."""
    if base == ROOT or base in p.parents:
        return base
    hits = [c for c in p.parents if c.startswith(base)]
    if len(hits) != 1:
        raise LogError(f"{'no' if not hits else 'more than one'} commit matches {base!r}")
    return hits[0]


def _tail_clean(path: Path, valid_seq: int) -> bool:
    """The tail ends exactly where its newest block that holds ends (nothing half-written after it)."""
    size = path.stat().st_size
    if size == 0:
        return True
    if valid_seq == 0:
        return False   # rows, and no block that holds
    with open(path, "rb") as f:
        f.seek(max(0, size - 1024))
        piece = f.read()
    last = piece[:-1].rsplit(b"\n", 1)[-1] if piece.endswith(b"\n") else b""
    if not last.startswith(b'{"t":"marker"'):
        return False
    try:
        return json.loads(last).get("b") == valid_seq
    except ValueError:
        return False


def _truncate_tail(path: Path, valid_seq: int) -> None:
    """Cut what follows the newest block that holds, so the next block starts on a clean line and its checksum covers
    only its own rows. Call it with the writer lock held."""
    if not path.exists() or _tail_clean(path, valid_seq):
        return
    end = pos = 0
    with open(path, "rb") as f:
        for line in f:
            pos += len(line)
            if line.startswith(b'{"t":"marker"') and line.endswith(b"\n"):
                try:
                    if json.loads(line).get("b", valid_seq + 1) <= valid_seq:
                        end = pos
                except ValueError:
                    break
    os.truncate(path, end)


def _remap(rows: list[dict[str, Any]], old_commit: str, new_commit: Commit, new_refs: list[str], commits: int,
           refs: int) -> None:
    """The ids and ordinals of a commit's rows after the log moved under it: its commit and ref ids (in order), and how
    many commits and ref moves came before."""
    moves = iter(new_refs)
    for row in rows:
        if row.get("commit") == old_commit:
            row["commit"] = new_commit.id
            row["ord"] += commits   # a derived row has the ordinal of its commit
        t = row["t"]
        if t == "commit":
            row["ordinal"] += commits
            row["id"], row["last"] = new_commit.id, new_commit.last
        elif t == "ref_move":
            row["ordinal"] += refs
            row["id"], row["target"] = next(moves), new_commit.id


# == the writer ================================================================
class Writer:
    """Writes to one model directory. Holds nothing between calls."""

    def __init__(self, model_dir: Path, timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES,
                 clock: Callable[[], str] = _now):
        self.dir, self.timeout, self.retries, self.clock = Path(model_dir), timeout, retries, clock
        self.log_path, self.lock_path = self.dir / "log.ndjson", self.dir / "lock"

    # -- commit ----------------------------------------------------------------
    def commit(self, ops: list[Op], message: str, *, author: str, branch: str = "main", base: str | None = None,
               info: dict[str, Any] | None = None, also: Iterable[tuple[str, str]] = ()) -> CommitInfo:
        """`also` are other branches the commit moves to itself, each `(name, the commit it holds)`: refused with
        `StaleRef` when one no longer holds it."""
        also = tuple(also)
        if not isinstance(message, str) or not message.strip():
            raise DefinitionError("a commit needs a message: what changed and why")
        if not isinstance(author, str) or not author.strip():
            raise DefinitionError("a commit needs an author: who makes it, e.g. author='oren'")
        if not ops:
            raise LogError("nothing to commit")
        at = self.clock()
        started = time.monotonic()
        races = repairs = 0
        while True:
            try:
                self._repair_if_behind()
                plan = self._plan(ops, message, author, branch, base, info, at, also)
                _step("calculated")
                commit = self._publish(plan, base)
            except _Again as again:
                if again.why == "race":
                    races += 1
                    if races > self.retries:
                        raise CommitRetriesExceeded(
                            f"{branch!r} moved between this commit's calculation and its lock {races} times: "
                            "try again, or name the base you read") from None
                else:
                    repairs += 1
                    if repairs > MAX_REPAIRS:
                        raise ix.IndexBehind("the index kept falling behind the log while it was repaired") from None
                continue
            break
        seconds = time.monotonic() - started
        emit(logging.INFO, "commit", self.dir.name, f"{self.dir.name}: commit {commit.id[:12]} on {branch}, {len(ops)} changes, "
             f"{races + repairs} retries, {seconds:.3f}s", branch=branch, commit=commit.id[:12], changes=len(ops),
             retries=races + repairs, seconds=round(seconds, 4))
        self._compact_after("commit")
        return CommitInfo(commit.id, commit.parent, commit.author, commit.at, commit.message, tuple(ops))

    def _compact_after(self, what: str) -> None:
        """Compact if the tail is over its limits. The write is done, so a failure is a warning and a record, not an error."""
        try:
            compact.maybe_compact(self.dir, timeout=self.timeout)
        except Exception as e:   # noqa: BLE001
            import warnings
            warnings.warn(f"compaction after a {what} failed: {type(e).__name__}: {e}", RuntimeWarning, stacklevel=3)
            emit(logging.WARNING, "compact_failed", self.dir.name,
                 f"{self.dir.name}: compaction after a {what} failed: {type(e).__name__}", error=type(e).__name__)

    def _plan(self, ops: list[Op], message: str, author: str, branch: str, base: str | None,
              info: dict[str, Any] | None, at: str, also: tuple[tuple[str, str], ...] = ()) -> _Plan:
        reader = ix.open_reader(self.dir)
        try:
            report = reader.report
            if report.state is ix.Health.Behind:
                raise _Again("repair")
            report.require_current()
            p = PersistedState(reader)
            head = p.heads.get(branch, ROOT)
            if head == ROOT and branch != "main":
                raise LogError(f"no branch {branch!r}; branches: {', '.join(sorted(h for h in p.heads if p.heads[h])) or 'none'}")
            for name, held in also:
                if p.heads.get(name, ROOT) != held:
                    raise StaleRef(name, held, p.heads.get(name, ROOT))
            _validate(p, head, ops)
            p.set_lineage(head)
            dims_of = {i["name"]: i["dims"] for i in p.definition()[0]["items"]}
            p.set_lineage(ROOT)
            targets = _targets(ops, dims_of)
            from_commit = head if base is None else _resolve(p, base)
            before = _states(p, from_commit, targets)
            if from_commit != head:   # the caller read an older head: a conflict or a stale ref, never a retry
                if from_commit != ROOT and from_commit not in p.chain(head):
                    raise StaleRef(branch, from_commit, head)
                _decide(branch, from_commit, head, True, targets, before, _states(p, head, targets))
            newer, end = LogFile(self.log_path, self.lock_path).read_from(report.covered)
            if newer:   # a writer finished between the index we read and the log: read both again
                raise _Again("race")
            last_id = ix._last_line_id(self.log_path, report.covered) or ""
            records, previous = [], p.last["change"]
            for op in ops:
                records.append(make_change(previous, op))
                previous = records[-1].id
            commit = make_commit(head, author, at, message.strip(), len(records), previous, info)
            refs = [make_ref(p.last["ref"], branch, head, commit.id, author, at, "commit")]
            for name, held in also:
                refs.append(make_ref(refs[-1].id, name, held, commit.id, author, at, f"rebased onto {branch}"))
            records += [commit, *refs]
            (block,) = _derive(p, report, last_id, records, end, one_block=True)
            return _Plan(ops, author, at, message.strip(), info, branch, head, end, p.last["change"], p.last["ref"],
                         records, block[0], targets, before, also)
        finally:
            reader.close()

    def _publish(self, plan: _Plan, base: str | None) -> Commit:
        """Under the writer lock: check nothing the commit rests on moved, append it to the log and its block to the tail."""
        with WriterLock(self.lock_path, self.timeout) as lock:
            _step("locked")
            log = LogFile(self.log_path, self.lock_path, self.timeout)
            more, end = log.read_from(plan.start)
            m = ix.read_manifest(self.dir)
            _, tails = ix.manifest_paths(self.dir, m)
            scan = ix.scan_tails(tails)
            report = ix._health(self.dir, m, scan)
            if report.state is ix.Health.Behind:
                raise _Again("repair")
            report.require_current()
            records = plan.records
            rows = plan.rows
            if more:
                records, rows = self._moved(plan, more, base)
            commit = next(r for r in records if isinstance(r, Commit))
            self._append(lock, log, m, scan, end, records, rows, commit.id)
            return commit

    def _append(self, lock: WriterLock, log: LogFile, m: ix.Manifest, scan: ix.TailScan, end: int, records: list[Record],
                rows: list[dict[str, Any]], last_commit: str) -> None:
        """With the lock held: the records to the log (fsync'd), then their block to the tail. `end` is where the log's
        last whole record ends; `rows` are the derived rows, and a commit's say where its changes start."""
        offset = end + (len(_line({"kind": "header", "format": LOG_FORMAT})) if end == 0 else 0)
        rows = [{**r, "log_off": offset} if r.get("t") == "commit" else r for r in rows]   # where its changes start now
        offset += sum(len(_line(_data(r))) for r in records)
        size = self.log_path.stat().st_size if self.log_path.exists() else 0
        if size != end:   # a crash left a cut-short line or changes with no commit: no writer is mid-write, drop them
            with open(self.log_path, "r+b") as f:
                f.truncate(end)
        log._size = end
        log.append(records, held=lock)
        _step("log_appended")
        tail = ix.index_dir(self.dir) / m.tails[-1]
        valid = max(scan.valid_seq, m.last_seq)
        _truncate_tail(tail, scan.valid_seq)
        with ix.TailWriter(tail, valid) as writer:
            writer.append_block(rows, offset, last_commit, records[-1].id)
        _step("tail_appended")

    # -- other records ----------------------------------------------------------
    def write(self, build: Callable[[Tips], list[Record]]) -> list[Record]:
        """Append the records `build(tips)` names, any group of ref moves and reviews, by the commit protocol.

        `build` is called with the lock held and the index current, with where the index stands (`Tips`: each branch's
        head, the counts, the last id of the change, ref and review chains), so every id is made from the log as it is
        now. It may raise to refuse, and nothing is written. Each ref move's `expected` is then checked against the
        heads as the records before it leave them (`StaleRef`): what `Repo._append` checks. Returns the records."""
        repairs = 0
        started = time.monotonic()
        while True:
            try:
                self._repair_if_behind()
                records = self._publish_records(build)
            except _Again:
                repairs += 1
                if repairs > MAX_REPAIRS:
                    raise ix.IndexBehind("the index kept falling behind the log while it was repaired") from None
                continue
            break
        seconds = time.monotonic() - started
        emit(logging.INFO, "write", self.dir.name, f"{self.dir.name}: {len(records)} records, {repairs} retries, {seconds:.3f}s",
             records=len(records), retries=repairs, seconds=round(seconds, 4))
        self._compact_after("write")
        return records

    def _publish_records(self, build: Callable[[Tips], list[Record]]) -> list[Record]:
        with WriterLock(self.lock_path, self.timeout) as lock:
            _step("locked")
            log = LogFile(self.log_path, self.lock_path, self.timeout)
            m = ix.read_manifest(self.dir)
            _, tails = ix.manifest_paths(self.dir, m)
            scan = ix.scan_tails(tails)
            report = ix._health(self.dir, m, scan)
            if report.state is ix.Health.Behind:
                raise _Again("repair")
            report.require_current()
            _, end = log.read_from(report.covered)
            reader = ix.open_reader(self.dir)
            try:
                tips = read_tips(reader.con)
            finally:
                reader.close()
            records = build(tips)
            heads = dict(tips.heads)
            for r in records:
                if isinstance(r, Ref):
                    actual = heads.get(r.name, ROOT)
                    if actual != r.expected:
                        raise StaleRef(r.name, r.expected, actual)
                    heads[r.name] = r.target
            last_id = ix._last_line_id(self.log_path, report.covered) or ""
            blocks: list[tuple[list[dict[str, Any]], int, str, str]] = []
            b = ix.IndexBuilder(lambda rows, offset, last, lid: blocks.append((rows, offset, last, lid)))
            b.block_commits = b.block_rows = 2 ** 62
            b.resume(end, last_id, report.last_commit, tips.counts, tips.last, tips.heads)
            try:
                b.feed(records, end)
                b.flush()
            except ix.IndexBuildError as e:
                raise _unwrap(e) from None
            (block,) = blocks
            self._append(lock, log, m, scan, end, records, block[0], report.last_commit)
            return records

    def _moved(self, plan: _Plan, more: list[Record], base: str | None) -> tuple[list[Record], list[dict[str, Any]]]:
        """The log moved while the commit was calculated. Decide what that means for it; when it means nothing, the same
        commit with the ids and ordinals the log has now."""
        branch, t = plan.branch, plan.targets
        head = plan.head
        pending: list[Change] = []
        ops_of: dict[str, list[Op]] = {}
        parent_of: dict[str, str] = {}
        for r in more:
            if isinstance(r, Change):
                pending.append(r)
            elif isinstance(r, Commit):
                ids = [c.id for c in pending]
                end = ids.index(r.last) + 1
                ops_of[r.id], parent_of[r.id] = [c.op for c in pending[end - r.count:end]], r.parent
                pending = pending[:end - r.count] + pending[end:]
            elif isinstance(r, Ref):
                if r.name == branch:
                    head = r.target
                else:
                    for name, held in plan.also:
                        if r.name == name:
                            raise StaleRef(name, held, r.target)
        if head != plan.head:
            chain, c = [], head
            while c != plan.head:
                if c not in parent_of:
                    raise StaleRef(branch, plan.head, head)
                chain.append(c)
                c = parent_of[c]
            theirs = dict(plan.before)
            for commit in reversed(chain):
                for op in ops_of[commit]:
                    if op.target in t.all:
                        theirs[op.target] = op_state(op)
            _decide(branch, plan.head, head, base is not None, t, plan.before, theirs)
            raise _Again("race")
        # other branches (or reviews) moved: the same commit, named after what is in the log now
        last_change = next((r.id for r in reversed(more) if isinstance(r, Change)), plan.last_change)
        last_ref = next((r.id for r in reversed(more) if isinstance(r, Ref)), plan.last_ref)
        records: list[Record] = []
        previous = last_change
        for op in plan.ops:
            records.append(make_change(previous, op))
            previous = records[-1].id
        commit = make_commit(head, plan.author, plan.at, plan.message, len(records), previous, plan.info)
        refs = [make_ref(last_ref, branch, head, commit.id, plan.author, plan.at, "commit")]
        for name, held in plan.also:
            refs.append(make_ref(refs[-1].id, name, held, commit.id, plan.author, plan.at, f"rebased onto {branch}"))
        records += [commit, *refs]
        old = next(r for r in plan.records if isinstance(r, Commit))
        rows = [dict(row) for row in plan.rows]
        _remap(rows, old.id, commit, [r.id for r in refs], sum(isinstance(r, Commit) for r in more),
               sum(isinstance(r, Ref) for r in more))
        return records, rows

    # -- repair ----------------------------------------------------------------
    def _repair_if_behind(self) -> None:
        """If the index is behind the log, bring it up to date as a step of its own (the plan's KTD5)."""
        report = ix.check_health(self.dir)
        if report.state is not ix.Health.Behind:
            report.require_current()
            return
        with WriterLock(self.lock_path, self.timeout):   # a writer mid-commit holds the lock: wait for it, then look again
            report = ix.check_health(self.dir)
        if report.state is ix.Health.Behind:
            self.repair()

    def repair(self) -> bool:
        """Derive what the log holds past the index's last complete block, outside the lock, and append it under the
        lock. Returns whether the index was behind. A log or tail that can't be continued is rebuilt instead."""
        was_behind = rebuilt = False
        started = time.monotonic()
        for _ in range(MAX_REPAIRS):
            report = ix.check_health(self.dir)
            if report.state is not ix.Health.Behind:
                report.require_current()
                if was_behind:
                    seconds = time.monotonic() - started
                    emit(logging.WARNING, "repair", self.dir.name, f"{self.dir.name}: repaired an index that was behind "
                         f"the log ({'rebuilt' if rebuilt else 'continued'}, {seconds:.3f}s)", rebuilt=rebuilt,
                         seconds=round(seconds, 4))
                return was_behind
            was_behind = True
            m = ix.read_manifest(self.dir)
            _, tails = ix.manifest_paths(self.dir, m)
            scan = ix.scan_tails(tails)
            expect = scan.marker["last_id"] if scan.marker else m.last_id or None
            size = self.log_path.stat().st_size if self.log_path.exists() else 0
            if (scan.damaged or size < report.covered or m.offset > report.covered
                    or (report.covered and ix._last_line_id(self.log_path, report.covered) != expect)):
                ix.build_index(self.dir, timeout=self.timeout)   # not a log this index can be continued from
                rebuilt = True
                continue
            from . import load  # a load that was appended and not published is derived again a chunk at a time
            if load.repair(self):
                continue
            log = LogFile(self.log_path, self.lock_path, self.timeout)
            records, end = log.read_from(report.covered)
            reader = ix.open_reader(self.dir)
            try:
                p = PersistedState(reader)
                blocks = _derive(p, report, ix._last_line_id(self.log_path, report.covered) or "", records,
                                 report.covered, one_block=False)
            finally:
                reader.close()
            _step("repair_calculated")
            with WriterLock(self.lock_path, self.timeout):
                m2 = ix.read_manifest(self.dir)
                _, tails2 = ix.manifest_paths(self.dir, m2)
                scan2 = ix.scan_tails(tails2)
                _, end2 = log.read_from(report.covered)
                if scan2.valid_seq != scan.valid_seq or end2 != end or m2.tails != m.tails:
                    continue   # someone else repaired or wrote meanwhile: look again
                tail = ix.index_dir(self.dir) / m2.tails[-1]
                _truncate_tail(tail, scan2.valid_seq)
                with ix.TailWriter(tail, max(scan2.valid_seq, m2.last_seq)) as writer:
                    for rows, offset, last, last_id in blocks:
                        writer.append_block(rows, offset, last, last_id)
        raise ix.IndexBehind("the index kept falling behind the log while it was repaired")


# == creating a model ==========================================================
def create(model_dir: str | Path, timeout: float = DEFAULT_TIMEOUT) -> None:
    """A new, empty model: its directory (owner only), a log (owner only) holding only its header, and an index that covers nothing."""
    model_dir = Path(model_dir)
    model_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    model_dir.chmod(0o700)   # whatever the umask said
    os.close(os.open(model_dir / "log.ndjson", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
    LogFile(model_dir / "log.ndjson", model_dir / "lock", timeout).append([])
    ix.build_index(model_dir, timeout=timeout)


def as_ops(ops: Iterable[Op | Mapping[str, Any]]) -> list[Op]:
    """Ops as `Op`s: each is one already, or the plain data an op is written as in the log."""
    out = []
    for op in ops:
        if isinstance(op, Op):
            out.append(op)
        elif isinstance(op, Mapping):
            try:
                out.append(Op.from_data(dict(op)))
            except (KeyError, ValueError) as e:
                raise DefinitionError(f"not an op: {op!r} ({e})") from None
        else:
            raise DefinitionError(f"not an op: {op!r}")
    return out


__all__ = ["DEFAULT_RETRIES", "CommitConflicted", "CommitRetriesExceeded", "Writer", "as_ops", "create", "op_state"]
