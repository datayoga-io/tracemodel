"""The MCP server is an optional extra: the core never imports it, and the command says what to install."""

import subprocess
import sys

import pytest

import tracemodel as tm


def test_the_core_does_not_import_the_sdk():
    code = "import sys, tracemodel; assert not any(m == 'mcp' or m.startswith('mcp.') for m in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_without_the_sdk_the_command_says_what_to_install(monkeypatch, capsys, tmp_path):
    from tracemodel.mcp import server

    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    assert server.main(["--repo", str(tmp_path), "--author", "a"]) == 1
    assert "pytracemodel[mcp]" in capsys.readouterr().err


def test_intent_needs_a_log(tmp_path, capsys):
    from tracemodel.mcp import server

    with pytest.raises(SystemExit) as e:
        server.main(["--repo", str(tmp_path), "--author", "a", "--intent"])
    assert e.value.code != 0
    assert "--log" in capsys.readouterr().err


def test_status_reports_the_repo_and_flags():
    pytest.importorskip("mcp")
    import anyio
    import mcp

    from tracemodel.mcp.server import Options, build_server

    repo = tm.Repo.memory("agent")

    async def run():
        async with mcp.Client(build_server(repo, Options(read_only=True))) as client:
            return await client.call_tool("status", {})

    result = anyio.run(run)
    data = result.structured_content
    assert data["author"] == "agent" and data["branch"] == "main" and data["read_only"] is True
    assert data["intent"] is False and data["log"] is None


def test_the_server_says_what_it_is_for():
    pytest.importorskip("mcp")
    from tracemodel.mcp.server import INSTRUCTIONS, build_server

    server = build_server(tm.Repo.memory("agent"))
    assert "financial model" in INSTRUCTIONS and "describe" in INSTRUCTIONS
    assert server.instructions == INSTRUCTIONS
