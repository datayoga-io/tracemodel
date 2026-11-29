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


def build_store_server(store: Any, name: str, author: str, options: Options | None = None, authorize: Authorize | None = None) -> MCPServer:
    """The MCP server for model `name` of a persistent store: the same tools, reading through the store's queries and writing through
    `Store.apply`, so a model of any size is served without being loaded. A store opened read-only (or `--read-only`) offers no write tool."""
    from mcp.server.mcpserver import MCPServer

    from . import store_tools
    from .authorize import deny_all
    from .session import StoreSession

    options = options or Options()
    if name not in {m["name"] for m in store.models()}:
        raise ValueError(f"no model {name!r} in the store; it has: {', '.join(m['name'] for m in store.models()) or 'no models'}")
    read_only = options.read_only or "apply" not in store.capabilities or getattr(store, "con", True) is None
    server = MCPServer("tracemodel", instructions=INSTRUCTIONS)
    session = StoreSession(store, name, author, options, authorize or (deny_all if read_only else allow_all), read_only)
    server.session = session  # type: ignore[attr-defined]

    def status() -> dict[str, Any]:
        """The store and model, its head commit, who is writing, and which flags are on."""
        return {"store": str(getattr(store, "path", "")), "model": name, "head": session.head(), "author": author, "read_only": read_only,
                "intent": options.intent, "log": str(options.log) if options.log else None}

    session.register(server, status)
    for tool in store_tools.read_tools(session) + ([] if read_only else store_tools.write_tools(session)):
        session.register(server, tool)
    return server


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tracemodel-mcp", description="Serve a tracemodel repo, or a model in a persistent store, over MCP (stdio).")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--repo", type=Path, help="the repo directory (made if it doesn't exist)")
    where.add_argument("--store", type=Path, help="a persistent store file (it must exist); give --model unless it holds one model")
    p.add_argument("--model", help="with --store: the model to serve")
    p.add_argument("--author", required=True, help="who the commits are by; the actor the write checks see")
    p.add_argument("--read-only", action="store_true", help="no tool changes the repo")
    p.add_argument("--intent", action="store_true", help="tools take an optional short `intent`; needs --log")
    p.add_argument("--log", type=Path, help="append one JSON line per tool call to this file")
    p.add_argument("--log-values", action="store_true", help="keep values in the logged arguments (default: type and size)")
    return p


def _store_server(args: argparse.Namespace, options: Options) -> MCPServer:
    from ..store import open_store

    if not args.store.is_file():
        raise ValueError(f"no store file at {args.store}")
    store = open_store(args.store, write=not options.read_only)
    names = [m["name"] for m in store.models()]
    name = args.model or (names[0] if len(names) == 1 else None)
    if name is None:
        raise ValueError(f"{args.store.name} holds {len(names)} models ({', '.join(names)}): say which with --model")
    return build_store_server(store, name, args.author, options)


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
    if args.model and not args.store:
        parser.error("--model goes with --store")
    try:
        if args.store:
            server = _store_server(args, options)
        else:
            server = build_server(Repo.open(args.repo, args.author), options, path=args.repo)
    except (ValueError, OSError) as e:
        parser.error(str(e))
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
