"""The usage log: one JSON line per tool call, kept apart from the repo's own log.

The repo's log is an audit trail of changes. This one is for reading afterwards to see what an
agent tried and what it said it wanted, so tools and docs can improve. It is append-only and the
server never reads it back.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..ops import KINDS

# Top-level arguments that choose what to do, not data: kept when values are redacted. (A name inside a scope, a label
# or a value is data.)
KEPT_ARGUMENTS = frozenset({"what", "depth", "offset", "deep"})
SCOPE_WORDS = frozenset({"ops", "dimensions", "items", "checks"})
INTENT_CHARS = 200


def redact(value: Any) -> Any:
    """`value` with every leaf replaced by its type and size, e.g. "str(12)"; dict keys are kept."""
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if value is None or isinstance(value, bool):
        return value
    size = len(value) if isinstance(value, (str, bytes)) else None
    return f"{type(value).__name__}({size})" if size is not None else type(value).__name__


def redact_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """A call's arguments for the log: data as type and size, but what the agent was doing kept: the mode, the kind of
    scope (not which object), and the kind of each op (not its key or values)."""
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in KEPT_ARGUMENTS:
            out[key] = value
        elif key == "scope" and isinstance(value, str):
            out[key] = value if value in SCOPE_WORDS else value.split(":", 1)[0] + ":..."
        elif key == "ops" and isinstance(value, list):
            out[key] = [redact(op) | {"kind": op["kind"]} if isinstance(op, dict) and op.get("kind") in KINDS
                        else redact(op) for op in value]
        else:
            out[key] = redact(value)
    return out


class UsageLog:
    def __init__(self, path: Path | None, log_values: bool = False):
        self.path, self.log_values = path, log_values
        self._warned = False
        if path is not None:  # fail at startup, not on the first call, when the path can't be written
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def error_text(self, error: BaseException) -> str:
        """What to log for an error: its message only with --log-values, since a message names items, labels and
        values; otherwise its class."""
        return str(error) if self.log_values else type(error).__name__

    def write(self, **record: Any) -> None:
        """Append one line. A log that can't be written is told once on stderr (stdout is the protocol) and never
        changes what a tool call returns: the call may have committed."""
        if self.path is None:
            return
        record["at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
        if not self.log_values:
            record["arguments"] = redact_arguments(record.get("arguments", {}))
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str, ensure_ascii=False) + "\n")
        except OSError as e:
            if not self._warned:
                self._warned = True
                print(f"tracemodel-mcp: can't write the usage log {self.path}: {e}", file=sys.stderr)
