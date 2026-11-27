"""The derived index: built from a log, written as a tail, checked for health, read through in-memory DuckDB."""

import itertools
import json
import os
import random
import threading
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.errors import MissingValue, TraceModelError
from tracemodel.log import ROOT, LogFile, make_change, make_commit, make_ref, make_review
from tracemodel.ops import Op
from tracemodel.store import index as ix
from tracemodel.store.index import Health

TS, SS = ["Q1", "Q2", "Q3"], ["A", "B"]


def clock():
    ticks = itertools.count(1)
    return lambda: f"2026-01-01T10:{next(ticks) % 60:02d}:00+00:00"


# == building logs ===========================================================
def recorded(build) -> list[Op]:
    """The ops a function makes on a fresh model."""
    m = tm.Model()
    with m.recording() as ops:
        build(m)
    return list(ops)


def write_log(model_dir: Path, commits: list[list[Op]], branch: str = "main") -> list[str]:
    """A log of the given commits, written straight to the file: no model checks the ops, as for a log from elsewhere."""
    model_dir.mkdir(parents=True, exist_ok=True)
    records, last_change, parent, last_ref, ids = [], ROOT, ROOT, ROOT, []
    for i, ops in enumerate(commits):
        for op in ops:
            ch = make_change(last_change, op)
            records.append(ch)
            last_change = ch.id
        at = f"2026-01-01T00:00:{i:02d}+00:00"
        c = make_commit(parent, "a", at, f"c{i}", len(ops), last_change)
        r = make_ref(last_ref, branch, parent, c.id, "a", at)
        records += [c, r]
        parent, last_ref = c.id, r.id
        ids.append(c.id)
    LogFile(model_dir / "log.ndjson").append(records)
    return ids


def a_model(m: tm.Model) -> None:
    m.add_dimension("t", TS)
    m.add_dimension("s", SS)
    m.add_item("x", ("t", "s"))
    m.add_item("y", ("t", "s"))
    m.add_item("f", ("t", "s"), formula='lambda x: x["x"] + x["y"]')
    m.add_item("inv", ("t", "s"), formula='lambda x: 1 / x["x"]')
    m.add_item("h", ("t",), formula='lambda x: x["f"].sel(s="A") + x["f"].sel(s="B")')
    m.add_check("f_small", 'lambda x: x["f"] < 50', coords={"t": "Q2", "s": "B"})
    m.add_check("h_positive", 'lambda x: x["h"] > 0', coords={"t": "Q1"})


def random_history(path: Path, seed: int) -> tm.Repo:
    """A repo with values, nils, overrides, cell formulas, definition changes and a branch, from a seeded generator."""
    rng = random.Random(seed)
    repo = tm.Repo.open(path, author="rnd", clock=clock())
    a_model(repo.model)
    for t, s in itertools.product(TS, SS):
        for item in ("x", "y"):
            if rng.random() < 0.8:
                repo.model.set_value(item, {"t": t, "s": s}, rng.choice([0, 1, 2, 5, 9, 20, 40]), {"d": "load"})
    repo.commit("define")

    def step(i: int) -> None:
        m = repo.model
        for _ in range(rng.choice([1, 2, 3])):
            kind = rng.random()
            try:
                t, s = rng.choice(m.dimensions["t"].coords), rng.choice(SS)
                at = {"t": t, "s": s}
                if kind < 0.40:
                    m.set_value(rng.choice(["x", "y"]), at, rng.choice([0, 1, 3, 7, 40]), {"d": f"s{i}"})
                elif kind < 0.48:
                    m.set_value(rng.choice(["x", "y"]), at, tm.NIL, {"d": "nil"})
                elif kind < 0.58:
                    m.clear_value(rng.choice(["x", "y", "f"]), at)
                elif kind < 0.66:
                    m.set_value("f", at, rng.choice([3, 100]), {"d": "override"})
                elif kind < 0.76:
                    m.set_value("f", at, tm.Formula(f'lambda x: x["x"] * {rng.choice([3, 10])}'), {"d": "cell formula"})
                elif kind < 0.82 and "g" not in m.items:
                    m.add_item("g", ("t", "s"), formula='lambda x: x["f"] * 2')
                elif kind < 0.86 and "g" in m.items:
                    m.set_formula("g", f'lambda x: x["f"] + {rng.choice([1, 5])}')
                elif kind < 0.90 and "g" in m.items:
                    m.remove_item("g")
                elif kind < 0.94 and "Q4" not in m.dimensions["t"].coords:
                    m.add_coords("t", ["Q4"])
                elif kind < 0.97 and "Q4" in m.dimensions["t"].coords:
                    m.remove_coords("t", ["Q4"])
                else:
                    m.add_check("inv_small", 'lambda x: x["inv"] < 0.9', coords={"t": "Q1", "s": "A"}) \
                        if "inv_small" not in m.checks else m.remove_check("inv_small")
            except TraceModelError:
                continue
        if repo.status():
            repo.commit(f"step {i}")

    for i in range(3):
        step(i)
    repo.new_branch("alt")
    repo.checkout("alt")
    for i in range(3, 6):
        step(i)
    repo.checkout("main")
    for i in range(6, 9):
        step(i)
    return repo


# == reading the index, as of a head (the rule of the plan's KTD3) ===============
def ancestry(rd: ix.IndexReader, head: str) -> list[str]:
    parents = dict(rd.con.execute('SELECT id, parent FROM "commit"').fetchall())
    chain = []
    while head:
        chain.append(head)
        head = parents[head]
    return chain


def latest(rd: ix.IndexReader, table: str, part: str, head: str) -> list[tuple]:
    sql = (f'SELECT * EXCLUDE (rn, depth) FROM (SELECT x.*, k.depth, row_number() OVER (PARTITION BY {part} '
           f'ORDER BY k.depth DESC) AS rn FROM "{table}" x JOIN "commit" k ON x.commit = k.id '
           "WHERE list_contains(?, x.commit)) WHERE rn = 1")
    cur = rd.con.execute(sql, [ancestry(rd, head)])
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def index_values(rd: ix.IndexReader, head: str) -> dict:
    """Every cell's (state, value) as of `head`, from the index alone."""
    entered = {(r["item"], r["key"]): r for r in latest(rd, "cell", "item, key", head)}
    calc = {(r["item"], r["key"]): r for r in latest(rd, "calc", "item, key", head)}
    out = {}
    for k in {*entered, *calc}:
        e, c = entered.get(k), calc.get(k)
        value = json.loads(e["value"]) if e and e["value"] is not None else None
        if e and not e["cleared"] and not (isinstance(value, dict) and "formula" in value):
            out[k] = ("nil", None) if e["value"] is None else ("value", value)
        elif c and c["state"] == "value":
            out[k] = ("value", json.loads(c["value"]))
        elif c and c["state"] in ("nil", "error"):
            out[k] = (c["state"], None)
    return out


def from_the_model(m: tm.Model) -> dict:
    out = {}
    for item in m.items.values():
        for combo in itertools.product(*(m.dimensions[d].coords for d in item.dims)):
            k = (item.name, json.dumps(list(combo), separators=(",", ":")))
            entry = m._entries.get((item.name, combo))
            if entry is not None and entry.value is tm.NIL:
                out[k] = ("nil", None)
                continue
            try:
                out[k] = ("value", m.get(item.name, **dict(zip(item.dims, combo, strict=True))))
            except MissingValue:
                pass   # the index keeps no row for a missing cell, or a missing one
            except Exception:  # noqa: BLE001 - a formula can fail any way; the index stores it as an error
                out[k] = ("error", None)
    return out


def same(a: dict, b: dict) -> bool:
    if a.keys() != b.keys():
        return False
    for k, (sa, va) in a.items():
        sb, vb = b[k]
        if sa != sb or (sa == "value" and abs(va - vb) > 1e-9):
            return False
    return True


def tail_of(model_dir: Path) -> Path:
    (name,) = ix.read_manifest(model_dir).tails
    return ix.index_dir(model_dir) / name


# == the oracle ==============================================================
@pytest.mark.parametrize("seed", range(8))
def test_every_cell_as_of_every_branch_head_equals_the_repo(tmp_path, seed):
    repo = random_history(tmp_path, seed)
    assert set(repo.branches()) == {"main", "alt"}
    ix.build_index(tmp_path)
    assert ix.check_health(tmp_path).state is Health.Current
    with ix.open_reader(tmp_path) as rd:
        for branch in repo.branches():
            head = repo.head_of(branch)
            assert same(index_values(rd, head), from_the_model(repo.at(head))), (seed, branch)
        for commit in repo.log():   # and every commit on main: the state as of a past commit
            assert same(index_values(rd, commit.id), from_the_model(repo.at(commit.id))), (seed, commit.short)


def test_one_row_per_cell_per_commit(tmp_path):
    random_history(tmp_path, 3)
    ix.build_index(tmp_path)
    with ix.open_reader(tmp_path) as rd:
        for table, keys in (("cell", "item, key"), ("calc", "item, key"), ("check_run", "check_id, run_key")):
            dup = rd.con.execute(f'SELECT count(*) FROM (SELECT 1 FROM "{table}" GROUP BY {keys}, commit HAVING count(*) > 1)').fetchone()
            assert dup[0] == 0, table


# == the rows ================================================================
def test_every_op_kind_makes_its_rows(tmp_path):
    def first(m):
        a_model(m)
        m.set_value("x", {"t": "Q1", "s": "A"}, 2.0, {"d": "src"})
        m.set_value("y", {"t": "Q1", "s": "A"}, 3.0)
        m.set_value("x", {"t": "Q2", "s": "A"}, tm.NIL)
        m.set_value("y", {"t": "Q3", "s": "B"}, tm.Formula('lambda x: x["x"] * 4'))

    def second(m):
        m.update_dimension("s", description="sites")
        m.add_coords("t", ["Q4"])
        m.add_item("z", ("t",), formula='lambda x: x["x"].sel(s="A") + 1')
        m.set_formula("f", 'lambda x: x["x"] * x["y"]')
        m.update_item("x", description="entered input")
        m.remove_check("h_positive")
        m.clear_value("y", {"t": "Q1", "s": "A"})
        m.set_value("x", {"t": "Q1", "s": "A"}, 5.0)

    def third(m):
        m.remove_coords("t", ["Q4"])
        m.remove_item("z")
        m.add_dimension("u", ["U1"])
        m.remove_dimension("u")

    # replay the first two commits' definitions so the later ops are recorded against the right state
    m = tm.Model()
    ops = []
    for build in (first, second, third):
        with m.recording() as got:
            build(m)
        ops.append(list(got))
    ids = write_log(tmp_path, ops)
    ix.build_index(tmp_path)
    with ix.open_reader(tmp_path) as rd:
        q = lambda sql, *p: rd.con.execute(sql, list(p)).fetchall()
        assert [r[0] for r in q('SELECT parent FROM "commit" ORDER BY ordinal')] == [ROOT, ids[0], ids[1]]
        assert [r[0] for r in q('SELECT depth FROM "commit" ORDER BY ordinal')] == [1, 2, 3]
        assert q('SELECT author, message, "count" FROM "commit" WHERE ordinal = 1')[0][:2] == ("a", "c0")
        assert [r[0] for r in q('SELECT name FROM ref_move')] == ["main"] * 3
        defs = q('SELECT kind, name, removed FROM definition ORDER BY commit, n')
        assert ("dimension", "t", False) in defs and ("item", "f", False) in defs and ("check", "h_positive", False) in defs
        assert ("check", "h_positive", True) in defs and ("item", "z", True) in defs and ("dimension", "u", True) in defs
        # a value, a nil, a cleared value, and a cell formula
        cell = {(r[0], r[1], r[4]): r for r in q('SELECT item, key, value, source, commit, cleared FROM "cell"')}
        assert cell[("x", '["Q1","A"]', ids[0])][2:4] == ("2.0", '{"d":"src"}')
        assert cell[("x", '["Q2","A"]', ids[0])][2] is None and cell[("x", '["Q2","A"]', ids[0])][5] is False   # nil
        assert json.loads(cell[("y", '["Q3","B"]', ids[0])][2])["formula"].startswith("lambda x:")
        assert cell[("y", '["Q1","A"]', ids[1])][5] is True                                                    # cleared
        # calculated values, with the commit that changed them; a removed item's cells go missing
        calcs = {(r[0], r[1], r[4]): (r[2], r[3]) for r in q('SELECT item, key, state, value, commit FROM calc')}
        assert calcs[("f", '["Q1","A"]', ids[0])] == ("value", "5.0")
        assert calcs[("f", '["Q1","A"]', ids[1])] == ("missing", None)   # y was cleared
        assert calcs[("z", '["Q1"]', ids[1])] == ("value", "6.0")
        assert calcs[("z", '["Q1"]', ids[2])] == ("missing", None)       # z was removed
        # edges say what the destination reads; a check run is recorded when it fails
        reads = {(r[0], r[1]) for r in q("SELECT src_item, src_key FROM edge WHERE dst_kind = 'cell' AND dst_item = 'f' "
                                          "AND dst_key = '[\"Q1\",\"A\"]' AND commit = ?", ids[0])}
        assert reads == {("x", '["Q1","A"]'), ("y", '["Q1","A"]')}
        assert q("SELECT count(*) FROM edge WHERE dst_kind = 'check' AND dst_item = 'f_small'")[0][0] > 0
        runs = q("SELECT check_id, passed, why, commit FROM check_run WHERE check_id = 'f_small' ORDER BY commit")
        assert runs and runs[-1][1] is False and "no value" in runs[-1][2]


def test_reviews_and_ref_moves_become_rows(tmp_path):
    ids = write_log(tmp_path, [recorded(a_model)])
    file = LogFile(tmp_path / "log.ndjson")
    records = file.read()
    last_ref = [r for r in records if r.kind == "ref"][-1].id
    file.append([make_ref(last_ref, "alt", ROOT, ids[0], "a", "2026-02-01T00:00:00+00:00", "branch"),
                 make_review(ROOT, "alt", "value:x[t=Q1, s=A]", "accept", "boss", "2026-02-01T00:00:01+00:00", ids[0], "ok")])
    manifest = ix.build_index(tmp_path)
    assert manifest.branches == {"main": ids[0], "alt": ids[0]}
    with ix.open_reader(tmp_path) as rd:
        assert rd.con.execute("SELECT name, target FROM ref_move ORDER BY ordinal").fetchall() == [("main", ids[0]), ("alt", ids[0])]
        assert rd.con.execute("SELECT branch, action, actor, head, note FROM review").fetchall() == [("alt", "accept", "boss", ids[0], "ok")]


def test_a_commit_with_approval_info_keeps_it(tmp_path):
    ops = recorded(a_model)
    model_dir = tmp_path
    model_dir.mkdir(exist_ok=True)
    changes, last = [], ROOT
    for op in ops:
        ch = make_change(last, op)
        changes.append(ch)
        last = ch.id
    c = make_commit(ROOT, "a", "2026-01-01T00:00:00+00:00", "approved", len(ops), last, {"approved": True})
    LogFile(model_dir / "log.ndjson").append([*changes, c])
    ix.build_index(model_dir)
    with ix.open_reader(model_dir) as rd:
        assert json.loads(rd.con.execute('SELECT info FROM "commit"').fetchone()[0]) == {"approved": True}


# == the tail: what a reader trusts ==============================================
@pytest.fixture
def built(tmp_path):
    random_history(tmp_path, 1)
    ix.build_index(tmp_path)
    return tmp_path


def snapshot(model_dir: Path) -> dict:
    with ix.open_reader(model_dir) as rd:
        head = rd.con.execute('SELECT id FROM "commit" ORDER BY ordinal DESC LIMIT 1').fetchone()[0]
        return index_values(rd, head)


def test_a_block_with_no_marker_is_ignored(built):
    before = snapshot(built)
    seq = ix.read_manifest(built).last_seq
    row = {"b": seq + 1, "t": "cell", "item": "x", "key": '["Q1","A"]', "value": 12345, "source": None,
           "commit": "ghost", "cleared": False}
    with open(tail_of(built), "ab") as f:
        f.write(json.dumps(row).encode() + b"\n")   # a block whose marker was never written
    assert snapshot(built) == before
    assert ix.check_health(built).state is Health.Current   # the log has nothing the index lacks


def test_a_cut_short_last_line_is_ignored(built):
    before = snapshot(built)
    with open(tail_of(built), "ab") as f:
        f.write(b'{"b":99,"t":"cell","item":"x","key":"[\\"Q1')   # cut short: no newline
    assert snapshot(built) == before
    assert ix.check_health(built).state is Health.Current


def test_a_block_that_fails_its_checksum_is_absent_and_the_index_is_behind(built):
    tail = tail_of(built)
    lines = tail.read_bytes().splitlines(keepends=True)
    marker_at = [i for i, line in enumerate(lines) if line.startswith(b'{"t":"marker"')]
    assert len(marker_at) >= 1
    row = next(i for i, line in enumerate(lines) if b'"t":"calc"' in line and i < marker_at[-1])
    lines[row] = lines[row].replace(b'"calc"', b'"cell"', 1) if b'"cell"' not in lines[row] else lines[row] + b" "
    tail.write_bytes(b"".join(lines))
    report = ix.check_health(built)
    assert report.state is Health.Behind and "does not match its marker" in report.reason
    with ix.open_reader(built) as rd:   # reads still answer, from the blocks that hold
        assert rd.report.state is Health.Behind


def test_a_marker_that_survived_over_missing_rows_is_behind(built):
    tail = tail_of(built)
    lines = tail.read_bytes().splitlines(keepends=True)
    del lines[0]   # a power loss kept the marker and lost the data before it
    tail.write_bytes(b"".join(lines))
    report = ix.check_health(built)
    assert report.state is Health.Behind
    assert report.valid_seq == 0


def test_a_damaged_last_block_leaves_the_blocks_before_it(tmp_path, monkeypatch):
    random_history(tmp_path, 5)
    monkeypatch.setattr(ix, "BLOCK_COMMITS", 1)
    manifest = ix.build_index(tmp_path)
    assert manifest.last_seq > 2
    tail = tail_of(tmp_path)
    lines = tail.read_bytes().splitlines(keepends=True)
    last_rows = max(i for i, line in enumerate(lines) if not line.startswith(b'{"t":"marker"'))
    lines[last_rows] = lines[last_rows].replace(b'"t":"', b'"t":"x', 1)   # the final block's data no longer matches its marker
    tail.write_bytes(b"".join(lines))
    report = ix.check_health(tmp_path)
    assert report.state is Health.Behind and report.valid_seq == manifest.last_seq - 1


# == the manifest ============================================================
@pytest.mark.parametrize("bad", ["../log.ndjson", "/etc/passwd", "http://example.com/x.parquet", "sub/seg-000001.parquet",
                                 "seg-1.parquet", "tail-000001.ndjson", "..", "", "seg-000001.parquet/../../log.ndjson"])
def test_a_manifest_naming_anything_but_a_bare_file_is_refused_before_a_file_is_touched(built, bad):
    log = built / "log.ndjson"
    before = log.read_bytes()
    listed = ix.index_dir(built) / ix.read_manifest(built).tails[0]
    data = ix.read_manifest(built).to_data() | {"segments": [bad]}
    (ix.index_dir(built) / "manifest.json").write_text(json.dumps(data))
    with pytest.raises(ix.ManifestError):
        ix.open_reader(built)
    with pytest.raises(ix.ManifestError):
        ix.check_health(built)
    with pytest.raises(ix.ManifestError):
        ix.delete_unlisted(built, ix.Manifest(segments=[bad]))
    assert log.read_bytes() == before and listed.exists()


def test_a_tail_named_like_a_segment_is_refused(built):
    data = ix.read_manifest(built).to_data() | {"tails": ["seg-000001.parquet"]}
    (ix.index_dir(built) / "manifest.json").write_text(json.dumps(data))
    with pytest.raises(ix.ManifestError):
        ix.open_reader(built)


def test_a_rebuild_replaces_a_manifest_that_cannot_be_trusted_and_touches_nothing_else(built):
    log = built / "log.ndjson"
    before = log.read_bytes()
    data = ix.read_manifest(built).to_data() | {"segments": ["../log.ndjson"]}
    (ix.index_dir(built) / "manifest.json").write_text(json.dumps(data))
    ix.build_index(built)
    assert log.read_bytes() == before
    assert ix.check_health(built).state is Health.Current


def test_an_unknown_format_version_is_a_clear_error(built):
    path = ix.index_dir(built) / "manifest.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps(data | {"format": "tracemodel-index/9"}))
    with pytest.raises(ix.ManifestError, match="tracemodel-index/9"):
        ix.open_reader(built)


def test_a_symlinked_tail_is_refused(built):
    tail = tail_of(built)
    other = built / "elsewhere.ndjson"
    other.write_bytes(tail.read_bytes())
    tail.unlink()
    tail.symlink_to(other)
    with pytest.raises(ix.ManifestError, match="symbolic link"):
        ix.open_reader(built)


def test_a_manifest_replaced_during_reads_is_read_whole(built):
    old = ix.read_manifest(built)
    new = ix.Manifest.from_data(old.to_data() | {"last_commit": "later", "offset": old.offset})
    seen, stop = set(), threading.Event()

    def swap():
        for i in itertools.count():
            if stop.is_set():
                return
            ix.write_manifest(built, new if i % 2 else old)

    t = threading.Thread(target=swap)
    t.start()
    try:
        for _ in range(300):
            seen.add(ix.read_manifest(built).last_commit)
    finally:
        stop.set()
        t.join()
    assert seen <= {old.last_commit, "later"}


def test_the_manifest_is_written_through_a_temporary_file_and_replaced(built, monkeypatch):
    calls = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (calls.append((Path(a).name, Path(b).name)), real(a, b))[1])
    ix.write_manifest(built, ix.read_manifest(built))
    assert calls and calls[0][1] == "manifest.json" and calls[0][0].endswith(".tmp")
    assert not [p for p in ix.index_dir(built).iterdir() if p.name.endswith(".tmp")]


def test_the_manifest_carries_what_a_writer_needs(built):
    repo = tm.Repo.open(built, author="rnd")
    m = ix.read_manifest(built)
    assert m.format == ix.FORMAT and m.engine == ix.ENGINE and m.log_format == "tracemodel-log/2"
    assert m.offset == (built / "log.ndjson").stat().st_size and m.segments == [] and len(m.tails) == 1
    assert m.branches == {b: repo.head_of(b) for b in repo.branches()}
    assert m.last_commit == [r.id for r in repo._log.records if r.kind == "commit"][-1]
    assert m.commits == sum(r.kind == "commit" for r in repo._log.records)
    assert m.config == ix.DEFAULT_CONFIG
    log = repo._log
    assert (m.last_change, m.last_ref, m.last_review) == (log.last("change"), log.last("ref"), log.last("review"))


# == the guard ================================================================
@pytest.mark.parametrize("src", ["lambda x: __import__('os').system('true')", "lambda x: open('/etc/hostname').read()",
                                 "lambda x: x.__class__"])
def test_a_cell_formula_that_imports_or_opens_a_file_arrives_through_the_log_and_is_that_cells_error(tmp_path, src):
    ops = recorded(lambda m: (a_model(m), m.set_value("x", {"t": "Q1", "s": "A"}, 2.0), m.set_value("y", {"t": "Q1", "s": "A"}, 3.0)))
    ops.append(Op("value.set", {"item": "x", "coords": {"t": "Q2", "s": "A"}}, None, {"formula": src, "source": None}))
    write_log(tmp_path, [ops])
    ix.build_index(tmp_path)
    with ix.open_reader(tmp_path) as rd:
        row = rd.con.execute("SELECT state, error FROM calc WHERE item = 'x' AND key = '[\"Q2\",\"A\"]'").fetchall()
        assert len(row) == 1 and row[0][0] == "error" and row[0][1]
        # a cell that reads it is an error too, never a missing value; the cells that do not are calculated
        reads_it = rd.con.execute("SELECT state, error FROM calc WHERE item = 'f' AND key = '[\"Q2\",\"A\"]'").fetchone()
        assert reads_it[0] == "error" and "refused" in reads_it[1]
        assert rd.con.execute("SELECT state, value FROM calc WHERE item = 'f' AND key = '[\"Q1\",\"A\"]'").fetchone() == ("value", "5.0")


def test_an_item_formula_that_imports_arrives_through_the_log_and_is_that_items_error(tmp_path):
    ops = recorded(lambda m: (a_model(m), m.set_value("x", {"t": "Q1", "s": "A"}, 2.0), m.set_value("y", {"t": "Q1", "s": "A"}, 3.0)))
    ops.append(Op("item.add", "evil", None, {"name": "evil", "dims": ["t"], "dtype": "float",
                                             "formula": "lambda x: __import__('os').getcwd()"}))
    ids = write_log(tmp_path, [ops])
    ix.build_index(tmp_path)   # the index is built; it does not raise as loading the definition into a model does
    with ix.open_reader(tmp_path) as rd:
        rows = rd.con.execute("SELECT key, state, error FROM calc WHERE item = 'evil' ORDER BY key").fetchall()
        assert [r[0] for r in rows] == ['["Q1"]', '["Q2"]', '["Q3"]'] and {r[1] for r in rows} == {"error"}
        assert "DefinitionError" in rows[0][2]
        d = rd.con.execute("SELECT error, commit, removed FROM definition WHERE name = 'evil'").fetchall()
        assert d == [(rows[0][2], ids[0], False)]
        # the rest of the model is calculated as usual
        assert rd.con.execute("SELECT state, value FROM calc WHERE item = 'f' AND key = '[\"Q1\",\"A\"]'").fetchone() == ("value", "5.0")
        assert rd.con.execute("SELECT count(*) FROM calc WHERE item = 'inv' AND state = 'value'").fetchone()[0] == 1


# == health ===================================================================
def test_no_manifest_is_not_indexed(tmp_path):
    write_log(tmp_path, [recorded(a_model)])
    report = ix.check_health(tmp_path)
    assert report.state is Health.NotIndexed
    with pytest.raises(ix.IndexNotBuilt):
        report.require_current()
    with pytest.raises(ix.IndexNotBuilt):
        ix.open_reader(tmp_path)


def test_a_log_with_a_commit_past_the_tail_is_behind(tmp_path):
    repo = tm.Repo.open(tmp_path, author="a", clock=clock())
    a_model(repo.model)
    repo.commit("one")
    ix.build_index(tmp_path)
    assert ix.check_health(tmp_path).state is Health.Current
    repo.model.set_value("x", {"t": "Q1", "s": "A"}, 1.0)
    repo.commit("two")
    report = ix.check_health(tmp_path)
    assert report.state is Health.Behind and "past the index" in report.reason
    with pytest.raises(ix.IndexBehind):
        report.require_current()
    with ix.open_reader(tmp_path) as rd:   # a reader still answers, with what the index has
        assert rd.report.state is Health.Behind
        assert rd.con.execute('SELECT count(*) FROM "commit"').fetchone()[0] == 1
    ix.build_index(tmp_path)
    assert ix.check_health(tmp_path).state is Health.Current


def test_a_log_that_was_replaced_is_behind(tmp_path):
    write_log(tmp_path, [recorded(a_model)])
    ix.build_index(tmp_path)
    (tmp_path / "log.ndjson").unlink()
    write_log(tmp_path, [recorded(lambda m: (a_model(m), m.set_value("x", {"t": "Q1", "s": "A"}, 1.0)))])
    assert ix.check_health(tmp_path).state is Health.Behind


def test_another_engine_version_is_stale(built, monkeypatch):
    assert ix.check_health(built).state is Health.Current
    monkeypatch.setattr(ix, "ENGINE", ix.ENGINE + 1)
    report = ix.check_health(built)
    assert report.state is Health.Stale
    with pytest.raises(ix.IndexStale):
        report.require_current()
    ix.build_index(built)
    assert ix.check_health(built).state is Health.Current


def test_an_empty_log_is_indexed_and_current(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    manifest = ix.build_index(tmp_path)
    assert manifest.offset == 0 and manifest.commits == 0
    assert ix.check_health(tmp_path).state is Health.Current
    with ix.open_reader(tmp_path) as rd:
        assert rd.con.execute('SELECT count(*) FROM "commit"').fetchone()[0] == 0


def test_with_the_index_deleted_opening_says_not_indexed_and_a_rebuild_restores_it(tmp_path):
    """AE4"""
    repo = random_history(tmp_path, 2)
    ix.build_index(tmp_path)
    head = repo.head
    with ix.open_reader(tmp_path) as rd:
        before = index_values(rd, head)
    import shutil
    shutil.rmtree(ix.index_dir(tmp_path))
    assert ix.check_health(tmp_path).state is Health.NotIndexed
    with pytest.raises(ix.IndexNotBuilt):
        ix.open_reader(tmp_path)
    ix.build_index(tmp_path)
    assert ix.check_health(tmp_path).state is Health.Current
    with ix.open_reader(tmp_path) as rd:
        after = index_values(rd, head)
    assert after == before and same(after, from_the_model(repo.at(head)))


def test_a_rebuild_removes_what_the_new_manifest_does_not_list(built):
    old_tail = tail_of(built)
    (ix.index_dir(built) / "tail-000099.ndjson").write_bytes(b"leftover")
    (ix.index_dir(built) / "segments" / "seg-000007.parquet").write_bytes(b"leftover")
    (ix.index_dir(built) / "manifest.json.1.tmp").write_bytes(b"{}")
    manifest = ix.build_index(built)
    names = sorted(p.name for p in ix.index_dir(built).rglob("*") if p.is_file())
    assert names == sorted(["manifest.json", *manifest.tails])
    assert not old_tail.exists() and manifest.tails != [old_tail.name]


# == the reader ===============================================================
def test_the_reader_makes_no_database_file_and_files_are_owner_only(built):
    with ix.open_reader(built):
        pass
    assert not [p for p in built.rglob("*") if p.suffix in (".duckdb", ".db", ".wal")]
    assert (ix.index_dir(built).stat().st_mode & 0o777) == 0o700
    assert (ix.index_dir(built) / "segments").stat().st_mode & 0o777 == 0o700
    for p in (tail_of(built), ix.index_dir(built) / "manifest.json"):
        assert p.stat().st_mode & 0o777 == 0o600


def test_the_reader_cannot_reach_outside_the_index(built, tmp_path_factory):
    secret = tmp_path_factory.mktemp("elsewhere") / "secret.json"
    secret.write_text('{"a": 1}\n')
    with ix.open_reader(built) as rd:
        for sql in (f"SELECT * FROM read_json('{secret}')", "SELECT * FROM read_json('http://example.com/x.json')",
                    f"COPY (SELECT 1) TO '{built}/out.csv'", "INSTALL httpfs", "LOAD httpfs",
                    "SET enable_external_access = true"):
            with pytest.raises(duckdb.Error):
                rd.con.execute(sql)
    assert not (built / "out.csv").exists()


def test_values_reach_the_reader_as_parameters(built):
    nasty = "x'; DROP VIEW \"cell\"; --"
    with ix.open_reader(built) as rd:
        assert rd.con.execute('SELECT count(*) FROM "cell" WHERE item = ?', [nasty]).fetchone()[0] == 0
        assert rd.con.execute('SELECT count(*) FROM "cell"').fetchone()[0] > 0


def test_a_segment_listed_in_the_manifest_is_read_with_the_tail(built):
    """A segment (U5 writes them) is one Parquet file of rows with the same columns; the reader unions it with the tail."""
    model_dir = built
    before = snapshot(model_dir)
    manifest = ix.read_manifest(model_dir)
    tail = tail_of(model_dir)
    seg = ix.index_dir(model_dir) / "segments" / "seg-000001.parquet"
    spec = ", ".join(f"'{c}': '{ix.COLUMN_TYPES.get(c, 'VARCHAR')}'" for c in ("b", "t", *ix.COLUMNS))
    con = duckdb.connect()
    con.execute(f"COPY (SELECT * EXCLUDE (b) FROM read_json('{tail}', format='newline_delimited', columns={{{spec}}}) "
                f"WHERE t <> 'marker') TO '{seg}' (FORMAT parquet)")
    con.close()
    new_tail = ix.index_dir(model_dir) / "tail-000002.ndjson"
    with ix.TailWriter(new_tail, manifest.last_seq) as w:
        w.append_block([], manifest.offset, manifest.last_commit, "")   # an empty block after the segment
    data = manifest.to_data() | {"segments": [seg.name], "tails": [new_tail.name]}
    ix.write_manifest(model_dir, ix.Manifest.from_data(data))
    assert snapshot(model_dir) == before


def test_a_tail_written_block_by_block_reads_the_same_as_the_build(tmp_path, monkeypatch):
    repo = random_history(tmp_path, 4)
    monkeypatch.setattr(ix, "BLOCK_COMMITS", 1)
    manifest = ix.build_index(tmp_path)
    assert manifest.last_seq > 3
    assert ix.scan_tails([tail_of(tmp_path)]).valid_seq == manifest.last_seq
    with ix.open_reader(tmp_path) as rd:
        assert same(index_values(rd, repo.head), from_the_model(repo.at(repo.head)))


def test_the_log_is_verified_while_it_is_indexed(tmp_path):
    write_log(tmp_path, [recorded(a_model)])
    raw = (tmp_path / "log.ndjson").read_bytes()
    lines = raw.splitlines(keepends=True)
    # a record altered with a valid checksum: the chain no longer matches
    import zlib
    body = lines[1][9:-1].replace(b"Q1", b"Q9", 1)
    lines[1] = b"%08x %s\n" % (zlib.crc32(body), body)
    (tmp_path / "log.ndjson").write_bytes(b"".join(lines))
    with pytest.raises(Exception, match="doesn't match its contents"):
        ix.build_index(tmp_path)
    assert not list(ix.index_dir(tmp_path).glob("tail-*"))   # nothing half-built is left
