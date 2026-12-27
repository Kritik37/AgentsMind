"""One indexer at a time across processes.

Codex, Antigravity and Claude Code each start their own ``agentsmind serve``, and all of
them share one index file. Reading is safe for any number of them (SQLite WAL), but two
processes re-indexing the same history at once would fight over the write lock and one
of them would fail with "database is locked". The index lock is an OS file lock on
``index.lock`` next to the database: it is released automatically if a process dies.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

if os.name == "nt":  # pragma: no cover - exercised on the Windows CI runners
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


class IndexLock:
    """Exclusive, non-reentrant lock held while the index is being written."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self, wait: float = 0.0, poll: float = 0.2) -> bool:
        """Try to take the lock, waiting up to ``wait`` seconds. True if taken."""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + max(wait, 0.0)
        while True:
            if _try_lock(fd):
                self._fd = fd
                return True
            if time.monotonic() >= deadline:
                os.close(fd)
                return False
            time.sleep(poll)

    def release(self) -> None:
        if self._fd is not None:
            _unlock(self._fd)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> "IndexLock":
        if not self.acquire(wait=0.0):
            raise TimeoutError(f"index is locked by another process: {self.path}")
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def index_lock(db_path: Path) -> IndexLock:
    """The lock that guards writes to the index at ``db_path``."""
    return IndexLock(db_path.with_name(db_path.name + ".lock"))
