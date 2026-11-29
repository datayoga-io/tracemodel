import pytest

from tracemodel import lineage


@pytest.fixture(autouse=True)
def lineage_subset_check():
    """Every calculation in the suite checks that the cells it reads are among the ones its formula's read
    patterns predict (R11b); a mismatch a caller swallowed still fails the test here."""
    lineage.CHECK_SUBSET = True
    lineage.mismatches.clear()
    yield
    lineage.CHECK_SUBSET = False
    found, lineage.mismatches[:] = list(lineage.mismatches), []
    assert not found, found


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
