"""What the store says about what it does, through the logger `tracemodel.store` (a library: it adds no handler).

Every record carries structured data in `extra` with these stable keys, and a message that repeats them in words.
Nothing the model holds is ever logged: no cell value, source, formula text or note, only names, counts, ids (a commit
id is cut to 12 characters) and durations. Keys always present: `store_event` (the event's name) and `model`.

    event          level    keys besides `store_event` and `model`
    commit         INFO     branch, commit, changes, retries, seconds
    write          INFO     records, retries, seconds         (a ref move or a review)
    lock_wait      INFO     lock, seconds                     (a writer lock wait of over `LOCK_WAIT_LOG` seconds)
    busy           WARNING  lock, seconds                     (the wait ended in `StoreBusy`)
    compact        INFO     rows, segments_before, segments_after, seconds
    merge          INFO     rows, segments_before, segments_after, seconds
    compact_failed WARNING  error                             (the type of the error; the commit is written)
    load           INFO     cells, changes, commits, chunks, seconds
    repair         WARNING  rebuilt, seconds                  (an index that was Behind the log was repaired)
    health         WARNING  state, reason                     (an index that is not Current)
    rebuild        INFO     commits, offset, removed, seconds
    verify         INFO     ok, records, commits, problems, seconds
    verify_problem WARNING  kind, count                       (one for each problem `verify` found)

`seconds` is a float, the others whole numbers or short words. Filter on `record.store_event`.
"""

from __future__ import annotations

import logging

from ..lockfile import LOCK_WAIT_LOG

__all__ = ["LOCK_WAIT_LOG", "emit", "logger"]

logger = logging.getLogger("tracemodel.store")


def emit(level: int, event: str, model: str, message: str, **fields: object) -> None:
    """One record of `event` for `model`: `fields` become attributes of the record (see the module's table)."""
    if logger.isEnabledFor(level):
        logger.log(level, message, extra={"store_event": event, "model": model, **fields})
