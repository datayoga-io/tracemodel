"""The one place a write is allowed or refused.

Every operation `apply` makes passes a policy, `policy(actor, op)`, first. It returns None to allow
the change and raises `Denied` to refuse it. Today the only policies are "allow everything" and
"allow nothing" (`--read-only`); roles and attribute rules (#39, #40) are policies of this kind and
nothing else changes. A new write tool must call the policy itself.
"""

from __future__ import annotations

from collections.abc import Callable

from ..ops import Op

Authorize = Callable[[str, Op], None]


class Denied(Exception):
    """A write the policy refuses; the message says why."""


def allow_all(actor: str, op: Op) -> None:
    return None


def deny_all(actor: str, op: Op) -> None:
    raise Denied(f"{actor!r} may not change anything: the server is read-only ({op.kind} {op.target})")
