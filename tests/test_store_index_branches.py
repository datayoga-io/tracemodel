"""The index agrees with the repo on random histories that branch and add or remove a coordinate on either line."""

import pytest

duckdb = pytest.importorskip("duckdb")

from test_store_index import from_the_model, index_values, random_history, same

from tracemodel.log import FORMAT as LOG_FORMAT
from tracemodel.log import _line
from tracemodel.store import index as ix
from tracemodel.store.index import Health

SEEDS = sorted({*range(16), 22, 25, 29, 36, 40, 44, 49, 60, 67, 70, 80})


def check_seed(path, seed):
    repo = random_history(path, seed)
    ix.build_index(path)
    assert ix.check_health(path).state is Health.Current
    with ix.open_reader(path) as rd:
        heads = {repo.head_of(b) for b in repo.branches()}
        commits = heads | {c.id for c in repo.log()} | {c.id for c in repo.log("alt")}
        for commit in sorted(commits):
            assert same(index_values(rd, commit), from_the_model(repo.at(commit))), (seed, commit[:8])


@pytest.mark.parametrize("seed", SEEDS)
def test_every_commit_on_both_lines_equals_the_repo(tmp_path, seed):
    check_seed(tmp_path, seed)


def test_an_empty_log_indexes_as_current_and_reads_as_empty(tmp_path):
    (tmp_path / "log.ndjson").write_bytes(_line({"kind": "header", "format": LOG_FORMAT}))
    ix.build_index(tmp_path)
    assert ix.check_health(tmp_path).state is Health.Current
    with ix.open_reader(tmp_path) as rd:
        assert rd.con.execute('SELECT count(*) FROM "commit"').fetchone()[0] == 0
        assert rd.con.execute("SELECT count(*) FROM cell").fetchone()[0] == 0
