"""The log format: a commit names its changes by count and last id, and a crash in the middle of a commit is recovered."""

import itertools

import pytest

import tracemodel as tm
from tracemodel.log import (
    ROOT,
    Change,
    Commit,
    Log,
    LogError,
    LogFile,
    TornLog,
    _data,
    _line,
    make_change,
    make_commit,
    make_ref,
)
from tracemodel.ops import Op

SRC = {"document": "Source doc"}


def clock():
    ticks = itertools.count(1)
    return lambda: f"2026-11-27T10:{next(ticks):02d}:00+00:00"


def first_repo(path):
    """A repo in `path` with one commit: a dimension, an item and two values (four changes)."""
    repo = tm.Repo.open(path, "oren", clock=clock())
    m = repo.model
    m.add_dimension("term", ["T1", "T2"])
    m.add_item("qty", ("term",), dtype=int)
    with m.transaction():
        for term, qty in (("T1", 40), ("T2", 3)):
            m.set_value("qty", {"term": term}, qty, SRC)
    repo.commit("first")
    return repo


def chain(n, previous=ROOT, item="x"):
    """`n` change records, each named after the one before it."""
    out = []
    for i in range(n):
        out.append(make_change(previous, Op("value.set", {"item": item, "coords": {"i": f"c{i}"}}, None, {"value": i})))
        previous = out[-1].id
    return out


def group(n, parent=ROOT, previous=ROOT):
    """`n` changes, the commit that holds them, and the ref that moves main to it."""
    changes = chain(n, previous)
    commit = make_commit(parent, "oren", "2026-11-27T10:00:00+00:00", "load", n, changes[-1].id)
    ref = make_ref(ROOT, "main", parent, commit.id, "oren", "2026-11-27T10:00:00+00:00", "commit")
    return changes, commit, ref


# == a commit names its changes by count and last id ==
def test_a_commit_round_trips_through_the_file(tmp_path):
    first_repo(tmp_path)
    log = tm.Repo.open(tmp_path, "x")._log
    commit = log.commit(log.head("main"))
    held = log.changes_in(commit.id)
    assert commit.count == 4 and len(held) == 4 and commit.last == held[-1].id
    assert [c.op.kind for c in held] == ["dimension.add", "item.add", "value.set", "value.set"]
    assert {log.commit_of(c.id) for c in held} == {commit.id}


def test_a_commit_record_has_a_constant_size():
    changes, commit, _ = group(200_000)
    log = Log()
    for c in changes:
        log.add(c)
    log.add(commit)
    assert len(log.changes_in(commit.id)) == 200_000
    assert len(_line(_data(commit))) < 1024


def test_a_second_commit_holds_only_its_own_changes(tmp_path):
    repo = first_repo(tmp_path)
    repo.model.set_value("qty", {"term": "T1"}, 41, SRC)
    repo.model.set_value("qty", {"term": "T2"}, 4, SRC)
    second = repo.commit("two more")
    log = tm.Repo.open(tmp_path, "x")._log
    assert second.id == log.head("main") and len(log.changes_in(second.id)) == 2
    assert len(log.changes_in(second.parent)) == 4


def test_altering_a_change_is_caught():
    changes, commit, _ = group(3)
    altered = Change(changes[1].id, Op("value.set", {"item": "x", "coords": {"i": "c1"}}, None, {"value": 999}))
    with pytest.raises(LogError, match="doesn't match its contents"):
        Log([changes[0], altered, changes[2], commit])


def test_altering_a_commits_count_is_caught():
    changes, commit, _ = group(3)
    altered = Commit(commit.id, commit.parent, commit.author, commit.at, commit.message, 2, commit.last)
    with pytest.raises(LogError, match="doesn't match its contents"):
        Log([*changes, altered])


def test_a_commit_may_not_claim_a_change_another_commit_holds():
    changes, commit, _ = group(3)
    again = make_commit(commit.id, "oren", "2026-11-27T10:01:00+00:00", "again", 1, changes[-1].id)
    with pytest.raises(LogError, match="aren't open"):
        Log([*changes, commit, again])


def test_a_commit_may_not_name_more_changes_than_there_are():
    changes, _, _ = group(3)
    too_many = make_commit(ROOT, "oren", "2026-11-27T10:00:00+00:00", "load", 5, changes[-1].id)
    with pytest.raises(LogError, match="aren't open"):
        Log([*changes, too_many])
    unknown = make_commit(ROOT, "oren", "2026-11-27T10:00:00+00:00", "load", 1, "f" * 32)
    with pytest.raises(LogError, match="aren't open"):
        Log([*changes, unknown])


def test_a_log_in_the_earlier_format_is_refused_naming_both(tmp_path):
    (tmp_path / "log.ndjson").write_bytes(_line({"kind": "header", "format": "tracemodel-log/1"}))
    with pytest.raises(LogError) as refused:
        tm.Repo.open(tmp_path, "oren")
    assert "tracemodel-log/1" in str(refused.value) and "tracemodel-log/2" in str(refused.value)


# == a crash in the middle of a commit ==
def residue(path, n=1000):
    """Append `n` change records with no commit after them, as a crash leaves a big commit half written."""
    file = LogFile(path)
    log = Log(file.read())
    file.append(chain(n, log.last("change"), item="residue"))


def test_changes_with_no_commit_are_refused_when_strict_and_dropped_otherwise(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    whole = path.read_bytes()
    residue(path)
    with pytest.raises(TornLog, match="inside a commit"):
        tm.Repo.open(tmp_path, "oren")
    repo = tm.Repo.open(tmp_path, "oren", strict=False)
    assert path.read_bytes() == whole and repo.model.get("qty", term="T1") == 40
    repo.model.set_value("qty", {"term": "T1"}, 41, SRC)
    repo.commit("after the crash")
    assert tm.Repo.open(tmp_path, "x").model.get("qty", term="T1") == 41


def test_a_line_cut_short_inside_a_commits_changes_is_recovered_the_same_way(tmp_path):
    repo = first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    before = path.read_bytes()
    repo.model.set_value("qty", {"term": "T1"}, 41, SRC)
    repo.model.set_value("qty", {"term": "T2"}, 4, SRC)
    repo.commit("two more")
    written = path.read_bytes()[len(before):]
    cut = written.index(b"\n") + 1 + 20          # one whole change, then a second one cut short
    path.write_bytes(before + written[:cut])
    with pytest.raises(TornLog):
        tm.Repo.open(tmp_path, "oren")
    assert tm.Repo.open(tmp_path, "oren", strict=False).model.get("qty", term="T1") == 40
    assert path.read_bytes() == before


def test_a_read_that_does_not_truncate_ignores_the_unfinished_commit_and_leaves_the_file_alone(tmp_path):
    first_repo(tmp_path)
    path = tmp_path / "log.ndjson"
    residue(path)
    on_disk = path.read_bytes()
    records = LogFile(path).read(strict=False, truncate=False)
    assert path.read_bytes() == on_disk
    assert Log(records).branches() == ["main"]
    assert not any(isinstance(r, Change) and r.op.key.get("item") == "residue" for r in records if isinstance(r, Change) and isinstance(r.op.key, dict))
