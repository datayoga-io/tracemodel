"""The writer lock: one file, held by one writer at a time, to check a log and append to it.

A writer holds it only to check that nothing was appended since it looked and to append; it
calculates before taking it. The lock is an advisory `flock` on a file next to the log, and the
operating system drops it if the process holding it dies. Each acquisition opens the file on its
own, so threads in one process exclude each other as processes do.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import TracebackType
from typing import Self

from .errors import TraceModelError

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
                        raise StoreBusy(str(self.path), waited) from None
                    time.sleep(_POLL)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor drops the lock
            self._fd = None

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.release()
