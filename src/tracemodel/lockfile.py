"""The writer lock: one file, held by one writer at a time, to check a log and append to it.

A writer holds it only to check that nothing was appended since it looked and to append; it
calculates before taking it. The lock is an advisory `flock` on a file next to the log, and the
operating system drops it if the process holding it dies. Each acquisition opens the file on its
own, so threads in one process exclude each other as processes do.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from types import TracebackType
from typing import Self

from .errors import TraceModelError

_log = logging.getLogger("tracemodel.store")   # the store's logger (see store/events.py for the records)
LOCK_WAIT_LOG = 0.05  # seconds a wait is worth a log record
DEFAULT_TIMEOUT = 10.0  # seconds a writer waits for the lock before giving up
_POLL = 0.005  # seconds between tries


class StoreBusy(TraceModelError):
    """The writer lock stayed held by someone else for the whole time we were willing to wait."""

    def __init__(self, path: str, waited: float):
        super().__init__(f"{path} is busy: another writer held the lock for {waited:.1f}s; try again")
        self.path, self.waited = path, waited


class WriterLock:
    """The lock on `path`, taken with `with` or `acquire()` and dropped with `release()`.

    `acquire` polls until it gets the lock or `timeout` seconds have passed, then raises `StoreBusy`.
    """

    def __init__(self, path: str | Path, timeout: float = DEFAULT_TIMEOUT):
        self.path, self.timeout = Path(path), timeout
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> Self:
        if self._fd is not None:
            raise RuntimeError(f"{self.path}: this lock is already held")
        try:
            import fcntl
        except ImportError:
            raise OSError("file locking is POSIX-only for now: writing a log needs fcntl") from None
        started = time.monotonic()
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    waited = time.monotonic() - started
                    if waited >= self.timeout:
                        if self.timeout > 0:   # a try that never meant to wait is not worth a warning
                            self._say(logging.WARNING, "busy", waited,
                                      f"{self._model()}: gave up waiting {waited:.3f}s for {self.path.name}")
                        raise StoreBusy(str(self.path), waited) from None
                    time.sleep(_POLL)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        waited = time.monotonic() - started
        if waited > LOCK_WAIT_LOG:
            self._say(logging.INFO, "lock_wait", waited, f"{self._model()}: waited {waited:.3f}s for {self.path.name}")
        return self

    def _model(self) -> str:
        parent = self.path.parent
        return (parent.parent if parent.name == "index" else parent).name

    def _say(self, level: int, event: str, waited: float, message: str) -> None:
        if _log.isEnabledFor(level):
            _log.log(level, message, extra={"store_event": event, "model": self._model(), "lock": self.path.name,
                                            "seconds": round(waited, 4)})

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor drops the lock
            self._fd = None

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.release()


# == directories a run owns while it works ======================================
ALIVE = "alive"   # the file in a run's temporary directory whose lock is held while the run lives
STALE_GRACE = 60.0   # seconds a temporary directory that has no `alive` file yet is left alone: a run just starting


def make_live_dir(prefix: str, parent: str | Path) -> tuple[Path, int]:
    """A temporary directory in `parent` (owner only, a random name), and the descriptor of the `alive` file in it, locked.
    The owner closes the descriptor (or dies) and removes the directory; `sweep_dead_dirs` tells a dead owner's directory
    from a live one by that lock."""
    import fcntl

    path = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))   # mkdtemp: mode 0700
    try:
        fd = os.open(path / ALIVE, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    fcntl.flock(fd, fcntl.LOCK_EX)
    return path, fd


def sweep_dead_dirs(parent: str | Path, prefix: str, marker: str = ALIVE) -> list[str]:
    """Remove the directories of `parent` named `prefix*` whose owner is gone (the lock of their `marker` file is free).
    One with no marker yet is a run just starting, and is left unless it is old. Symbolic links are never followed.
    Returns the names removed."""
    import fcntl

    parent, removed = Path(parent), []
    try:
        entries = list(parent.iterdir())
    except OSError:
        return removed
    for p in entries:
        if not p.name.startswith(prefix) or p.is_symlink() or not p.is_dir():
            continue
        try:
            fd = os.open(p / marker, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            try:
                if time.time() - p.stat().st_mtime > STALE_GRACE:
                    shutil.rmtree(p, ignore_errors=True)
                    removed.append(p.name)
            except OSError:
                pass
            continue
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue   # a live run
        finally:
            os.close(fd)
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p.name)
    return removed
