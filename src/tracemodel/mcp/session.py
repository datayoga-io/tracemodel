"""What every tool call goes through: intent, the usage log, and errors made readable.

A tool is a plain function. `Session.register` wraps it so that (with --intent) it takes an
optional `intent`, remembers the last one for the session, writes one usage-log line, and turns a
library error or a denied write into a tool error with the library's own message.
"""

from __future__ import annotations

import functools
import inspect
import json
import threading
import typing
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..errors import TraceModelError
from ..log import LogError, StaleRef
from ..repo import Repo
from .authorize import Authorize, Denied
from .usage import INTENT_CHARS, UsageLog

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from .server import Options

INTENT_HELP = ("Why you are calling, in 12 words or fewer. Give it on the first call of a task and when your goal "
               "changes; leave it out otherwise.")
STALE = "the repo changed since this server last read it (another writer committed); it is read again now: retry"


class Session:
    def __init__(self, repo: Repo, options: Options, authorize: Authorize, path: Path | None = None):
        self.repo, self.options, self.authorize = repo, options, authorize
        self.path = None if path is None else Path(path) / "log.ndjson"  # the repo's log, to see another writer's commits
        if self.path is not None and options.log is not None and options.log.resolve().is_relative_to(self.path.parent.resolve()):
            raise ValueError(f"--log must be outside the repo directory {self.path.parent}: it would write into the repo's log")
        self._seen = self._size()
        self._lock = threading.RLock()  # tools run on worker threads; one call at a time, so the repo isn't reopened mid-call
        self.usage = UsageLog(options.log, options.log_values)
        self.id = uuid.uuid4().hex[:12]
        self.intent: str | None = None

    @property
    def actor(self) -> str:
        """Who the calls are by (the commits' author and the usage log's actor)."""
        return self.repo.author

    def _size(self) -> int | None:
        if self.path is None:
            return None
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def refresh(self) -> None:
        """Open the repo again when someone else has written to its log since this server last looked: the library
        reads a log once, so without this a long-running server would never see their commits."""
        if self.path is not None and self._size() != self._seen:
            size = self._size()  # before reading: a commit that lands while we read makes the next call read again
            self.repo = Repo.open(self.path.parent, self.repo.author, branch=self.repo.branch,
                                  self_approve=self.repo.self_approve)
            self._seen = size

    def invalidate(self) -> None:
        """The log may have changed under us: open the repo again on the next call."""
        self._seen = None

    def synced(self) -> None:
        """This server just wrote to the log itself: that is not someone else's change."""
        self._seen = self._size()

    def register(self, server: MCPServer, fn: Callable[..., Any]) -> None:
        server.add_tool(self.wrap(fn), name=fn.__name__, description=inspect.getdoc(fn))

    def wrap(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        hints = typing.get_type_hints(fn, include_extras=True)  # the tool's own annotations, resolved where it was written
        sig = inspect.signature(fn)
        sig = sig.replace(
            parameters=[p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()],
            return_annotation=hints.get("return", sig.return_annotation))
        params = list(sig.parameters.values())
        if self.options.intent:
            params.append(inspect.Parameter(
                "intent", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None,
                annotation=Annotated[str | None, Field(description=INTENT_HELP)]))
        new_sig = sig.replace(parameters=params)

        @functools.wraps(fn)
        def call(*args: Any, **kwargs: Any) -> Any:
            intent = kwargs.pop("intent", None)
            given = bool(intent and intent.strip())
            if given:
                self.intent = intent.strip()[:INTENT_CHARS]
            arguments = dict(zip(sig.parameters, args, strict=False)) | kwargs
            record: dict[str, Any] = {"session": self.id, "actor": self.actor, "tool": fn.__name__,
                                      "arguments": arguments}
            if self.options.intent:
                record |= {"intent": self.intent, "intent_inherited": self.intent is not None and not given}
            with self._lock:
                try:
                    self.refresh()
                    result = fn(*args, **kwargs)
                except Denied as e:
                    self.usage.write(**record, denied=self.usage.error_text(e))
                    raise ToolError(f"denied: {e}") from None
                except StaleRef as e:
                    self.invalidate()
                    self.usage.write(**record, error=self.usage.error_text(e))
                    raise ToolError(STALE) from None
                except (TraceModelError, LogError) as e:
                    if isinstance(e, LogError):
                        self.invalidate()
                    self.usage.write(**record, error=self.usage.error_text(e))
                    raise ToolError(str(e)) from None
                except Exception as e:  # a bug: leave a line in the log, and let the SDK report it
                    self.usage.write(**record, error=self.usage.error_text(e))
                    raise
                self.usage.write(**record, result_chars=len(result) if isinstance(result, str)
                                 else len(json.dumps(result, default=str)))
                return result

        call.__signature__ = new_sig  # type: ignore[attr-defined]
        call.__annotations__ = {p.name: p.annotation for p in params if p.annotation is not p.empty} | (
            {"return": sig.return_annotation} if sig.return_annotation is not sig.empty else {})
        return call


class StoreSession(Session):
    """The same session over one model of a persistent store: nothing is held but the store and the model's name. Reads go through the
    store's queries (a page of cells, one cell) and writes through `Store.apply`, so a large model is never loaded."""

    def __init__(self, store: Any, name: str, author: str, options: Options, authorize: Authorize, read_only: bool = False):
        self.store, self.name, self.author, self.read_only = store, name, author, read_only
        self.options, self.authorize = options, authorize
        self.path = None
        self._seen = None
        self._lock = threading.RLock()
        self.usage = UsageLog(options.log, options.log_values)
        self.id = uuid.uuid4().hex[:12]
        self.intent: str | None = None
        self._definition: tuple[int, Any] | None = None   # (head commit, the definition as a Model with no values)
        self._whole: tuple[int, Any] | None = None        # (head commit, the whole model in memory), only for what needs it

    @property
    def actor(self) -> str:
        return self.author

    @property
    def repo(self) -> Any:  # type: ignore[override]
        raise AttributeError("a store session has no repo: use `store`")

    def refresh(self) -> None:
        """A store is read fresh by every call (a read sees the commits made so far, by any process)."""

    def invalidate(self) -> None:
        self._definition = self._whole = None

    def synced(self) -> None:
        pass

    def values_changed(self, commit: int) -> None:
        """This session just made `commit`, which changed values only: the definition it holds is still the model's."""
        if self._definition is not None:
            self._definition = (commit, self._definition[1])
        self._whole = None

    def head(self) -> int:
        """The number of the model's latest commit."""
        commits = self.store.commits(self.name)
        return commits[-1][0] if commits else 0

    def model(self) -> Any:
        """The model's definition as a `Model` with no values, kept until the model's head moves (a definition changes only with a commit)."""
        import tracemodel as tm
        head = self.head()
        if self._definition is None or self._definition[0] != head:
            self._definition = (head, tm.Model.from_dict(self.store.definition(self.name)))
        return self._definition[1]

    def whole(self, limit: int) -> Any:
        """The whole model in memory, for the few reads that need every value (a grid, a formula over the model): refused for a store
        that holds more than `limit` cells."""
        head = self.head()
        if self._whole is None or self._whole[0] != head:
            cells = next(m["cells"] for m in self.store.models() if m["name"] == self.name)
            if cells > limit:
                raise TraceModelError(f"this needs the whole model in memory, and the store holds {cells:,} cells here (the limit is {limit:,}): "
                                      "read cells with query(what='slice') or what='cell' instead")
            self._whole = (head, self.store.repo(self.name, self.author).model)
        return self._whole[1]
