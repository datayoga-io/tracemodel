"""A way to call an MCP server's tools from a plain test."""

import pytest


class Conn:
    """Calls a server in this process. Each call opens a client; the server and its state stay."""

    def __init__(self, server):
        self.server = server

    def _run(self, make):
        import anyio
        import mcp

        async def go():
            async with mcp.Client(self.server) as client:
                return await make(client)

        return anyio.run(go)

    def tools(self):
        return {t.name: t for t in self._run(lambda c: c.list_tools()).tools}

    def call(self, name, **arguments):
        """The tool's result; `.is_error` says whether it failed, `.content[0].text` is what it said."""
        return self._run(lambda c: c.call_tool(name, arguments))


@pytest.fixture
def connect():
    pytest.importorskip("mcp")
    return Conn
