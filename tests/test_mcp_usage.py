"""The layer every tool goes through: intent, the usage log, read-only, and denied writes."""

import json

import pytest

import tracemodel as tm

pytest.importorskip("mcp")

from tracemodel.mcp.authorize import Denied, deny_all
from tracemodel.mcp.server import Options, build_server


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def serve(tmp_path, **flags):
    log = tmp_path / "usage.jsonl"
    options = Options(log=log, **flags)
    return build_server(tm.Repo.memory("agent"), options), log


def test_without_the_flag_no_tool_takes_an_intent(connect):
    conn = connect(build_server(tm.Repo.memory("agent")))
    assert "intent" not in conn.tools()["status"].input_schema["properties"]


def test_with_the_flag_every_tool_takes_an_optional_intent(connect, tmp_path):
    server, _ = serve(tmp_path, intent=True)
    schema = connect(server).tools()["status"].input_schema
    assert "intent" in schema["properties"] and "intent" not in schema.get("required", [])


def test_an_intent_is_carried_to_later_calls(connect, tmp_path):
    server, log = serve(tmp_path, intent=True)
    conn = connect(server)
    conn.call("status", intent="check the repo is empty")
    conn.call("status")
    first, second = lines(log)
    assert (first["intent"], first["intent_inherited"]) == ("check the repo is empty", False)
    assert (second["intent"], second["intent_inherited"]) == ("check the repo is empty", True)
    assert first["session"] == second["session"] and first["tool"] == "status" and first["actor"] == "agent"


def test_a_call_with_no_intent_is_never_refused(connect, tmp_path):
    server, log = serve(tmp_path, intent=True)
    assert not connect(server).call("status").is_error
    assert lines(log)[0]["intent"] is None and lines(log)[0]["intent_inherited"] is False


def test_without_the_flag_the_log_has_no_intent(connect, tmp_path):
    server, log = serve(tmp_path)
    connect(server).call("status")
    assert "intent" not in lines(log)[0] and lines(log)[0]["result_chars"] > 0


def test_values_are_logged_as_type_and_size_unless_asked(tmp_path):
    arguments = {"ops": [{"kind": "value.set", "key": {"item": "revenue", "coords": {"period": "FY1"}},
                          "new": {"value": 12345, "source": {"kind": "annual report"}}}],
                 "message": "enter the numbers", "scope": "item:revenue", "what": "cell", "depth": 2}
    for keep in (False, True):
        server, log = serve(tmp_path, log_values=keep)
        log.unlink(missing_ok=True)
        server.session.usage.write(tool="t", arguments=arguments)
        logged = lines(log)[0]["arguments"]
        if keep:
            assert logged == arguments
        else:
            assert logged == {
                "ops": [{"kind": "value.set", "key": {"item": "str(7)", "coords": {"period": "str(3)"}},
                         "new": {"value": "int", "source": {"kind": "str(13)"}}}],
                "message": "str(17)", "scope": "item:...", "what": "cell", "depth": 2}


def test_only_a_known_op_kind_is_kept():
    from tracemodel.mcp.usage import redact_arguments

    assert redact_arguments({"ops": [{"kind": "not a kind"}, "x"]}) == {"ops": [{"kind": "str(10)"}, "str(1)"]}
    assert redact_arguments({"scope": "items"}) == {"scope": "items"}


def test_a_denied_write_is_a_tool_error_and_is_logged(connect, tmp_path):
    for keep, expected in ((False, "Denied"), (True, "read-only")):
        server, log = serve(tmp_path, log_values=keep)
        log.unlink(missing_ok=True)

        def poke():
            """Try to write."""
            deny_all("agent", tm.Op("item.remove", "revenue"))

        server.session.register(server, poke)
        result = connect(server).call("poke")
        assert result.is_error and "read-only" in result.content[0].text  # the agent always gets the reason
        assert expected in lines(log)[-1]["denied"]


def test_a_library_error_comes_back_with_its_message_and_is_logged_by_class(connect, tmp_path):
    for keep, expected in ((False, "UnknownItem"), (True, "nope")):
        server, log = serve(tmp_path, log_values=keep)
        log.unlink(missing_ok=True)

        def bad():
            """Ask for an item that is not there."""
            tm.Model().item("nope")

        server.session.register(server, bad)
        result = connect(server).call("bad")
        assert result.is_error and "nope" in result.content[0].text
        assert expected in lines(log)[-1]["error"]
        assert keep or "nope" not in lines(log)[-1]["error"]


def test_a_bug_in_a_tool_still_leaves_a_line_in_the_log(connect, tmp_path):
    server, log = serve(tmp_path)

    def broken():
        """Fails the way a bug does."""
        raise ZeroDivisionError("secret 42")

    server.session.register(server, broken)
    assert connect(server).call("broken").is_error
    assert lines(log)[-1]["error"] == "ZeroDivisionError"


def test_a_log_that_cannot_be_written_never_changes_a_call(connect, tmp_path, monkeypatch, capsys):
    server, log = serve(tmp_path)
    conn = connect(server)

    def refuse(*a, **k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(type(log), "open", refuse)
    assert not conn.call("status").is_error and not conn.call("status").is_error
    assert capsys.readouterr().err.count("can't write the usage log") == 1  # said once


def test_a_log_that_cannot_be_made_stops_the_server_at_startup(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(OSError):
        build_server(tm.Repo.memory("agent"), Options(log=blocker / "usage.jsonl"))


def test_the_log_may_not_be_inside_the_repo_directory(tmp_path, capsys):
    from tracemodel.mcp import server as cli

    repo = tmp_path / "repo"
    for inside in (repo / "log.ndjson", repo / "usage.jsonl"):
        with pytest.raises(ValueError, match="outside the repo"):
            build_server(tm.Repo.open(repo, "agent"), Options(log=inside), path=repo)
    with pytest.raises(SystemExit):
        cli.main(["--repo", str(repo), "--author", "a", "--log", str(repo / "log.ndjson"), "--intent"])
    assert "outside the repo" in capsys.readouterr().err
    assert not (repo / "log.ndjson").exists() or (repo / "log.ndjson").read_text() == ""


def test_log_values_needs_a_log(tmp_path, capsys):
    from tracemodel.mcp import server as cli

    with pytest.raises(SystemExit):
        cli.main(["--repo", str(tmp_path), "--author", "a", "--log-values"])
    assert "--log" in capsys.readouterr().err


def test_the_usage_log_is_not_the_repo_log(connect, tmp_path):
    repo = tm.Repo.open(tmp_path / "repo", "agent")
    server = build_server(repo, Options(log=tmp_path / "usage.jsonl"))
    connect(server).call("status")
    assert not (tmp_path / "repo" / "log.ndjson").exists() or (tmp_path / "repo" / "log.ndjson").read_text() == ""


def test_denied_is_an_exception_a_policy_can_raise():
    with pytest.raises(Denied):
        deny_all("a", tm.Op("item.remove", "x"))
