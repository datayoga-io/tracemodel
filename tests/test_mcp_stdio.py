"""The command, started the way a client starts it: a real process, talking over stdio."""

import sys

import anyio
import pytest

pytest.importorskip("mcp")

import mcp
from mcp import StdioServerParameters

OPS = [{"kind": "dimension.add", "key": "period", "new": {"name": "period", "coords": ["P1", "P2"]}},
       {"kind": "item.add", "key": "revenue", "new": {"name": "revenue", "dims": ["period"], "dtype": "float"}},
       {"kind": "value.set", "key": {"item": "revenue", "coords": {"period": "P1"}},
        "new": {"value": 100.0, "source": {"document": "Report"}}}]


def test_the_command_serves_a_repo_over_stdio(tmp_path):
    params = StdioServerParameters(command=sys.executable, args=[
        "-m", "tracemodel.mcp.server", "--repo", str(tmp_path / "repo"), "--author", "agent",
        "--intent", "--log", str(tmp_path / "usage.jsonl")])

    async def run():
        async with mcp.Client(params) as client:
            names = sorted(t.name for t in (await client.list_tools()).tools)
            applied = await client.call_tool("apply", {"ops": OPS, "message": "start", "intent": "build a model"})
            cell = await client.call_tool("query", {"what": "cell", "item": "revenue", "coords": {"period": "P1"}})
            return names, applied.content[0].text, cell.content[0].text

    names, applied, cell = anyio.run(run)
    assert names == ["apply", "check", "describe", "log", "query", "status"]
    assert applied.startswith("committed") and cell.startswith("revenue[period=P1] = 100.0")
    assert "build a model" in (tmp_path / "usage.jsonl").read_text()
    assert (tmp_path / "repo" / "log.ndjson").exists()
