"""apply: a batch of ops, committed through Repo, all or nothing."""

import json

import pytest

import tracemodel as tm

pytest.importorskip("mcp")

from tracemodel.mcp.authorize import Denied
from tracemodel.mcp.server import Options, build_server

SRC = {"document": "Report", "page": 3}

DIM = {"kind": "dimension.add", "key": "period", "new": {"name": "period", "coords": ["P1", "P2"]}}
ITEM = {"kind": "item.add", "key": "revenue", "new": {"name": "revenue", "dims": ["period"], "dtype": "float"}}
VALUE = {"kind": "value.set", "key": {"item": "revenue", "coords": {"period": "P1"}},
         "new": {"value": 100.0, "source": SRC}}
CHECK = {"kind": "check.set", "key": "POSITIVE",
         "new": {"id": "POSITIVE", "coords": {"period": ["P1"]}, "expect": "lambda revenue: revenue > 0"}}


def text(result):
    assert not result.is_error, result.content
    return result.content[0].text


def error(result):
    assert result.is_error
    return result.content[0].text


@pytest.fixture
def repo():
    return tm.Repo.memory("agent")


@pytest.fixture
def conn(connect, repo):
    c = connect(build_server(repo))
    c.repo = repo
    return c


def test_a_batch_is_one_commit_and_shows_up_in_describe(conn):
    out = text(conn.call("apply", ops=[DIM, ITEM, VALUE], message="start a revenue model"))
    assert out.startswith("committed ") and "3 changes" in out and "value.set value:revenue[period=P1]" in out
    commits = conn.repo.log()
    assert len(commits) == 1 and commits[0].message == "start a revenue model" and commits[0].author == "agent"
    assert "revenue (period) float" in text(conn.call("describe"))
    assert conn.repo.model.get("revenue", period="P1") == 100.0


def test_a_commit_is_by_the_author_and_self_approved(conn):
    text(conn.call("apply", ops=[DIM, ITEM, VALUE], message="m"))
    assert conn.repo.approved_by("revenue", period="P1") == "agent"


def test_an_invalid_op_commits_nothing(conn):
    bad = VALUE | {"key": {"item": "revenue", "coords": {"period": "P9"}}}
    out = error(conn.call("apply", ops=[DIM, ITEM, bad], message="m"))
    assert "op 3 of 3" in out and "nothing was committed" in out and "P9" in out
    assert conn.repo.log() == [] and conn.repo.status() == [] and "revenue" not in conn.repo.model.items
    assert text(conn.call("apply", ops=[DIM, ITEM], message="again")).startswith("committed")  # and the repo still works


@pytest.mark.parametrize("ops, hint", [
    ([], "list of ops"),
    ([{"key": "x"}], "op 1 is not an op"),
    ([{"kind": "nope.add", "key": "x"}], "op 1 is not an op"),
    (["item.add"], "valid dictionary"),  # the SDK's own schema check
])
def test_a_malformed_batch_is_refused_with_a_pointer_to_the_shapes(conn, ops, hint):
    assert hint in error(conn.call("apply", ops=ops, message="m"))


def test_a_message_is_required(conn):
    assert "message" in error(conn.call("apply", ops=[DIM], message="  "))
    assert conn.repo.log() == []


def build_checked(conn):
    text(conn.call("apply", ops=[DIM, ITEM, VALUE, CHECK], message="model with a check"))


def test_a_batch_that_breaks_a_passing_check_is_refused_and_discarded(conn):
    build_checked(conn)
    breaks = VALUE | {"new": {"value": -5.0, "source": SRC}}
    out = error(conn.call("apply", ops=[breaks], message="bad number"))
    assert "POSITIVE[period=P1]" in out and "nothing was committed" in out
    assert conn.repo.model.get("revenue", period="P1") == 100.0 and len(conn.repo.log()) == 1


def test_a_model_that_already_fails_can_still_be_edited(conn):
    build_checked(conn)
    conn.repo.model.set_value("revenue", {"period": "P1"}, -1.0, SRC)  # a failure made outside the server
    conn.repo.commit("a failing value")
    other = {"kind": "value.set", "key": {"item": "revenue", "coords": {"period": "P2"}},
             "new": {"value": 7.0, "source": SRC}}
    out = text(conn.call("apply", ops=[other], message="more data"))
    assert "checks still failing: 1" in out


def test_removing_an_item_works_and_takes_its_values_with_it(conn):
    build_checked(conn)
    out = text(conn.call("apply", ops=[{"kind": "check.remove", "key": "POSITIVE"},
                                       {"kind": "item.remove", "key": "revenue"}], message="drop revenue"))
    assert "item.remove item:revenue" in out and "value.clear" in out
    assert "revenue" not in conn.repo.model.items


def test_a_supplied_old_that_is_not_the_current_state_is_refused(conn):
    build_checked(conn)
    stale = VALUE | {"old": {"value": 1.0, "source": SRC}, "new": {"value": 2.0, "source": SRC}}
    assert "not as the op says it was" in error(conn.call("apply", ops=[stale], message="m"))
    right = VALUE | {"old": {"value": 100.0, "source": SRC}, "new": {"value": 2.0, "source": SRC}}
    assert text(conn.call("apply", ops=[right], message="m")).startswith("committed")


def test_a_denied_op_applies_none_of_the_batch(connect, repo):
    def policy(actor, op):
        if op.kind == "item.add":
            raise Denied(f"{actor} may not add items")

    c = connect(build_server(repo, authorize=policy))
    out = error(c.call("apply", ops=[DIM, ITEM, VALUE], message="m"))
    assert "denied: agent may not add items" in out
    assert repo.log() == [] and "period" not in repo.model.dimensions


def test_read_only_has_no_apply(connect, repo):
    c = connect(build_server(repo, Options(read_only=True)))
    assert "apply" not in c.tools() and {"describe", "query", "check", "log", "status"} <= set(c.tools())
    assert c.call("apply", ops=[DIM], message="m").is_error


def test_the_log_replays_into_what_describe_reported(connect, tmp_path):
    path = tmp_path / "repo"
    c = connect(build_server(tm.Repo.open(path, "agent"), path=path))
    text(c.call("apply", ops=[DIM, ITEM, VALUE, CHECK], message="m"))
    reopened = tm.Repo.open(path, "someone")
    assert text(connect(build_server(reopened)).call("describe")) == text(c.call("describe"))


def test_two_servers_on_one_repo_see_each_others_commits(connect, tmp_path):
    path = tmp_path / "repo"
    a = connect(build_server(tm.Repo.open(path, "a"), path=path))
    b = connect(build_server(tm.Repo.open(path, "b"), path=path))
    text(a.call("apply", ops=[DIM, ITEM], message="from a"))
    assert "revenue" in text(b.call("describe"))  # b read the log again before answering
    text(b.call("apply", ops=[VALUE], message="from b"))
    assert [c.author for c in tm.Repo.open(path, "x").log()] == ["b", "a"]


def test_a_commit_that_races_another_writer_says_so_then_works(connect, tmp_path, monkeypatch):
    path = tmp_path / "repo"
    a = connect(build_server(tm.Repo.open(path, "a"), path=path))
    b_server = build_server(tm.Repo.open(path, "b"), path=path)
    b = connect(b_server)
    text(a.call("apply", ops=[DIM, ITEM], message="from a"))
    session = b_server.session
    real, calls = session.refresh, []
    monkeypatch.setattr(session, "refresh", lambda: calls.append(1))  # b doesn't notice a's commit in time
    out = error(b.call("apply", ops=[DIM | {"key": "other", "new": {"name": "other", "coords": ["X"]}}], message="b"))
    assert "someone else" in out  # the library's own refusal, passed on
    assert [c.author for c in tm.Repo.open(path, "x").log()] == ["a"]  # and nothing of b's was written
    monkeypatch.setattr(session, "refresh", real)
    assert text(b.call("apply", ops=[VALUE], message="b again")).startswith("committed")


def test_every_apply_is_in_the_usage_log_with_its_intent(connect, tmp_path):
    log = tmp_path / "usage.jsonl"
    c = connect(build_server(tm.Repo.memory("agent"), Options(log=log, intent=True)))
    c.call("apply", ops=[DIM], message="m", intent="start a model")
    line = json.loads(log.read_text().splitlines()[0])
    assert line["tool"] == "apply" and line["intent"] == "start a model"
    assert line["arguments"]["ops"][0]["kind"] == "dimension.add"  # structural text is kept
    assert line["arguments"]["message"] == "str(1)"  # data is not


def test_a_malformed_key_is_refused_before_anything_runs(conn):
    for op in ({"kind": "value.set", "key": "oops", "new": {"value": 1}},
               {"kind": "value.clear", "key": {"item": "x"}},
               {"kind": "item.remove", "key": {"item": "x"}}):
        out = error(conn.call("apply", ops=[DIM, op], message="m"))
        assert "op 2" in out and "key" in out
    assert conn.repo.log() == []


def test_changes_left_pending_in_the_repo_are_dropped_not_committed(conn):
    text(conn.call("apply", ops=[DIM, ITEM], message="start"))
    conn.repo.model.set_value("revenue", {"period": "P2"}, 5.0, SRC)  # made outside the tool, never committed
    assert conn.repo.status()
    text(conn.call("apply", ops=[VALUE], message="enter P1"))
    commit = conn.repo.log()[0]
    assert [op.target for op in commit.ops] == ["value:revenue[period=P1]"]
    assert conn.repo.status() == []
    assert not any(op.target == "value:revenue[period=P2]" for c in conn.repo.log() for op in c.ops)


def test_a_refused_batch_leaves_the_model_as_the_head(conn):
    build_checked(conn)
    error(conn.call("apply", ops=[VALUE | {"new": {"value": -5.0, "source": SRC}}], message="bad"))
    assert conn.repo.status() == []
    assert conn.repo.model.get("revenue", period="P1") == 100.0


def test_a_new_failing_warning_does_not_block_a_batch(conn):
    text(conn.call("apply", ops=[DIM, ITEM, VALUE], message="start"))
    warn = CHECK | {"key": "SMALL", "new": {"id": "SMALL", "severity": "warning", "coords": {"period": ["P1"]},
                                            "expect": "lambda revenue: revenue < 50"}}
    assert text(conn.call("apply", ops=[warn], message="a warning check")).startswith("committed")  # fails, but only warns


def test_two_calls_at_once_are_served_one_at_a_time(connect, tmp_path):
    import anyio
    import mcp

    path = tmp_path / "repo"
    server = build_server(tm.Repo.open(path, "agent"), path=path)

    def batch(n):
        return [{"kind": "dimension.add", "key": f"d{n}_{k}", "new": {"name": f"d{n}_{k}", "coords": ["X"]}}
                for k in range(5)]

    async def run():
        async with mcp.Client(server) as client, anyio.create_task_group() as tg:
            for n in range(6):
                tg.start_soon(lambda n=n: client.call_tool("apply", {"ops": batch(n), "message": f"batch {n}"}))

    anyio.run(run)
    reopened = tm.Repo.open(path, "x")
    assert len(reopened.log()) == 6 and len(reopened.model.dimensions) == 30


def test_a_new_check_over_cells_still_empty_can_be_added_before_the_values(conn):
    text(conn.call("apply", ops=[DIM, ITEM], message="structure first"))
    out = text(conn.call("apply", ops=[CHECK], message="checks before values"))
    assert out.startswith("committed") and "checks still failing: 1" in out
    text(conn.call("apply", ops=[VALUE], message="now the value"))
    assert "0 errors" in text(conn.call("check"))


def test_a_new_check_that_fails_on_filled_cells_is_still_only_a_report(conn):
    text(conn.call("apply", ops=[DIM, ITEM, {**VALUE, "new": {"value": -5.0, "source": SRC}}], message="a negative"))
    out = text(conn.call("apply", ops=[CHECK], message="a check that fails today"))
    assert out.startswith("committed") and "checks still failing: 1" in out
