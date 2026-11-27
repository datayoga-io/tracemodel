"""LogStore reads against the library `Repo` as the oracle: random histories, every head and past commit."""

import json
import multiprocessing
import time
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import from_the_model, random_history, same

import tracemodel as tm
from tracemodel.lockfile import WriterLock
from tracemodel.store import index as ix
from tracemodel.store.log_store import LogStore

NAME = "m"


def make(tmp_path: Path, seed: int) -> tuple[LogStore, tm.Repo]:
    """A store root holding one model, `m`, built from a random history, and the repo that made it."""
    model_dir = tmp_path / "root" / NAME
    repo = random_history(model_dir, seed)
    ix.build_index(model_dir)
    return LogStore(tmp_path / "root"), repo


def from_the_store(store: LogStore, repo: tm.Repo, ref: str) -> dict:
    """What `read_cells` says of every item at `ref`, in the shape of `from_the_model`."""
    return from_items(store, repo, ref, list(repo.at(ref).items), None)


# == every cell, every head, every past commit ===============================
@pytest.mark.parametrize("seed", range(6))
def test_every_cell_on_every_head_and_past_commit_equals_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    assert set(repo.branches()) == {"main", "alt"}
    for branch in repo.branches():
        assert same(from_the_store(store, repo, branch), from_the_model(repo.at(branch))), (seed, branch)
    for commit in repo.log():
        assert same(from_the_store(store, repo, commit.id), from_the_model(repo.at(commit.id))), (seed, commit.short)
        assert same(from_the_store(store, repo, commit.id[:10]), from_the_model(repo.at(commit.id)))   # a prefix
    for commit in repo.log("alt"):
        assert same(from_the_store(store, repo, commit.id), from_the_model(repo.at(commit.id))), (seed, "alt", commit.short)
    # no `as_of` reads the head of main
    assert same(from_items(store, repo, "main", list(repo.at("main").items), None, as_of=None),
                from_the_model(repo.at("main")))


@pytest.mark.parametrize("seed", range(6))
def test_the_definition_as_of_a_head_equals_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    for ref in ("main", "alt", *(c.id for c in repo.log())):
        want = repo.at(ref).to_dict()
        got = store.definition(NAME, as_of=ref)
        for part in ("dimensions", "items", "checks"):
            key = "id" if part == "checks" else "name"
            assert {d[key]: d for d in got[part]} == {d[key]: d for d in want[part]}, (seed, ref, part)


@pytest.mark.parametrize("seed", range(4))
def test_check_failures_as_of_a_head_equal_the_repo(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    for ref in ("main", "alt", *(c.id for c in repo.log())):
        failing = {(r.check.id, json.dumps(sorted(r.at.items()))) for r in repo.at(ref).check().failures}
        got = {(f["check_id"], json.dumps(sorted(f["at"].items()))) for f in store.check_failures(NAME, as_of=ref)}
        assert got == failing, (seed, ref)


# == filter, page, aggregate against a plain computation =====================
@pytest.mark.parametrize("seed", range(4))
def test_filter_by_a_label_pages_and_aggregates_match_a_plain_computation(tmp_path, seed):
    store, repo = make(tmp_path, seed)
    for ref in ("main", "alt"):
        model = repo.at(ref)
        plain = from_the_model(model)
        for item in ("x", "f", "h"):
            if item not in model.items:
                continue
            dims = model.items[item].dims
            mine = {k: v for k, v in plain.items() if k[0] == item}
            # a filter by one label
            for label in ("Q1", "Q3"):
                want = {k: v for k, v in mine.items() if json.loads(k[1])[0] == label}
                assert same(from_items(store, repo, ref, [item], {"t": [label]}), want)
            # a page: the pages joined are the whole, in a stable order, with no overlap
            whole = store.read_cells(NAME, [item], as_of=ref)
            pages = []
            for off in range(0, len(whole) + 3, 3):
                pages += store.read_cells(NAME, [item], as_of=ref, limit=3, offset=off)
            assert pages == whole and len(whole) == len(mine)
            assert store.read_cells(NAME, [item], as_of=ref, limit=2, offset=1) == whole[1:3]
            # an aggregate by a dimension
            by = ["t"]
            want_groups: dict = {}
            for k, (state, v) in mine.items():
                g = want_groups.setdefault(json.loads(k[1])[dims.index("t")], {"vals": [], "errors": 0})
                if state == "value":
                    g["vals"].append(v)
                elif state == "error":
                    g["errors"] += 1
            got = store.aggregate(NAME, item, by, how="sum", as_of=ref)
            assert {g["by"]["t"]: g for g in got["groups"]}.keys() == {t for t, g in want_groups.items()
                                                                       if g["vals"] or g["errors"]}
            for g in got["groups"]:
                w = want_groups[g["by"]["t"]]
                assert g["n"] == len(w["vals"]) and g["errors"] == w["errors"]
                if w["vals"]:
                    assert g["v"] == pytest.approx(sum(w["vals"]))
            assert got["errors"] == sum(w["errors"] for w in want_groups.values())


def from_items(store, repo, ref, items, where, as_of="ref"):
    model = repo.at(ref)
    out = {}
    for row in store.read_cells(NAME, items, as_of=ref if as_of == "ref" else as_of, where=where):
        dims = model.items[row["item"]].dims
        key = (row["item"], json.dumps([row["coords"][d] for d in dims], separators=(",", ":")))
        out[key] = ("error", None) if "err" in row else ("nil", None) if row.get("nil") else ("value", row["v"])
    return out


# == a writer mid-append, in another process =================================
def _hold_a_partial_block(model_dir, ready, release):
    """The writer of the plan's design, killed mid-commit: the lock held, a block with no marker on the tail."""
    m = ix.read_manifest(model_dir)
    tail = ix.index_dir(model_dir) / m.tails[-1]
    with WriterLock(model_dir / "lock", timeout=5):
        with open(tail, "ab") as f:
            f.writelines(json.dumps({"b": m.last_seq + 1, "t": "cell", "item": "x", "key": '["Q1","A"]', "value": 99999 + i,
                                    "commit": "f" * 64, "cleared": False}).encode() + b"\n" for i in range(50))
            f.write(b'{"b":99,"t":"cell","item":"x","key":"[\\"Q1')   # and a line cut short
        ready.set()
        release.wait(30)


def _read_in_a_process(root, out):
    started = time.monotonic()
    store = LogStore(root)
    rows = store.read_cells(NAME, ["x", "f"])
    out.put((sorted((r["item"], tuple(r["coords"].values()), r["v"]) for r in rows), time.monotonic() - started))


def test_a_reader_in_another_process_ignores_a_writer_holding_the_lock_with_a_partial_block(tmp_path):
    store, _ = make(tmp_path, 2)
    root, model_dir = tmp_path / "root", tmp_path / "root" / NAME
    want = sorted((r["item"], tuple(r["coords"].values()), r["v"]) for r in store.read_cells(NAME, ["x", "f"]))
    ctx = multiprocessing.get_context("fork")
    ready, release, out = ctx.Event(), ctx.Event(), ctx.Queue()
    writer = ctx.Process(target=_hold_a_partial_block, args=(model_dir, ready, release))
    writer.start()
    try:
        assert ready.wait(30)
        reader = ctx.Process(target=_read_in_a_process, args=(root, out))
        reader.start()
        got, took = out.get(timeout=30)
        reader.join(30)
        assert reader.exitcode == 0
        assert got == want and took < 5   # the previous commit's values, no error, no waiting on the lock
    finally:
        release.set()
        writer.join(30)
    assert writer.exitcode == 0
    assert sorted((r["item"], tuple(r["coords"].values()), r["v"]) for r in store.read_cells(NAME, ["x", "f"])) == want


def test_a_half_written_tail_line_and_an_unfinished_block_are_ignored(tmp_path):
    store, repo = make(tmp_path, 1)
    model_dir = tmp_path / "root" / NAME
    want = from_the_store(store, repo, "main")
    m = ix.read_manifest(model_dir)
    tail = ix.index_dir(model_dir) / m.tails[-1]
    with open(tail, "ab") as f:   # an unfinished block...
        f.writelines(json.dumps({"b": m.last_seq + 1, "t": "cell", "item": "x", "key": '["Q1","A"]', "value": 12345.0 + i,
                                "commit": "e" * 64, "cleared": False}).encode() + b"\n" for i in range(5))
    assert same(from_the_store(LogStore(tmp_path / "root"), repo, "main"), want)
    with open(tail, "ab") as f:   # ...and a line cut short
        f.write(b'{"b":9,"t":"cell","item":"x","key":"[\\"Q1')
    assert same(from_the_store(LogStore(tmp_path / "root"), repo, "main"), want)
