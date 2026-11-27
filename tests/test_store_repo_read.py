"""StoreRepo, the read half of the repo API, against the library `Repo` as the oracle (plan unit U8).

Random branching histories are made with `tm.Repo`, copied into a store root and indexed; the store's answers must equal
the repo's: log, show, history, branches, branch_point, conflicts, diff (with and without calculated cells) and the cells
of `at`. Where the two differ on purpose (the order of a diff's value and calculated changes, which the store takes from
its rows, not from a model's insertion order) the tests compare them by target.
"""

import itertools
import json
import random
import shutil
import tracemalloc
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import SS, TS, a_model, random_history

import tracemodel as tm
from tracemodel import ops as tm_ops
from tracemodel.errors import MissingValue, TraceModelError, UnknownItem
from tracemodel.log import LogFile
from tracemodel.state import StateReader
from tracemodel.store import index as ix
from tracemodel.store.log_store import LogStore
from tracemodel.store.repo import LazyOps, StoreRepo, StoreView

NAME = "m"
SEEDS = range(6)


def richer(path: Path, seed: int) -> tm.Repo:
    """`random_history`, and a third branch left an early commit, with changes of its own."""
    repo = random_history(path, seed)
    rng = random.Random(1000 + seed)
    early = repo.log("main")[-3].id
    repo.new_branch("feat", early)
    repo.checkout("feat")
    m = repo.model
    for _ in range(3):
        try:
            m.set_value(rng.choice(["x", "y"]), {"t": rng.choice(TS), "s": rng.choice(SS)}, rng.choice([2, 8, 50]), {"d": "feat"})
        except TraceModelError:
            pass
    m.add_item("z", ("t",), formula='lambda x: x["h"] + 1')
    repo.commit("feat: z")
    repo.checkout("main")
    return repo


def make(tmp_path: Path, seed: int, build=richer) -> tuple[StoreRepo, tm.Repo]:
    """A store root holding the history `build` makes, indexed, and the `Repo` that made it."""
    repo = build(tmp_path / "src" / NAME, seed)
    return indexed(tmp_path, repo), repo


def indexed(tmp_path: Path, repo: tm.Repo) -> StoreRepo:
    """Copy the repo's directory into a store root and build its index; the store's repo, as main."""
    root = tmp_path / "root"
    shutil.copytree(tmp_path / "src" / NAME, root / NAME, dirs_exist_ok=True)
    ix.build_index(root / NAME)
    return LogStore(root).repo(NAME, author="reader")


def outcome(fn, *args):
    """What a call gives, or the type and message of what it raises: the two repos must agree on either."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        return type(e).__name__, str(e)


def by_target(d) -> list:
    """A diff's changes: definitions in order, then the values and the calculated cells by target."""
    head = [c for c in d.changes if c.kind in ("dimension", "item", "check")]
    rest = sorted((c for c in d.changes if c.kind in ("value", "calc")), key=lambda c: (c.kind, c.target))
    return [*head, *rest]


def commit_pairs(repo: tm.Repo, seed: int, many: int = 14) -> list[tuple[str, str]]:
    ids = [c.id for b in ("main", "alt", "feat") for c in repo.log(b)]
    rng = random.Random(seed)
    pairs = [("main", "alt"), ("alt", "main"), ("main", "feat"), ("feat", "alt")]
    pairs += [(ids[i], ids[i + 1]) for i in rng.sample(range(len(ids) - 1), 4)]
    pairs += [(rng.choice(ids)[:9], rng.choice(ids)) for _ in range(many)]
    return pairs


# == the log, a commit, the branches ==============================================================
@pytest.mark.parametrize("seed", SEEDS)
def test_log_show_branches_and_heads_equal_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    assert store.branches() == repo.branches() == ["alt", "feat", "main"]
    assert (store.branch, store.head) == (repo.branch, repo.head)
    for b in (*repo.branches(), "nope"):
        assert store.head_of(b) == repo.head_of(b)
        assert store.log(b) == repo.log(b)
    assert store.log() == repo.log()
    assert [str(c) for c in store.log()] == [str(c) for c in repo.log()]
    for c in repo.log("alt"):
        shown = store.show(c.id)
        assert shown == repo.show(c.id) and isinstance(shown.ops, tuple)
        assert outcome(store.show, c.id[:7]) == outcome(repo.show, c.id[:7])
    assert all(isinstance(c.ops, LazyOps) for c in store.log())
    assert [len(c.ops) for c in store.log()] == [len(c.ops) for c in repo.log()]   # a length reads no ops


@pytest.mark.parametrize("seed", SEEDS)
def test_history_of_values_and_definitions_equals_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    for branch in (None, "alt", "feat"):
        for item in repo.at("main").items:
            dims = repo.at("main").items[item].dims
            assert store.history(item, branch) == repo.history(item, branch), (seed, item, branch)   # its definition
            for combo in itertools.product(*([[*TS, "Q4"], SS] if len(dims) == 2 else [[*TS, "Q4"]] if dims else [])):
                at = dict(zip(dims, combo, strict=True))
                assert store.history(item, branch, **at) == repo.history(item, branch, **at), (seed, item, at)
    assert any(store.history("x", t=t, s=s) for t, s in itertools.product(TS, SS))   # there is something to compare
    for name in ("x", "f"):
        assert store.approved_by(name, t="Q1", s="A") == repo.approved_by(name, t="Q1", s="A")
    assert outcome(lambda: store.history("nope")) == outcome(lambda: repo.history("nope"))
    assert outcome(lambda: store.history("x", t="Q1")) == outcome(lambda: repo.history("x", t="Q1"))


@pytest.mark.parametrize("seed", SEEDS)
def test_branch_point_and_conflicts_equal_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    for a, b in itertools.permutations(["main", "alt", "feat"], 2):
        assert store.branch_point(a, b) == repo.branch_point(a, b)
        assert store.conflicts(a, b) == repo.conflicts(a, b), (seed, a, b)
    assert outcome(lambda: store.branch_point("nope", "main")) == outcome(lambda: repo.branch_point("nope", "main"))
    assert outcome(lambda: store.conflicts("nope", "main")) == outcome(lambda: repo.conflicts("nope", "main"))
    assert outcome(lambda: store.conflicts("alt", "nope")) == outcome(lambda: repo.conflicts("alt", "nope"))
    assert store.conflicts("main", "main") == repo.conflicts("main", "main") == []


def test_some_branch_pairs_conflict_and_some_do_not(tmp_path):
    """The oracle above ran on both kinds: the repo finds conflicts in these histories, and none in others."""
    seen = []
    for seed in SEEDS:
        repo = richer(tmp_path / str(seed) / NAME, seed)
        seen += [len(repo.conflicts(a, b)) for a, b in itertools.permutations(["main", "alt", "feat"], 2)]
    assert any(seen) and not all(seen), seen


# == diff =========================================================================================
@pytest.mark.parametrize("seed", SEEDS)
def test_diff_equals_the_repo_with_and_without_calculated_cells(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    moved = 0
    for a, b in commit_pairs(repo, seed):
        for calculated in (False, True):
            got, want = store.diff(a, b, calculated=calculated), repo.diff(a, b, calculated=calculated)
            assert got.title == want.title
            assert by_target(got) == by_target(want), (seed, a[:8], b[:8], calculated)
            moved += len(want.of("calc"))
    assert moved   # calculated cells moved in some pair, each with its `because`
    assert any(c.because for a, b in commit_pairs(repo, seed) for c in store.diff(a, b, calculated=True).of("calc"))


@pytest.mark.parametrize("seed", range(3))
def test_a_store_view_and_a_model_diff_as_two_models_do(tmp_path, seed):
    """`diff` on one view and one model has no rows to narrow by: it compares every cell, as it does two models."""
    store, repo = make(tmp_path, seed)
    for a, b in (("alt", "main"), ("main", "feat")):
        want = repo.diff(a, b, calculated=True)
        assert by_target(tm.diff(store.at(a), repo.at(b), True)) == by_target(want)
        assert by_target(tm.diff(repo.at(a), store.at(b), True)) == by_target(want)


def test_diff_against_the_working_model_waits_for_u9(tmp_path):
    store, _ = make(tmp_path, 0)
    with pytest.raises(NotImplementedError, match="U9"):
        store.diff("main")


# == at ===========================================================================================
@pytest.mark.parametrize("seed", SEEDS)
def test_at_reads_every_cell_as_the_model_does(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    heads = [*repo.branches(), *(c.id for c in repo.log("main")[:3])]
    for ref in heads:
        want, view = repo.at(ref), store.at(ref)
        assert isinstance(view, StoreView) and isinstance(want, tm.Model)
        assert view.to_dict()["items"] == want.to_dict()["items"]
        assert list(view.items) == list(want.items) and list(view.dimensions) == list(want.dimensions)
        assert view.item("x") == want.item("x")
        for item in want.items.values():
            for combo in itertools.product(*(want.dimensions[d].coords for d in item.dims)):
                at = dict(zip(item.dims, combo, strict=True))
                try:
                    expect = want.get(item.name, **at)
                except MissingValue:
                    with pytest.raises(MissingValue):
                        view.get(item.name, **at)
                except Exception:  # noqa: BLE001 - a formula that fails
                    with pytest.raises(TraceModelError):
                        view.get(item.name, **at)
                else:
                    got = view.get(item.name, **at)
                    assert got == pytest.approx(expect), (seed, ref, item.name, at)
    with pytest.raises(UnknownItem):
        store.at("main").get("nope")
    with pytest.raises(TraceModelError):
        store.at("main").get("x", t="Q9", s="A")


@pytest.mark.parametrize("seed", range(3))
def test_precedents_and_the_check_runs_of_a_view_equal_the_model(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    want, view = repo.at("alt"), store.at("alt")
    for item in ("f", "h", "inv", "x"):
        dims = want.items[item].dims
        for combo in itertools.product(*(want.dimensions[d].coords for d in dims)):
            at = dict(zip(dims, combo, strict=True))
            for deep in (False, True):
                assert _flat(view.precedents(item, deep, **at)) == _flat(want.precedents(item, deep, **at))
    failing = {(r.check.id, tuple(r.at.items())) for r in want.check().errors}
    assert {(f["check_id"], tuple(f["at"].items())) for f in view.check_failures()} == failing


def _flat(traces) -> list:
    return [(t.name, tuple(t.coords.items()), t.repeated, _flat(t.children)) for t in traces]


def test_a_view_is_read_only(tmp_path):
    store, _ = make(tmp_path, 0)
    with pytest.raises(tm.DefinitionError, match="read-only"):
        store.at("main").set_value("x", {"t": "Q1", "s": "A"}, 1, {})
    with pytest.raises(AttributeError):
        getattr(store.at("main"), "no_such_thing")  # noqa: B009


# == the error cases ==============================================================================
def test_an_empty_branch_an_unknown_name_and_an_ambiguous_prefix_behave_as_the_repo(tmp_path):
    store, repo = make(tmp_path, 0)
    ids = [c.id for b in ("main", "alt", "feat") for c in repo.log(b)]
    shared = next(p for p in "0123456789abcdef" if sum(i.startswith(p) for i in set(ids)) > 1)
    assert outcome(lambda: store.show(shared))[0] == "LogError" == outcome(lambda: repo.show(shared))[0]
    for ref in (shared, "zzzzzz", "", "main-no"):
        for call in ("show", "at"):
            assert outcome(getattr(store, call), ref) == outcome(getattr(repo, call), ref), (call, ref)
    assert outcome(lambda: store.diff("zzzz", "main")) == outcome(lambda: repo.diff("zzzz", "main"))
    assert outcome(lambda: store.diff("main", "zzzz")) == outcome(lambda: repo.diff("main", "zzzz"))
    assert store.log("never-made") == repo.log("never-made") == []
    assert store.head_of("never-made") == repo.head_of("never-made") == ""


def test_a_dropped_branch_behaves_as_the_repo(tmp_path):
    repo = richer(tmp_path / "src" / NAME, 1)
    repo.drop_branch("alt")
    store = indexed(tmp_path, repo)
    assert store.branches() == repo.branches() == ["feat", "main"]
    assert store.head_of("alt") == repo.head_of("alt") == "" and store.log("alt") == repo.log("alt") == []
    for call in (lambda r: r.at("alt"), lambda r: r.diff("alt", "main"), lambda r: r.conflicts("alt", "main"),
                 lambda r: r.branch_point("alt", "main"), lambda r: r.branch_point("main", "alt")):
        assert outcome(call, store) == outcome(call, repo)
    # the commits it made are still in the log, as the repo keeps them
    for c in repo.log("feat"):
        assert store.show(c.id) == repo.show(c.id)


def test_a_repo_with_no_commit_has_no_branch_and_nothing_to_read(tmp_path):
    empty = tm.Repo.memory("a")
    made = LogStore(tmp_path / "root")
    made.create(NAME)
    store = made.repo(NAME, author="reader")
    assert store.head == empty.head == "" and store.branches() == empty.branches() == []
    assert store.log() == empty.log() == []
    for call in (lambda r: r.at("main"), lambda r: r.show("a"), lambda r: r.history("x"),
                 lambda r: r.diff("main", "main"), lambda r: r.branch_point("main", "main")):
        assert outcome(call, store) == outcome(call, empty)


def test_the_write_side_is_u9(tmp_path):
    store, _ = make(tmp_path, 0)
    for call in (lambda: store.model, store.status, store.discard, lambda: store.commit("m"),
                 lambda: store.new_branch("b"), lambda: store.checkout("alt"), lambda: store.drop_branch("alt"),
                 lambda: store.rebase("alt"), lambda: store.review("alt"), lambda: store.approve("alt"),
                 lambda: store.accept("alt", "*"), lambda: store.reject("alt", "*"), lambda: store.comment("alt", "*", "n")):
        with pytest.raises(NotImplementedError, match="U9"):
            call()
    with pytest.raises(tm.DefinitionError):
        LogStore(tmp_path / "root").repo(NAME, author="")


def test_an_index_of_an_older_engine_is_stale_and_a_repo_says_so(tmp_path):
    store, _ = make(tmp_path, 0)
    model_dir = tmp_path / "root" / NAME
    path = ix.index_dir(model_dir) / ix.MANIFEST
    data = json.loads(path.read_text())
    assert data["engine"] == ix.ENGINE >= 3   # the commit rows carry log_off since engine 3
    data["engine"] = 2
    path.write_text(json.dumps(data))
    assert ix.check_health(model_dir).state is ix.Health.Stale
    with pytest.raises(ix.IndexStale):
        store.log()


# == nothing is loaded ============================================================================
def test_opening_and_asking_for_the_log_does_not_scale_with_the_model(tmp_path, monkeypatch):
    rows = 100_000
    root = tmp_path / "root"
    store = LogStore(root)
    definition = tm.Model().to_dict()
    m = tm.Model()
    m.add_dimension("n", [str(i) for i in range(rows)])
    m.add_item("v", ("n",))
    definition = m.to_dict()
    store.load("big", definition, ({"line_item": "v", "coords": {"n": str(i)}, "value": i, "source": {"d": "t"}}
                                   for i in range(rows)), "load", author="loader")
    store.close()

    def never(*a, **k):
        raise AssertionError("the log or a model was read")

    read_from = LogFile.read_from

    def only_the_end(self, offset, max_bytes=None):   # the index's health check looks past what it covers: nothing there
        records, end = read_from(self, offset, max_bytes)
        assert not records, "records of the log were read"
        return records, end

    monkeypatch.setattr(LogFile, "read_from", only_the_end)
    monkeypatch.setattr(LogFile, "read", never)
    monkeypatch.setattr(tm.Model, "set_value", never)
    monkeypatch.setattr(tm.Model, "from_dict", never)
    tracemalloc.start()
    fresh = LogStore(root)
    repo = fresh.repo("big", author="reader")
    log = repo.log()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert [c.message for c in log] == ["load"] and log[0].author == "loader"
    assert len(log[0].ops) == rows + len(definition["dimensions"]) + len(definition["items"])   # asked of the row
    assert repo.branches() == ["main"] and repo.head == log[0].id and repo.branch_point("main", "main") == log[0].id
    assert peak < 2_000_000, f"opening and log held {peak:,} bytes of Python objects for {rows:,} cells"
    fresh.close()


# == the protocol ====================================================================================
def test_model_satisfies_the_state_reader_and_a_store_view_does_too(tmp_path):
    store, repo = make(tmp_path, 0)
    assert isinstance(tm.Model(), StateReader) and isinstance(repo.at("main"), StateReader)
    assert isinstance(store.at("main"), StateReader)
    m = repo.at("main")
    key = next(iter(m._entries))
    assert m.entered_keys() == list(m._entries) and m.changed_cells(m) is None
    assert m.entered_data(*key) == tm.model._value_data(m._entries[key])
    assert m.entered_data("x", ("nope", "nope")) is None
    op = tm_ops.Op("value.set", {"item": key[0], "coords": dict(zip(m.items[key[0]].dims, key[1], strict=True))})
    assert tm_ops.state(m, op) == m.entered_data(*key)
    cells = list(m.calculated_labels("f"))
    for cell in cells:
        try:
            want = m.get("f", **dict(cell))
        except MissingValue:
            assert m.calculated_value("f", cell) is None
        else:
            assert m.calculated_value("f", cell) == want
    cell = cells[0]
    assert m.calculated_value("x", (("t", "Q1"), ("s", "A"))) is None      # entered, not calculated
    assert m.calculated_value("nope", cell) is None and m.calculated_value("f", (("t", "Q1"),)) is None


def test_ops_state_gives_the_same_answer_on_a_view_and_on_a_model(tmp_path):
    store, repo = make(tmp_path, 2)
    for ref in ("main", "alt", "feat"):
        view, model = store.at(ref), repo.at(ref)
        for c in repo.log(ref):
            for op in c.ops:
                assert tm_ops.state(view, op) == tm_ops.state(model, op), (ref, op)


def test_a_model_is_the_model_it_was(tmp_path):
    """The reader methods add nothing to a model's own behaviour: its diff is the one the repo has always made."""
    m = tm.Model()
    a_model(m)
    m.set_value("x", {"t": "Q1", "s": "A"}, 4, {"d": "a"})
    m.set_value("y", {"t": "Q1", "s": "A"}, 1, {"d": "a"})
    n = tm.Model()
    a_model(n)
    n.set_value("x", {"t": "Q1", "s": "A"}, 9, {"d": "a"})
    n.set_value("y", {"t": "Q1", "s": "A"}, 1, {"d": "a"})
    d = tm.diff(m, n, calculated=True)
    assert [c.target for c in d.of("value")] == ["value:x[t=Q1, s=A]"]
    calc = {c.target: c for c in d.of("calc")}
    assert calc["calc:f[t=Q1, s=A]"].because == ("value:x[t=Q1, s=A]",)


# == commits the store itself wrote carry their offsets too =========================================
def test_the_ops_of_a_load_and_of_store_commits_are_read_back_from_the_log(tmp_path):
    root = tmp_path / "root"
    store = LogStore(root)
    m = tm.Model()
    a_model(m)
    rows = [{"line_item": "x", "coords": {"t": t, "s": s}, "value": 3, "source": {"d": "load"}} for t, s in itertools.product(TS, SS)]
    store.load("w", m.to_dict(), rows, "load", author="loader")
    put = tm_ops.Op("value.set", {"item": "x", "coords": {"t": "Q1", "s": "A"}}, {"value": 3, "source": {"d": "load"}},
                    {"value": 8, "source": {"d": "edit"}})
    first = store.commit("w", [put], "edit", author="editor")
    again = store.commit("w", [tm_ops.Op("value.clear", {"item": "x", "coords": {"t": "Q2", "s": "B"}})], "clear", author="editor")
    repo = store.repo("w", author="reader")
    log = repo.log()
    assert [c.message for c in log] == ["clear", "edit", "load"] and log[0].id == again.id and log[1].id == first.id
    assert list(log[1].ops) == [put] and repo.show(first.id).ops == (put,)
    assert [op.kind for op in log[2].ops][:2] == ["dimension.add", "dimension.add"] and len(log[2].ops) == len(m.to_dict()["dimensions"]) \
        + len(m.to_dict()["items"]) + len(m.to_dict()["checks"]) + len(rows)
    assert [v.op.new["value"] for v in repo.history("x", t="Q1", s="A")] == [3, 8]
    assert by_target(repo.diff(log[2].id, "main", calculated=True)) and repo.at("main").get("x", t="Q1", s="A") == 8
    store.close()
