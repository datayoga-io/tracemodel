"""StoreRepo, the write half of the repo API, against the library `Repo` as the oracle (plan unit U9, KTD11).

The same random sequence of edits, commits, branches, checkouts, rebases (with and without conflicts), reviews, approvals
and dropped branches is run on a `tm.Repo` and on a `StoreRepo`, side by side, with a clock that does not move inside a
step and the same authors, so that the commit hashes can agree. After every step the two must agree on every branch head,
on `log()` (ids included), on pending ops, on conflicts, on the review state (`review`, `unreviewed`, `approved_by`) and on
what a call gives or raises (the type and the message of the error). At the end the store's log file must be byte for byte
the oracle's, open as a `Repo`, and its index must equal a fresh build of that log.
"""

import itertools
import random
import shutil
import threading
import zlib
from pathlib import Path
from typing import ClassVar

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_commit import all_rows, fresh_rows
from test_store_index import SS, TS, a_model

import tracemodel as tm
from tracemodel import review as rv
from tracemodel.errors import TraceModelError
from tracemodel.log import LogError, StaleRef
from tracemodel.repo import Conflicted
from tracemodel.store import commit as cm
from tracemodel.store.index import Health
from tracemodel.store.log_store import LogStore

NAME = "m"
SEEDS = range(6)
STEPS = 55


class Clock:
    """A time that moves only when the test says so: every record of one step has the same time, in both repos."""

    def __init__(self) -> None:
        self.step = 0

    def __call__(self) -> str:
        return f"2026-03-01T{self.step // 3600:02d}:{self.step // 60 % 60:02d}:{self.step % 60:02d}+00:00"


def outcome(fn, *args, **kwargs):
    """What a call gives, or the type and message of what it raises: the two repos must agree on either."""
    try:
        return "ok", fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        return "error", type(e).__name__, str(e)


def shown(result):
    """An outcome in a form two repos can be compared in: reports and commits have no equality of their own."""
    if result[0] == "error":
        return result
    value = result[1]
    if isinstance(value, rv.Report):
        return ("report", value.items, sorted((c.target, c.change, repr(c.before), repr(c.after), tuple(sorted(c.because)))
                                              for c in value.calculated))
    if isinstance(value, (tm.repo.Rebased, tm.repo.Approved)):
        return ("landed", type(value).__name__, tuple(getattr(value, f) for f in value.__dataclass_fields__))
    return result


# == the two repos, side by side ===================================================================
class Pair:
    """A `Repo` and a `StoreRepo` of the same model, for three authors who each work on their own checkout."""

    AUTHORS: ClassVar[dict[str, bool]] = {"ann": True, "bot": False, "rev": True}   # author -> self_approve

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.clock = Clock()
        self.oracle_dir = tmp_path / "oracle"
        oracle = tm.Repo.open(self.oracle_dir, author="ann", clock=self.clock)
        self.store = LogStore(tmp_path / "root", clock=self.clock)
        self.store.create(NAME)
        store = self.store.repo(NAME, author="ann")
        self.actors = {"ann": (oracle, store)}
        for name, approve in self.AUTHORS.items():
            if name != "ann":
                self.actors[name] = (oracle.as_author(name, self_approve=approve), store.as_author(name, self_approve=approve))

    @property
    def model_dir(self) -> Path:
        return self.tmp_path / "root" / NAME

    def both(self, actor: str, fn, *args, **kwargs):
        """Run `fn(repo, *args)` on the oracle and on the store, and say they did the same."""
        o, s = self.actors[actor]
        want, got = outcome(fn, o, *args, **kwargs), outcome(fn, s, *args, **kwargs)
        assert shown(got) == shown(want), (actor, fn)
        return want

    # -- what must agree ---------------------------------------------------------------
    def agree(self, label: str) -> None:
        o, s = self.actors["ann"]
        names = sorted(set(o._log._moves) | set(s._query.ref_heads()))
        for n in names:
            assert s.head_of(n) == o.head_of(n), (label, n)
        assert s.branches() == o.branches(), label
        for n in o.branches():
            assert s.log(n) == o.log(n), (label, n)
            assert s.branch_point(n, "main") == o.branch_point(n, "main"), (label, n)
        for actor, (ro, rs) in self.actors.items():
            assert rs.branch == ro.branch and rs.status() == ro.status(), (label, actor)
        for n in o.branches():
            if n == "main":
                continue
            assert shown(outcome(s.conflicts, n)) == shown(outcome(o.conflicts, n)), (label, "conflicts", n)
            assert shown(outcome(s.review, n)) == shown(outcome(o.review, n)), (label, "review", n)
            assert outcome(s.unreviewed, n) == outcome(o.unreviewed, n), (label, "unreviewed", n)
        for item, t, sub, b in itertools.product(("x", "y"), TS, SS, o.branches()):
            if zlib.crc32(repr((label, item, t, sub, b)).encode()) % 7 == 0:   # a seventh of the cells at each step: they all get asked in a run
                assert (outcome(s.approved_by, item, b, t=t, s=sub)
                        == outcome(o.approved_by, item, b, t=t, s=sub)), (label, "approved_by", b, item, t, sub)

    def reads(self, rng: random.Random, label: str) -> None:
        """A few cells of every checked-out model, read the same: stored values, pending ones, and dependents of both."""
        for actor, (ro, rs) in self.actors.items():
            if not ro.head and not ro._model:
                continue
            for _ in range(5):
                item = rng.choice(["x", "y", "f", "inv"])
                at = {"t": rng.choice(TS), "s": rng.choice(SS)}
                assert (outcome(rs.model.get, item, **at) == outcome(ro.model.get, item, **at)), (label, actor, item, at)
            at = {"t": rng.choice(TS)}
            assert outcome(rs.model.get, "h", **at) == outcome(ro.model.get, "h", **at), (label, actor, "h", at)

    def finish(self) -> None:
        """The log is byte for byte the oracle's, opens as a `Repo`, and the index is what a fresh build makes of it."""
        assert (self.model_dir / "log.ndjson").read_bytes() == (self.oracle_dir / "log.ndjson").read_bytes()
        opened = tm.Repo.open(self.model_dir, author="check")
        assert opened.head_of("main") == self.actors["ann"][0].head_of("main")
        assert self.store.health(NAME).state is Health.Current
        assert all_rows(self.model_dir) == fresh_rows(self.model_dir, self.tmp_path)


# == the random history ============================================================================
def edit(m: tm.Model, kind: str, a: dict) -> None:
    at = {"t": a["t"], "s": a["s"]}
    if kind == "set":
        m.set_value(a["item"], at, a["value"], {"d": a["src"]})
    elif kind == "nil":
        m.set_value(a["item"], at, tm.NIL, {"d": "nil"})
    elif kind == "clear":
        m.clear_value(a["item"], at)
    elif kind == "override":
        m.set_value("f", at, a["value"], {"d": "override"})
    elif kind == "cellformula":
        m.set_value("f", at, tm.Formula(f'lambda x: x["x"] * {a["k"]}'), {"d": "cell formula"})
    elif kind == "add_g":
        m.add_item("g", ("t", "s"), formula='lambda x: x["f"] * 2')
    elif kind == "formula_g":
        m.set_formula("g", f'lambda x: x["f"] + {a["k"]}')
    elif kind == "remove_g":
        m.remove_item("g")
    elif kind == "add_q4":
        m.add_coords("t", ["Q4"])
    elif kind == "remove_q4":
        m.remove_coords("t", ["Q4"])
    elif kind == "check":
        if "inv_small" in m.checks:
            m.remove_check("inv_small")
        else:
            m.add_check("inv_small", 'lambda x: x["inv"] < 0.9', coords={"t": "Q1", "s": "A"})
    else:
        raise AssertionError(kind)


EDITS = ["set"] * 14 + ["nil", "clear", "clear", "override", "cellformula", "add_g", "formula_g", "remove_g", "add_q4",
                        "remove_q4", "check"]


def step(pair: Pair, rng: random.Random, i: int) -> None:
    """One step by one author: ann edits and commits on main, bot works on branches, rev reviews, rebases and approves."""
    pair.clock.step = i
    actor = rng.choice(["ann", "ann", "bot", "bot", "bot", "rev", "rev"])
    o, _ = pair.actors[actor]
    branches = o.branches() or ["main"]
    others = [b for b in branches if b != "main"]
    pending = bool(o.status())
    roll = rng.random()

    def edits() -> None:
        for _ in range(rng.choice([1, 2, 3])):
            kind = rng.choice(EDITS)
            a = {"item": rng.choice(["x", "y"]), "t": rng.choice(TS + ["Q4"] * (kind in ("set", "nil"))), "s": rng.choice(SS),
                 "value": rng.choice([0, 1, 3, 7, 40, 90]), "k": rng.choice([3, 10]), "src": f"s{i}"}
            pair.both(actor, lambda r, kind=kind, a=a: edit(r.model, kind, a))

    def commit() -> None:
        pair.both(actor, lambda r: r.commit(rng_message(i, actor)))

    if actor == "ann":
        if pending:
            commit() if roll < 0.7 else pair.both(actor, lambda r: r.discard())
        elif o.branch != "main":
            pair.both(actor, lambda r: r.checkout("main"))
        elif roll < 0.85:
            edits()
        else:
            pair.both(actor, lambda r: r.discard())
    elif actor == "bot":
        if pending:
            commit() if roll < 0.6 else edits() if roll < 0.9 else pair.both(actor, lambda r: r.discard())
        elif roll < 0.25 or o.branch == "main":
            name = rng.choice(["alt", "feat", "fix", " bad", "alt", "feat"])
            frm = rng.choice([None, None, "main", *others[:1], o.head or "nowhere"])
            pair.both(actor, lambda r: r.new_branch(name, frm))
            target = rng.choice([name, name, *branches])
            pair.both(actor, lambda r: r.checkout(target))
        elif roll < 0.8:
            edits()
        else:
            target = rng.choice(branches + ["ghost"])
            pair.both(actor, lambda r: r.checkout(target))
    elif pending:
        pair.both(actor, lambda r: r.discard())
    elif others and roll < 0.30:
        b = rng.choice(others)
        onto = rng.choice(["main", "main", rng.choice(branches)])
        check, message = rng.random() < 0.4, rng.choice([None, "landing"])
        pair.both(actor, lambda r: r.rebase(b, onto, check=check, message=message))
    elif others and roll < 0.92:
        b = rng.choice(others)
        scopes = review_scopes(o, b, rng)
        which = rng.choice(["accept", "accept", "reject", "comment", "approve", "approve", "land", "land", "land"])
        note, by, check = rng.choice(["", "ok", "no", " "]), rng.choice([None, None, "rev", "ann"]), rng.random() < 0.5
        if which == "comment":
            pair.both(actor, lambda r: r.comment(b, scopes[0], note))
        elif which == "approve":
            pair.both(actor, lambda r: r.approve(b, check=check))
        elif which == "land":   # accepted whole, then landed
            pair.both(actor, lambda r: r.accept(b, rv.ALL, by="rev"))
            pair.both(actor, lambda r: r.approve(b, check=check))
        else:
            pair.both(actor, lambda r: getattr(r, which)(b, *scopes, by=by, note=note))
    elif others:
        victim = rng.choice(others + ["ghost"])
        pair.both(actor, lambda r: r.drop_branch(victim))
    else:
        target = rng.choice(branches + ["ghost"])
        pair.both(actor, lambda r: r.checkout(target))


def rng_message(i: int, actor: str) -> str:
    return f"step {i} by {actor}"


def review_scopes(repo: tm.Repo, branch: str, rng: random.Random) -> list[str]:
    try:
        items = repo.review(branch).items
    except TraceModelError:
        items = []
    pool = [i.target for i in items] + [rv.ALL, rv.slice(t="Q1"), rv.item("x"), rv.item("f"), rv.dimension("t"),
                                       rv.commit(repo.log(branch)[0].id[:6]) if repo.head_of(branch) else rv.ALL,
                                       "value:nothing[at=all]"]
    return rng.sample(pool, k=rng.choice([1, 1, 2]))


def start(pair: Pair) -> None:
    pair.clock.step = 0

    def define(r):
        a_model(r.model)
        for t in TS:
            for s in SS:
                r.model.set_value("x", {"t": t, "s": s}, 2 + len(t) + len(s), {"d": "load"})
                r.model.set_value("y", {"t": t, "s": s}, 5, {"d": "load"})
        return r.commit("define")

    pair.both("ann", define)
    pair.agree("start")


@pytest.mark.parametrize("seed", SEEDS)
def test_random_histories_agree_with_the_oracle(tmp_path, seed):
    pair = Pair(tmp_path)
    start(pair)
    rng = random.Random(seed)
    for i in range(1, STEPS + 1):
        step(pair, rng, i)
        pair.reads(rng, f"seed {seed} step {i}")
        pair.agree(f"seed {seed} step {i}")
    o, _ = pair.actors["ann"]
    assert len(o.branches()) >= 1
    pair.finish()


# == the safety properties, and the call patterns of the studio and the MCP server =====================
def seeded(tmp_path: Path, **kw):
    """A store with a defined, loaded model and one author's repo on it."""
    store = LogStore(tmp_path / "root", **kw)
    store.create(NAME)
    repo = store.repo(NAME, author="ann")
    a_model(repo.model)
    for t, s in itertools.product(TS, SS):
        repo.model.set_value("x", {"t": t, "s": s}, 3, {"d": "load"})
        repo.model.set_value("y", {"t": t, "s": s}, 4)
    repo.commit("define")
    return store, repo


def log_bytes(tmp_path: Path) -> bytes:
    return (tmp_path / "root" / NAME / "log.ndjson").read_bytes()


def test_the_studio_and_mcp_call_patterns_work_end_to_end(tmp_path):
    store, ann = seeded(tmp_path)
    main = ann.head
    m = ann.model
    m.set_value("x", {"t": "Q1", "s": "A"}, 30, {"doc": "memo"})
    assert [op.kind for op in ann.status()] == ["value.set"] and ann.status()[0].old == {"value": 3, "source": {"d": "load"}}
    assert m.get("f", t="Q1", s="A") == 34
    info = ann.commit("raise a cell")
    assert (ann.head, info.parent, info.author) == (info.id, main, "ann") and ann.status() == []
    assert ann.show(info.id).ops == info.ops and ann.approved_by("x", t="Q1", s="A") == "ann"   # a person approves their own
    assert store.repo(NAME, author="x").show(info.id[:8]).message == "raise a cell"

    bot = ann.as_author("bot", self_approve=False)   # an agent proposes on a branch
    assert bot.new_branch("proposal") == ann.head and bot.branches() == ["main", "proposal"]
    bot.checkout("proposal")
    bot.model.set_value("x", {"t": "Q2", "s": "A"}, 31, {"doc": "agent"})
    bot.model.set_value("y", {"t": "Q2", "s": "A"}, 9)
    bot_commit = bot.commit("agent proposal")
    assert bot.head_of("proposal") == bot_commit.id and bot.head_of("main") == info.id
    assert ann.review("proposal").undecided() and len(ann.unreviewed("proposal")) == 2
    assert bot.approved_by("x", "proposal", t="Q2", s="A") is None   # nobody has ruled yet

    rev = ann.as_author("rev")
    with pytest.raises(LogError, match="made those changes"):
        bot.accept("proposal", rv.ALL)   # nobody rules on their own change
    rev.accept("proposal", rv.cell("x", t="Q2", s="A"), note="sourced")
    rev.comment("proposal", rv.cell("y", t="Q2", s="A"), "where from?")
    report = rev.review("proposal")
    accepted = report[rv.cell("x", t="Q2", s="A")]
    assert accepted.decision == "accepted" and accepted.by == "rev" and accepted.note == "sourced"
    assert report[rv.cell("y", t="Q2", s="A")].comments == ("rev: where from?",)
    assert rev.unreviewed("proposal") == [rv.cell("y", t="Q2", s="A")]
    landed = rev.approve("proposal")
    assert landed.landed == (rv.cell("x", t="Q2", s="A"),) and landed.left == (rv.cell("y", t="Q2", s="A"),)
    assert rev.head_of("main") == landed.commit.id and rev.approved_by("x", t="Q2", s="A") == "rev"
    assert ann.model.get("x", t="Q2", s="A") == 31   # the checked-out model follows the branch that moved
    assert ann.at("main").get("f", t="Q2", s="A") == 31 + 4
    ann.drop_branch("proposal")
    assert ann.branches() == ["main"]
    assert (tmp_path / "root" / NAME / "lock").exists()
    opened = tm.Repo.open(tmp_path / "root" / NAME, author="check")
    assert opened.head == ann.head and opened.log() == ann.log()


def test_self_approve_is_a_flag_of_the_author_as_in_repo(tmp_path):
    store, ann = seeded(tmp_path)
    bot = ann.as_author("bot", self_approve=False)
    bot.model.set_value("x", {"t": "Q1", "s": "A"}, 1)
    bot_info = bot.commit("by an agent")
    ann.model.set_value("x", {"t": "Q1", "s": "B"}, 1)
    ann_info = ann.commit("by a person")
    assert store._q(NAME).commit_rows([ann_info.id])[ann_info.id].info == {"approved": True}
    assert store._q(NAME).commit_rows([bot_info.id])[bot_info.id].info == {}
    assert ann.approved_by("x", t="Q1", s="A") is None and ann.approved_by("x", t="Q1", s="B") == "ann"


def test_committing_from_a_stale_head_is_refused_and_writes_nothing(tmp_path):
    store, ann = seeded(tmp_path)
    other = store.repo(NAME, author="bot")
    mine = ann.model
    mine.set_value("x", {"t": "Q1", "s": "A"}, 1)
    other.model.set_value("x", {"t": "Q3", "s": "B"}, 2)
    other.commit("first")
    before = log_bytes(tmp_path)
    with pytest.raises(StaleRef, match="points at"):
        ann.commit("second")
    assert log_bytes(tmp_path) == before and ann.status() and ann.head == other.head
    ann.discard()
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 1)
    ann.commit("second, from the new head")
    assert [c.message for c in ann.log()][:2] == ["second, from the new head", "first"]


def test_a_rebase_with_conflicting_ops_raises_conflicted_and_writes_nothing(tmp_path):
    store, ann = seeded(tmp_path)
    ann.new_branch("alt")
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 100)
    ann.commit("main says 100")
    ann.checkout("alt")
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 200)
    ann.model.set_value("y", {"t": "Q2", "s": "A"}, 7)
    ann.commit("alt says 200")
    before, oracle = log_bytes(tmp_path), tm.Repo.open(tmp_path / "root" / NAME, author="o")
    with pytest.raises(Conflicted) as e:
        ann.rebase("alt", "main")
    with pytest.raises(Conflicted) as want:
        oracle.rebase("alt", "main")
    assert str(e.value) == str(want.value) and [c.target for c in e.value.conflicts] == ["value:x[t=Q1, s=A]"]
    assert log_bytes(tmp_path) == before and store.health(NAME).state is Health.Current
    with pytest.raises(Conflicted):
        ann.approve("alt", "main") if ann.accept("alt", rv.ALL, by="rev") is None else None
    assert log_bytes(tmp_path).count(b'"kind":"review"') == 1   # the accept; the refused approve wrote nothing more
    assert ann.status() == []   # still usable
    with pytest.raises(LogError, match="itself"):
        ann.rebase("alt", "alt")


def test_a_rebase_lands_the_branch_on_a_moved_main_in_one_commit_and_moves_both(tmp_path):
    _store, ann = seeded(tmp_path)
    ann.new_branch("alt")
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 100)
    ann.commit("main moves")
    ann.checkout("alt")
    ann.model.set_value("y", {"t": "Q2", "s": "A"}, 7)
    ann.commit("alt work")
    (tmp_path / "copy").mkdir()
    shutil.copy(tmp_path / "root" / NAME / "log.ndjson", tmp_path / "copy" / "log.ndjson")
    want = tm.Repo.open(tmp_path / "copy", author="ann").rebase("alt", "main")   # on a copy: it writes at its own time
    got = ann.rebase("alt", "main")
    assert got.fast_forward is False and got.ops == want.ops and got.head == ann.head_of("alt") == ann.head_of("main")
    assert ann.log("main")[0].message == "rebase alt onto main" and ann.at("main").get("f", t="Q2", s="A") == 3 + 7
    assert len(ann.log("main")) == len(tm.Repo.open(tmp_path / "copy", author="o").log("main"))
    fast = ann.rebase("alt", "main")   # nothing left to carry
    assert fast.fast_forward and fast.head == got.head


def test_two_repos_on_one_model_behave_like_two_repo_objects(tmp_path):
    _store, first = seeded(tmp_path)
    second = LogStore(tmp_path / "root").repo(NAME, author="bot")   # a second process's view of the same model
    first.model.set_value("x", {"t": "Q1", "s": "A"}, 1)
    second.model.set_value("x", {"t": "Q1", "s": "B"}, 2)
    first.commit("one")
    with pytest.raises(StaleRef):
        second.commit("two")
    assert second.status() and second.head == first.head   # and it can read what the first wrote
    second.discard()
    second.model.set_value("x", {"t": "Q1", "s": "B"}, 2)
    second.commit("two, again")
    assert first.head_of("main") == second.head and [c.message for c in first.log()][:2] == ["two, again", "one"]
    assert first.model.get("x", t="Q1", s="B") == 2   # the first repo's model follows the branch once it has nothing pending


def test_the_store_takes_the_lock_repo_takes(tmp_path):
    from tracemodel.lockfile import StoreBusy, WriterLock

    _store, ann = seeded(tmp_path, timeout=0.2)
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 1)
    with WriterLock(tmp_path / "root" / NAME / "lock"):   # the file `Repo.open` locks
        with pytest.raises(StoreBusy):
            ann.commit("blocked")
        with pytest.raises(StoreBusy):
            ann.new_branch("blocked")
    assert ann.status() and ann.head == ann.head_of("main")
    ann.commit("free again")


class Crash(BaseException):
    """A process dying between the log and the tail."""


def alt_branch(ann, rev=None):
    """A branch `alt` one commit ahead of main, and ann back on main."""
    ann.new_branch("alt")
    ann.checkout("alt")
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 11)
    ann.commit("on alt")
    ann.checkout("main")


def main_moves(ann, rev=None):
    alt_branch(ann)
    ann.model.set_value("y", {"t": "Q3", "s": "B"}, 44)
    ann.commit("main moves")


CASES = {   # what each writes after its setup: a branch, a drop, a review, a fast-forward, a commit that moves two branches
    "a branch": (lambda ann, rev: None, lambda ann, rev: ann.new_branch("alt")),
    "a drop": (lambda ann, rev: ann.new_branch("alt"), lambda ann, rev: ann.drop_branch("alt")),
    "a review": (alt_branch, lambda ann, rev: rev.accept("alt", rv.ALL)),
    "a fast forward": (alt_branch, lambda ann, rev: ann.rebase("alt", "main")),
    "a rebase": (main_moves, lambda ann, rev: ann.rebase("alt", "main")),
}


@pytest.mark.parametrize("what", CASES)
def test_a_crash_between_the_log_and_the_tail_leaves_the_index_behind_and_the_next_writer_repairs(tmp_path, what):
    store, ann = seeded(tmp_path)
    rev = ann.as_author("rev")
    setup, write = CASES[what]
    setup(ann, rev)
    heads = {n: ann.head_of(n) for n in ("main", "alt")}

    def die(step):
        if step == "log_appended":
            raise Crash

    cm._hook = die
    try:
        with pytest.raises(Crash):
            write(ann, rev)
    finally:
        cm._hook = None
    assert store.health(NAME).state is Health.Behind
    reader = store.repo(NAME, author="reader")
    assert {n: reader.head_of(n) for n in ("main", "alt")} == heads   # readers see the state before the write
    ann.new_branch("after-the-crash")   # the next writer repairs the index before its own work
    assert store.health(NAME).state is Health.Current
    assert all_rows(tmp_path / "root" / NAME) == fresh_rows(tmp_path / "root" / NAME, tmp_path)
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")
    assert ann.branches() == oracle.branches() and all(ann.head_of(n) == oracle.head_of(n) for n in oracle.branches())
    assert ann.log("main") == oracle.log("main")
    if what == "a review":
        assert ann.review("alt").accepted() and oracle.review("alt").accepted()
    if what in ("a fast forward", "a rebase"):
        assert ann.head_of("alt") == ann.head_of("main") != heads["main"] or what == "a fast forward"


def test_a_foreign_repo_append_is_repaired_by_the_next_store_write(tmp_path):
    store, ann = seeded(tmp_path)
    foreign = tm.Repo.open(tmp_path / "root" / NAME, author="foreign")
    foreign.new_branch("theirs")
    foreign.checkout("theirs")
    foreign.model.set_value("x", {"t": "Q1", "s": "A"}, 5)
    foreign.commit("by a Repo")
    assert store.health(NAME).state is Health.Behind
    ann.new_branch("ours")   # repairs, then writes
    assert store.health(NAME).state is Health.Current and ann.branches() == ["main", "ours", "theirs"]
    assert ann.log("theirs")[0].message == "by a Repo"
    rev = ann.as_author("rev")
    rev.accept("theirs", rv.ALL)
    assert tm.Repo.open(tmp_path / "root" / NAME, author="o").unreviewed("theirs") == ann.unreviewed("theirs") == []


def test_threads_writing_branches_and_reviews_keep_one_valid_chain(tmp_path):
    store, ann = seeded(tmp_path)
    ann.new_branch("work")
    ann.checkout("work")
    ann.model.set_value("x", {"t": "Q1", "s": "A"}, 12)
    ann.commit("work")
    errors: list[BaseException] = []

    def branch(i: int) -> None:
        try:
            store.repo(NAME, author=f"t{i}").new_branch(f"b{i}")
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def review(i: int) -> None:
        try:
            store.repo(NAME, author=f"r{i}").accept("work", rv.cell("x", t="Q1", s="A"), note=str(i))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=branch, args=(i,)) for i in range(5)]
    threads += [threading.Thread(target=review, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    assert store.health(NAME).state is Health.Current
    oracle = tm.Repo.open(tmp_path / "root" / NAME, author="o")   # the chains verify as `Log` reads the file
    assert oracle.branches() == sorted(["main", "work", *(f"b{i}" for i in range(5))])
    assert all_rows(tmp_path / "root" / NAME) == fresh_rows(tmp_path / "root" / NAME, tmp_path)


def test_a_rebase_reads_the_ops_of_the_branch_and_no_other_commit(tmp_path, monkeypatch):
    from tracemodel.store.query import Query
    from tracemodel.store.repo import StoreRepo

    _store, ann = seeded(tmp_path)
    ann.new_branch("work")
    for i in range(30):   # main moves on, in cells the branch does not touch
        ann.model.set_value("y", {"t": TS[i % 3], "s": SS[i % 2]}, 100 + i)
        ann.commit(f"main {i}")
    ann.checkout("work")
    for k in range(3):   # a few hundred changes on the branch, over a few cells
        for j in range(100):
            ann.model.set_value("x", {"t": TS[j % 3], "s": SS[j % 2]}, j + 1000 * k)
        ann.commit(f"work {k}")
    work = {c.id for c in ann.log("work")[:3]}
    ann.checkout("main")
    read, asked = [], []
    ops, cells_at = StoreRepo._ops, Query.cells_at
    monkeypatch.setattr(StoreRepo, "_ops", lambda self, row: (read.append(row.id), ops(self, row))[1])
    monkeypatch.setattr(Query, "cells_at", lambda self, c, keys, **kw: (asked.extend(list(keys)), cells_at(self, c, keys, **kw))[1])
    landed = ann.rebase("work", "main")
    assert not landed.fast_forward and len(landed.ops) == 6 and set(read) == work   # 300 changes read, from three commits
    assert set(asked) <= {k for k in asked if k[0] == "x"} and len(set(asked)) == 6   # and only the cells they touch
    assert ann.at("main").get("x", t="Q1", s="A") == tm.Repo.open(tmp_path / "root" / NAME, author="o").at("main").get("x", t="Q1", s="A")
