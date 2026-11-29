"""The `tracemodel-mcp` command: serve one repo over stdio."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..repo import Repo
from .authorize import Authorize, allow_all

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

INSTALL_HINT = "tracemodel-mcp needs the MCP SDK: pip install 'pytracemodel[mcp]'"


@dataclass(frozen=True)
class Options:
    """What the command line sets."""

    read_only: bool = False
    intent: bool = False
    log: Path | None = None
    log_values: bool = False

    def __post_init__(self) -> None:
        if self.intent and self.log is None:
            raise ValueError("--intent needs --log: the usage log is the only place an intent is kept")
        if self.log_values and self.log is None:
            raise ValueError("--log-values needs --log")


INSTRUCTIONS = (
    "Persistent store for financial models: use it to build, read and change a model (dimensions, items, formulas, "
    "values, checks) that must survive across chats. Start with describe; every change is a commit made with apply."
)


def build_server(repo: Repo, options: Options | None = None, authorize: Authorize | None = None,
                 path: Path | None = None) -> MCPServer:
    """The MCP server for `repo` (at `path`, when it is a directory other writers may also commit to). Imports the SDK, so it
    fails without the extra."""
    from mcp.server.mcpserver import MCPServer

    from . import tools
    from .authorize import deny_all
    from .session import Session

    options = options or Options()
    server = MCPServer("tracemodel", instructions=INSTRUCTIONS)
    session = Session(repo, options, authorize or (deny_all if options.read_only else allow_all), path)
    server.session = session  # type: ignore[attr-defined]  # so a test can add a tool of its own

    def status() -> dict[str, Any]:
        """The repo, its branch and head, who is writing, and which flags are on."""
        repo = session.repo
        return {"branch": repo.branch, "head": repo.head, "author": repo.author, "read_only": options.read_only,
                "intent": options.intent, "log": str(options.log) if options.log else None}

    session.register(server, status)
    for tool in tools.read_tools(session) + ([] if options.read_only else tools.write_tools(session)):
        session.register(server, tool)
    return server


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tracemodel-mcp", description="Serve a tracemodel repo over MCP (stdio).")
    p.add_argument("--repo", required=True, type=Path, help="the repo directory (made if it doesn't exist)")
    p.add_argument("--author", required=True, help="who the commits are by; the actor the write checks see")
    p.add_argument("--read-only", action="store_true", help="no tool changes the repo")
    p.add_argument("--intent", action="store_true", help="tools take an optional short `intent`; needs --log")
    p.add_argument("--log", type=Path, help="append one JSON line per tool call to this file")
    p.add_argument("--log-values", action="store_true", help="keep values in the logged arguments (default: type and size)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        options = Options(args.read_only, args.intent, args.log, args.log_values)
    except ValueError as e:
        parser.error(str(e))
    try:
        import mcp.server.mcpserver  # noqa: F401
    except ImportError:
        print(INSTALL_HINT, file=sys.stderr)
        return 1
    try:
        server = build_server(Repo.open(args.repo, args.author), options, path=args.repo)
    except (ValueError, OSError) as e:
        parser.error(str(e))
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
