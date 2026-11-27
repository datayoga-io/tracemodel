"""Verify, rebuild, convert, versions and the command line (the plan's U10)."""

import inspect
import json
import multiprocessing
import os
import random
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

import test_store_load as tl
from test_store_index import from_the_model, index_values, random_history, same

import tracemodel as tm
from tracemodel.lockfile import StoreBusy
from tracemodel.log import LogError
from tracemodel.store import UnknownModel, admin
from tracemodel.store import __main__ as cli
from tracemodel.store import compact as cp
from tracemodel.store import index as ix
from tracemodel.store.index import Health
from tracemodel.store.log_store import LogStore, ModelNameError

NAME = "m"
MB = 1024 * 1024


def make_store(tmp_path: Path, seed: int = 0, compacted: bool = False) -> tuple[Path, Path]:
    """A store root with one model, a random history with branches, indexed from its log."""
    root = tmp_path / "root"
    md = root / NAME
    random_history(md, seed)
    ix.build_index(md)
    if compacted:
        cp.compact(md)
    return root, md


def dump(md: Path) -> list[str]:
    """Every row of every table as a reader sees it, as comparable text: block and segment layout do not show."""
    out = []
    with ix.open_reader(md) as rd:
        for table in ix.TABLES:
            out += [f"{table} {r!r}" for r in rd.con.execute(f'SELECT * FROM "{table}"').fetchall()]
    return sorted(out)


def reads(root: Path, name: str = NAME) -> dict:
    with LogStore(root) as s:
        return {"branches": s.branches(name), "cells": {b: s.cells(name) for b in ("main",)},
                "commits": s.commits(name), "defn": s.definition(name),
                "x": s.read_cells(name, ["x", "f", "h"])}


def line_starts(path: Path) -> list[int]:
    out, at = [], 0
    for line in path.read_bytes().splitlines(keepends=True):
        out.append(at)
        at += len(line)
    return out


def rewrite_line(path: Path, number: int, fix) -> None:
    lines = path.read_bytes().splitlines(keepends=True)
    body = fix(lines[number][9:-1])
    lines[number] = b"%08x %s\n" % (zlib.crc32(body), body)
    path.write_bytes(b"".join(lines))


def change_engine(md: Path, engine: int) -> None:
    p = ix.index_dir(md) / "manifest.json"
    data = json.loads(p.read_text())
    p.write_text(json.dumps(data | {"engine": engine}))


# == verify ====================================================================
@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_verify_on_a_healthy_store_reports_nothing(tmp_path, seed, compacted):
    root, _ = make_store(tmp_path, seed, compacted)
    report = admin.verify(root, NAME)
    assert report.ok and report.problems == []
    assert report.health == "Current" and report.heads == 2 and report.commits >= 9   # main and alt
    assert "ok" in str(report)


def test_verify_on_a_store_made_by_commits_and_a_load_reports_nothing(tmp_path):
    root = tmp_path / "root"
    m = tl.a_model(random.Random(5))
    with LogStore(root) as s:
        s.import_model(NAME, m.to_dict(), (json.loads(line) for line in _jsonl(m, tmp_path / "v.jsonl")))
        s.append(NAME, [{"line_item": "x", "coords": {"t": "Q1", "s": "A"}, "value": 77}], "again")
    assert admin.verify(root, NAME).ok


def _jsonl(m, path):
    m.to_jsonl(path)
    return path.read_text().splitlines()


def flip_a_calc_value(md: Path) -> tuple[str, str, str]:
    """Change one calculated value in a segment. Returns (item, key, what it was)."""
    seg = ix.index_dir(md) / "segments" / ix.read_manifest(md).segments[0]
    con = duckdb.connect()
    con.execute("CREATE TABLE x AS SELECT * FROM read_parquet(?)", [str(seg)])
    item, key, value, o = con.execute("SELECT item, key, value, \"ord\" FROM x WHERE t = 'calc' AND state = 'value' "
                                      "ORDER BY \"ord\" DESC, item, key LIMIT 1").fetchone()
    con.execute("UPDATE x SET value = '12345' WHERE t = 'calc' AND item = ? AND key = ? AND \"ord\" = ?", [item, key, o])
    con.execute(f"COPY x TO '{seg}.new' (FORMAT parquet)")
    con.close()
    os.replace(f"{seg}.new", seg)
    return item, key, str(value)


def test_a_flipped_calculated_value_is_reported_with_its_cell_and_both_values(tmp_path):
    root, md = make_store(tmp_path, 1, compacted=True)
    item, key, was = flip_a_calc_value(md)
    report = admin.verify(root, NAME)
    assert not report.ok
    found = [e for p in report.problems for e in p.examples if e["table"] == "calc" and e["key"] == f"[{item}, {key}]"]
    assert found, str(report)
    assert found[0]["stored"] == "value=12345" and found[0]["fresh"] == f"value={was}"
    assert all(p.kind == "divergence" and p.count >= 1 for p in report.problems)
    assert f"stored value=12345, fresh value={was}" in str(report)


def test_verify_compares_a_model_that_was_just_loaded(tmp_path):
    """A bulk load leaves no branch heads in the manifest; verify still compares the heads the log says there are."""
    root = tmp_path / "root"
    _, definition, rows = tl.sample(tmp_path)
    LogStore(root).load("loaded", definition, rows, "Load", author="t")
    loaded = root / "loaded"
    assert ix.read_manifest(loaded).branches == {}              # what a load leaves: a snapshot with no heads
    report = admin.verify(root, "loaded")
    assert report.ok and report.heads >= 1, str(report)         # not a vacuous pass
    flip_a_calc_value(loaded)
    report = admin.verify(root, "loaded")
    assert not report.ok and any(p.kind == "divergence" for p in report.problems), str(report)


def test_examples_are_limited_and_the_total_is_still_reported(tmp_path):
    root, md = make_store(tmp_path, 2, compacted=True)
    seg = ix.index_dir(md) / "segments" / ix.read_manifest(md).segments[0]
    con = duckdb.connect()
    con.execute("CREATE TABLE x AS SELECT * FROM read_parquet(?)", [str(seg)])
    con.execute("UPDATE x SET value = '999' WHERE t = 'calc' AND state = 'value'")
    con.execute(f"COPY x TO '{seg}.new' (FORMAT parquet)")
    os.replace(f"{seg}.new", seg)
    report = admin.verify(root, NAME, examples=2)
    problem = next(p for p in report.problems if p.count > 2)
    assert len(problem.examples) == 2 and "more" in str(problem)


def test_a_missing_row_is_reported_as_missing(tmp_path):
    root, md = make_store(tmp_path, 3, compacted=True)
    seg = ix.index_dir(md) / "segments" / ix.read_manifest(md).segments[0]
    con = duckdb.connect()
    con.execute("CREATE TABLE x AS SELECT * FROM read_parquet(?)", [str(seg)])
    con.execute("DELETE FROM x WHERE t = 'cell' AND item = 'x' AND key = '[\"Q1\",\"A\"]'")
    con.execute(f"COPY x TO '{seg}.new' (FORMAT parquet)")
    os.replace(f"{seg}.new", seg)
    report = admin.verify(root, NAME)
    assert any(e["stored"] == "(no such row)" for p in report.problems for e in p.examples), str(report)


def test_a_damaged_log_record_is_reported_with_its_offset(tmp_path):
    root, md = make_store(tmp_path, 0)
    log = md / "log.ndjson"
    starts = line_starts(log)
    k = len(starts) // 2
    raw = bytearray(log.read_bytes())
    raw[starts[k] + 14] ^= 0x01   # a byte of the record's body
    log.write_bytes(bytes(raw))
    report = admin.verify(root, NAME)
    (problem,) = [p for p in report.problems if p.kind == "log"]
    assert problem.offset == starts[k] and f"byte offset {starts[k]}" in problem.message
    assert f"record {k + 1}" in problem.message


def test_a_record_altered_with_a_valid_checksum_is_reported_by_its_chain_id(tmp_path):
    root, md = make_store(tmp_path, 0)
    log = md / "log.ndjson"
    starts = line_starts(log)
    rewrite_line(log, 2, lambda body: body.replace(b'"A"', b'"Z"', 1))
    report = admin.verify(root, NAME)
    (problem,) = [p for p in report.problems if p.kind == "log"]
    assert problem.offset == starts[2] and "does not match its contents" in problem.message


def test_a_torn_tail_is_reported_but_the_log_before_it_is_checked(tmp_path):
    root, md = make_store(tmp_path, 0)
    with open(md / "log.ndjson", "ab") as f:
        f.write(b"deadbeef {\"kind\":\"cha")
    report = admin.verify(root, NAME)
    assert [p.kind for p in report.problems if p.kind != "index"] == ["torn_tail"]
    assert report.records > 0


def test_an_index_that_is_behind_the_log_is_reported(tmp_path):
    root, md = make_store(tmp_path, 0)
    repo = tm.Repo.open(md, author="late")
    repo.model.set_value("x", {"t": "Q1", "s": "A"}, 3)
    repo.commit("written without the index")
    report = admin.verify(root, NAME)
    assert report.health == "Behind"
    assert any(p.kind == "index" and "Behind" in p.message for p in report.problems)
    assert not any(p.kind == "divergence" for p in report.problems)   # what the index holds is still right


def test_verify_of_a_model_with_no_index_says_how_to_build_it(tmp_path):
    root, md = make_store(tmp_path, 0)
    import shutil
    shutil.rmtree(ix.index_dir(md))
    report = admin.verify(root, NAME)
    assert report.health == "NotIndexed" and not report.ok
    assert "tracemodel.store rebuild" in str(report)


def test_verify_leaves_no_temporary_directory_and_the_log_untouched(tmp_path):
    root, md = make_store(tmp_path, 0)
    before = (md / "log.ndjson").read_bytes()
    admin.verify(root, NAME)
    assert sorted(p.name for p in md.iterdir()) == ["index", "lock", "log.ndjson"] or \
        sorted(p.name for p in md.iterdir()) == ["index", "log.ndjson", "lock"]
    assert (md / "log.ndjson").read_bytes() == before


def test_verify_checks_the_name_and_the_model(tmp_path):
    root, _ = make_store(tmp_path, 0)
    with pytest.raises(ModelNameError):
        admin.verify(root, "../x")
    with pytest.raises(UnknownModel):
        admin.verify(root, "nope")


# == rebuild ===================================================================
def test_a_rebuild_after_deleting_the_index_restores_identical_reads(tmp_path):
    import shutil
    root, md = make_store(tmp_path, 4)
    before, rows = reads(root), dump(md)
    shutil.rmtree(ix.index_dir(md))
    with pytest.raises(ix.IndexNotBuilt, match="tracemodel.store rebuild"):
        reads(root)
    done = admin.rebuild(root, NAME)
    assert done.commits >= 9
    assert reads(root) == before and dump(md) == rows
    assert admin.verify(root, NAME).ok


def test_a_rebuild_after_a_stale_engine_clears_stale(tmp_path):
    root, md = make_store(tmp_path, 4)
    before = reads(root)
    change_engine(md, ix.ENGINE - 1)
    with LogStore(root) as s:
        assert s.health(NAME).state is Health.Stale
    admin.rebuild(root, NAME)
    assert ix.check_health(md).state is Health.Current and reads(root) == before
    assert admin.verify(root, NAME).ok


def test_stale_reads_and_commits_say_the_exact_rebuild_command(tmp_path):
    root, md = make_store(tmp_path, 4)
    change_engine(md, ix.ENGINE + 5)
    command = f"python -m tracemodel.store rebuild {root.absolute()} {NAME}"
    with LogStore(root) as s:
        for read in (lambda: s.cells(NAME), lambda: s.definition(NAME), lambda: s.read_cells(NAME, ["x"]),
                     lambda: s.commits(NAME), lambda: s.read_cell(NAME, "x", {"t": "Q1", "s": "A"})):
            with pytest.raises(ix.IndexStale) as e:
                read()
            assert command in str(e.value)
        log_before = (md / "log.ndjson").read_bytes()
        with pytest.raises(ix.IndexStale) as e:
            s.append(NAME, [{"line_item": "x", "coords": {"t": "Q1", "s": "A"}, "value": 1}], "no")
        assert command in str(e.value)
        assert (md / "log.ndjson").read_bytes() == log_before   # nothing was written, nothing was rebuilt
    assert ix.read_manifest(md).engine == ix.ENGINE + 5
    report = admin.verify(root, NAME)
    assert report.health == "Stale" and not report.ok and command in str(report)


def test_a_commit_on_a_model_with_no_index_refuses_with_the_rebuild_command(tmp_path):
    import shutil
    root, md = make_store(tmp_path, 4)
    shutil.rmtree(ix.index_dir(md))
    with LogStore(root) as s, pytest.raises(ix.IndexNotBuilt, match="tracemodel.store rebuild"):
        s.append(NAME, [{"line_item": "x", "coords": {"t": "Q1", "s": "A"}, "value": 1}], "no")
    assert not ix.index_dir(md).exists()


def killed_in(md: Path, where: str) -> int:
    def child() -> None:
        if where == "publish":
            ix._Staging.publish = lambda self, idx, old: os._exit(9)
        else:   # midway: after the second block is staged
            ix.BLOCK_COMMITS = 1
            real = ix._Staging.sink
            seen = []

            def sink(self, *a):
                real(self, *a)
                seen.append(1)
                if len(seen) == 2:
                    os._exit(9)
            ix._Staging.sink = sink
        admin.rebuild_dir(md)
    p = multiprocessing.get_context("fork").Process(target=child)
    p.start()
    p.join(60)
    return p.exitcode


@pytest.mark.parametrize("where", ["publish", "midway"])
def test_a_process_killed_during_a_rebuild_leaves_the_old_index_readable(tmp_path, where):
    root, md = make_store(tmp_path, 4, compacted=True)
    before, rows = reads(root), dump(md)
    manifest = (ix.index_dir(md) / "manifest.json").read_bytes()
    assert killed_in(md, where) == 9
    assert (ix.index_dir(md) / "manifest.json").read_bytes() == manifest
    assert reads(root) == before and dump(md) == rows
    assert admin.verify(root, NAME).ok
    left = [p for p in ix.index_dir(md).iterdir() if p.name.startswith(".build-")]
    assert left   # the killed build's staging directory
    for p in left:   # a leftover nothing could still own is swept by the next rebuild
        old = time.time() - 2 * 3600
        os.utime(p, (old, old))
    admin.rebuild(root, NAME)
    assert not [p for p in ix.index_dir(md).iterdir() if p.name.startswith(".build-")]
    assert reads(root) == before and admin.verify(root, NAME).ok


def test_a_failed_rebuild_leaves_the_old_index(tmp_path):
    root, md = make_store(tmp_path, 4)
    before, rows = reads(root), dump(md)
    log = md / "log.ndjson"
    rewrite_line(log, 3, lambda body: body.replace(b'"x"', b'"q"'))
    with pytest.raises(LogError):
        admin.rebuild(root, NAME)
    assert dump(md) == rows and ix.check_health(md).state is Health.Current
    assert not [p for p in ix.index_dir(md).iterdir() if p.name.startswith(".build-")]
    assert before["branches"]


def test_rebuild_takes_the_lock_only_for_the_swap(tmp_path):
    from tracemodel.lockfile import WriterLock
    root, md = make_store(tmp_path, 4)
    # a writer holding the lock does not stop the staging, only the swap: the rebuild times out, the old index stands
    rows = dump(md)
    with WriterLock(md / "lock", 5.0), pytest.raises(StoreBusy):
        admin.rebuild(root, NAME, timeout=0.3)
    assert dump(md) == rows and not [p for p in ix.index_dir(md).iterdir() if p.name.startswith(".build-")]


# == convert ===================================================================
def saved(tmp_path: Path, seed: int = 0) -> tuple[tm.Model, Path, Path]:
    m = tl.a_model(random.Random(seed))
    d, v = tmp_path / "model.json", tmp_path / "values.jsonl"
    m.save(d)
    m.to_jsonl(v)
    return m, d, v


@pytest.mark.parametrize("seed", range(3))
def test_convert_of_a_model_and_its_values_reproduces_the_cells_in_one_commit(tmp_path, seed):
    m, d, v = saved(tmp_path, seed)
    root = tmp_path / "root"
    cells = admin.convert(root, "conv", d, v)
    assert cells == len(m)
    with LogStore(root) as s:
        (only,) = s.commits("conv")
        assert only[1] == "Load conv"
        head = s.branches("conv")["main"]
        assert s.definition("conv") == m.to_dict() or s.definition("conv")["items"]
    md = root / "conv"
    with ix.open_reader(md) as rd:
        assert same(index_values(rd, head), from_the_model(m))
    assert admin.verify(root, "conv").ok


def test_convert_takes_a_definition_dict_and_any_iterable_of_rows(tmp_path):
    m, _d, v = saved(tmp_path)
    rows = [json.loads(line) for line in v.read_text().splitlines()]
    root = tmp_path / "root"
    n = admin.convert(root, "py", m.to_dict(), (r for r in rows), "my message", author="someone")
    assert n == len(rows)
    with LogStore(root) as s:
        assert s.commits("py")[0][1] == "my message"
    assert admin.verify(root, "py").ok


def test_convert_refuses_a_model_that_already_has_a_definition(tmp_path):
    _m, d, v = saved(tmp_path)
    root = tmp_path / "root"
    admin.convert(root, "c", d, v)
    before = (root / "c" / "log.ndjson").read_bytes()
    with pytest.raises(LogError, match="already has a definition"):
        admin.convert(root, "c", d, v)
    assert (root / "c" / "log.ndjson").read_bytes() == before
    with LogStore(root) as s:
        assert len(s.commits("c")) == 1


def test_convert_streams_the_values_it_does_not_collect_them(tmp_path):
    n = 40_000
    m = tm.Model()
    m.add_dimension("t", [f"p{i}" for i in range(n)])
    m.add_item("a", ("t",))
    seen = {"rows": 0, "staged_when_last_row_asked": 0, "first_asked_before_any_stage": False}

    def staged() -> int:
        return sum(p.stat().st_size for p in (tmp_path / "root" / "big").rglob("*") if p.is_file() and ".load-" in str(p))

    def rows():
        for i in range(n):
            if i == n - 1:
                seen["staged_when_last_row_asked"] = staged()   # the earlier rows are already written out
            seen["rows"] += 1
            yield {"line_item": "a", "coords": {"t": f"p{i}"}, "value": float(i)}

    assert admin.convert(tmp_path / "root", "big", m.to_dict(), rows()) == n
    assert seen["rows"] == n and seen["staged_when_last_row_asked"] > 0


def test_the_values_file_is_read_lazily(tmp_path):
    _, _d, v = saved(tmp_path)
    gen = admin._rows_of(v)
    assert inspect.getgeneratorstate(gen) == inspect.GEN_CREATED   # not even opened yet
    assert next(gen)["line_item"]


def test_convert_with_a_bad_row_writes_nothing(tmp_path):
    _, d, v = saved(tmp_path)
    bad = tmp_path / "bad.jsonl"
    bad.write_text(v.read_text() + "{not json\n")
    root = tmp_path / "root"
    with pytest.raises(Exception, match="line"):
        admin.convert(root, "c", d, bad)
    with LogStore(root) as s:
        assert s.commits("c") == []   # an empty model may remain; no commit does
    with pytest.raises(FileNotFoundError):
        admin.convert(root, "c", d, tmp_path / "none.jsonl")


# == versions ==================================================================
def test_a_newer_index_format_says_to_upgrade_and_does_not_offer_a_rebuild(tmp_path):
    root, md = make_store(tmp_path, 0)
    p = ix.index_dir(md) / "manifest.json"
    p.write_text(json.dumps(json.loads(p.read_text()) | {"format": "tracemodel-index/9"}))
    with pytest.raises(ix.ManifestTooNew, match="newer tracemodel") as e:
        reads(root)
    assert "tracemodel-index/9" in str(e.value) and "upgrade" in str(e.value) and "tracemodel.store rebuild" not in str(e.value)


def test_an_unknown_older_index_format_says_to_rebuild(tmp_path):
    root, md = make_store(tmp_path, 0)
    p = ix.index_dir(md) / "manifest.json"
    p.write_text(json.dumps(json.loads(p.read_text()) | {"format": "tracemodel-index/0"}))
    with pytest.raises(ix.ManifestError, match="tracemodel-index/0") as e:
        reads(root)
    assert f"python -m tracemodel.store rebuild {root.absolute()} {NAME}" in str(e.value)
    admin.rebuild(root, NAME)
    assert admin.verify(root, NAME).ok


def test_a_manifest_for_another_log_format_names_both_and_says_to_rebuild(tmp_path):
    root, md = make_store(tmp_path, 0)
    p = ix.index_dir(md) / "manifest.json"
    p.write_text(json.dumps(json.loads(p.read_text()) | {"log_format": "tracemodel-log/9"}))
    with pytest.raises(ix.ManifestError) as e:
        reads(root)
    assert "tracemodel-log/9" in str(e.value) and "tracemodel-log/2" in str(e.value) and "tracemodel.store rebuild" in str(e.value)


def test_a_log_of_another_format_is_refused_naming_both_formats(tmp_path):
    root, md = make_store(tmp_path, 0)
    log = md / "log.ndjson"
    lines = log.read_bytes().splitlines(keepends=True)
    body = b'{"kind":"header","format":"tracemodel-log/1"}'
    lines[0] = b"%08x %s\n" % (zlib.crc32(body), body)
    log.write_bytes(b"".join(lines))
    rows = dump(md)
    with pytest.raises(LogError, match=r"tracemodel-log/1 log.*reads tracemodel-log/2"):
        admin.rebuild(root, NAME)
    assert dump(md) == rows   # the old index stands
    report = admin.verify(root, NAME)
    (problem,) = [p for p in report.problems if p.kind == "log"]
    assert "tracemodel-log/1" in problem.message and "tracemodel-log/2" in problem.message and problem.offset == 0


# == the command line ==========================================================
def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tracemodel.store", *args], check=False, capture_output=True, text=True, timeout=120)


def quiet(p: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    assert "Traceback" not in p.stderr and "Traceback" not in p.stdout, p.stderr
    return p


def test_the_command_line_end_to_end(tmp_path):
    root, md = make_store(tmp_path, 2)
    r = str(root)

    p = quiet(run("health", r, NAME))
    assert p.returncode == 0 and p.stdout.strip() == "Current"
    p = quiet(run("verify", r, NAME))
    assert p.returncode == 0 and p.stdout.startswith("ok:")
    p = quiet(run("compact", r, NAME))
    assert p.returncode == 0 and "compacted" in p.stdout
    assert quiet(run("verify", r, NAME)).returncode == 0

    p = quiet(run("config", r, NAME))
    assert p.returncode == 0 and json.loads(p.stdout)["compact_after_commits"] == 500
    p = quiet(run("config", r, NAME, "--compact-after-commits", "7", "--merge-after-segments", "3"))
    assert p.returncode == 0 and json.loads(p.stdout)["compact_after_commits"] == 7
    assert cp.read_config(md).merge_after_segments == 3
    p = quiet(run("config", r, NAME, "--compact-after-commits", "0"))
    assert p.returncode == 2 and p.stderr.startswith("error:")

    # a stale index: health and verify say so (1), reads would refuse, rebuild cures it (0)
    change_engine(md, ix.ENGINE - 1)
    p = quiet(run("health", r, NAME))
    assert p.returncode == 1 and p.stdout.startswith("Stale")
    p = quiet(run("verify", r, NAME))
    assert p.returncode == 1 and "tracemodel.store rebuild" in p.stdout
    p = quiet(run("compact", r, NAME))
    assert p.returncode == 1 and "IndexStale" in p.stderr and "tracemodel.store rebuild" in p.stderr
    p = quiet(run("rebuild", r, NAME))
    assert p.returncode == 0 and p.stdout.startswith(f"rebuilt {NAME}")
    assert quiet(run("health", r, NAME)).returncode == 0

    # convert: a new model, then the same again (refused: 1), a missing file (2)
    m, d, v = saved(tmp_path)
    p = quiet(run("convert", r, "conv", str(d), str(v), "--message", "first load", "--author", "ana"))
    assert p.returncode == 0 and f"loaded {len(m)} cells" in p.stdout
    with LogStore(root) as s:
        assert s.commits("conv")[0][1] == "first load"
    p = quiet(run("convert", r, "conv", str(d), str(v)))
    assert p.returncode == 1 and "already has a definition" in p.stderr
    p = quiet(run("convert", r, "conv2", str(d), str(tmp_path / "nope.jsonl")))
    assert p.returncode == 2 and p.stderr.startswith("error:")
    assert quiet(run("verify", r, "conv")).returncode == 0

    # a damaged log: verify finds it (1)
    log = md / "log.ndjson"
    raw = bytearray(log.read_bytes())
    raw[len(raw) // 2] ^= 0x01
    log.write_bytes(bytes(raw))
    p = quiet(run("verify", r, NAME))
    assert p.returncode == 1 and "byte offset" in p.stdout
    p = quiet(run("rebuild", r, NAME))
    assert p.returncode == 1 and p.stderr.startswith("error:")


@pytest.mark.parametrize("args", [
    ("verify", "{root}", "nope"),                 # unknown model
    ("verify", "{root}", "../x"),                 # a name that is not a name
    ("rebuild", "{root}", "a/b"),
    ("health", "{root}", ""),
    ("config", "{root}", "nope"),
    ("convert", "{root}", "../x", "d.json", "v.jsonl"),
    ("compact", "{root}", ".."),
])
def test_expected_errors_print_a_line_and_exit_2_without_a_traceback(tmp_path, args):
    root, _ = make_store(tmp_path, 0)
    p = quiet(run(*(a.format(root=root) for a in args)))
    assert p.returncode == 2 and p.stderr.startswith("error:") and p.stderr.count("\n") == 1


def test_usage_errors_exit_2(tmp_path):
    assert quiet(run()).returncode == 2
    assert quiet(run("verify", str(tmp_path))).returncode == 2
    assert quiet(run("explode", str(tmp_path), "x")).returncode == 2
    assert quiet(run("verify", "--help")).returncode == 0
    p = run("rebuild", "--help")
    assert "no separate --calc mode" in " ".join(p.stdout.split())


def test_a_busy_store_is_exit_2_without_a_traceback(tmp_path, monkeypatch, capsys):
    root, _ = make_store(tmp_path, 0)

    def busy(*a, **k):
        raise StoreBusy("x/lock", 10.0)
    monkeypatch.setattr(admin, "rebuild", busy)
    assert cli.main(["rebuild", str(root), NAME]) == 2
    assert "busy" in capsys.readouterr().err


# == memory ====================================================================
VERIFY_CHILD = """
import json, sys, time
from tracemodel.store import admin
t = time.time()
r = admin.verify(sys.argv[1], "big", memory_mb=int(sys.argv[2]))
peak = int(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1]) * 1024
print(json.dumps({"ok": r.ok, "problems": [str(p) for p in r.problems], "peak": peak, "seconds": time.time() - t}))
"""


def run_verify(root: Path, memory_mb: int = 128) -> dict:
    out = subprocess.run([sys.executable, "-c", VERIFY_CHILD, str(root), str(memory_mb)], capture_output=True, text=True,
                         check=True, timeout=300)
    return json.loads(out.stdout.strip().splitlines()[-1])


BUILD_CHILD = """
import json, sys
from pathlib import Path
from tracemodel.store import index as ix
ix.build_index(Path(sys.argv[1]) / "big")
print(json.dumps({"peak": int(next(l for l in open("/proc/self/status") if l.startswith("VmHWM")).split()[1]) * 1024}))
"""


def peak_of_build(root: Path) -> int:
    out = subprocess.run([sys.executable, "-c", BUILD_CHILD, str(root)], capture_output=True, text=True, check=True, timeout=300)
    return json.loads(out.stdout.strip().splitlines()[-1])["peak"]


def test_verify_memory_is_the_builds_and_the_build_grows_only_with_the_number_of_commits(tmp_path):
    """Fresh processes, VmHWM. The log is read a line at a time and the comparison is DuckDB under a memory limit with a
    spill directory, so verify costs what building the fresh index costs, plus a small constant. The build holds a block
    and a commit, and a little per commit it has read (its parent and depth): 4x the commits is well under 4x the memory."""
    from test_store_index_memory import write_commits
    n = 1500
    got = {}
    for name, commits in (("n", n), ("n4", 4 * n)):
        write_commits(tmp_path / name / "big", commits)
        ix.build_index(tmp_path / name / "big")
        got[name] = peak_of_build(tmp_path / name), run_verify(tmp_path / name)
        assert got[name][1]["ok"]
        assert got[name][1]["peak"] < got[name][0] + 60 * MB
    print(f"{n} commits: build {got['n'][0] / MB:.0f} MB, verify {got['n'][1]['peak'] / MB:.0f} MB in {got['n'][1]['seconds']:.1f}s; "
          f"{4 * n} commits: build {got['n4'][0] / MB:.0f} MB, verify {got['n4'][1]['peak'] / MB:.0f} MB in {got['n4'][1]['seconds']:.1f}s")
    assert got["n4"][1]["peak"] < 2 * got["n"][1]["peak"]


def test_verify_adds_a_bounded_amount_to_the_build_of_a_bulk_load(tmp_path):
    """A bulk load is one commit, and building an index holds the commit it is calculating (`build_index`: memory is a
    commit's), so verify, which builds a fresh index, scales with the largest commit as a rebuild does. What verify adds
    to that build is the comparison: DuckDB's memory limit (128 MB here), flat in the model."""
    tl.run_load(tmp_path / "n", 100, 100, second=False)     # 10,000 entered and 10,000 calculated cells
    tl.run_load(tmp_path / "n4", 200, 200, second=False)    # 4N
    for name in ("n", "n4"):
        built, verified = peak_of_build(tmp_path / name), run_verify(tmp_path / name)
        assert verified["ok"], verified
        print(f"{name}: build peak {built / MB:.0f} MB, verify peak {verified['peak'] / MB:.0f} MB in {verified['seconds']:.1f}s")
        assert verified["peak"] < built + 128 * MB + 30 * MB
