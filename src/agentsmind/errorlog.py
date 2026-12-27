"""Errors kept in ``errors.log`` next to the index.

Agents start the server in the background and hide or drop its stderr, so without a file
nobody could tell later what went wrong. Secrets are masked like in the index. Two files at
most are kept (``errors.log`` and ``errors.log.1``). Logging itself never raises: a full disk
or a read-only folder must not break an answer.
"""

from __future__ import annotations

import os
import re
import traceback

from . import __version__
from .config import Config
from .lock import IndexLock
from .redact import redact
from .store import now_iso

MAX_BYTES = 512 * 1024
MAX_MESSAGE = 500
MAX_TRACE = 8000
_ENTRY = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")


def log_error(cfg: Config, where: str, message: str | None = None, exc: BaseException | None = None) -> None:
    """Add one entry: a line with time, version, process and place, then the traceback, indented."""
    try:
        if message is None:
            message = f"{type(exc).__name__}: {exc}"
        # Mask before cutting: half of a key would no longer look like one.
        message = " ".join(redact(message).split())[:MAX_MESSAGE]
        entry = f"{now_iso()} {__version__} pid={os.getpid()} {' '.join(where.split())[:100]}: {message}\n"
        if exc is not None:
            # Without the exception text, which is in the first line already and may be long.
            trace = redact("".join(traceback.format_tb(exc.__traceback__)))[-MAX_TRACE:]
            entry += "".join(f"    {line}\n" for line in trace.splitlines())
        path = cfg.log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = IndexLock(path.with_name(path.name + ".lock"))  # several agents' servers write here
        lock.acquire(wait=1.0, poll=0.05)
        try:
            if path.exists() and path.stat().st_size >= MAX_BYTES:
                try:
                    os.replace(path, path.with_name(path.name + ".1"))
                except OSError:  # open in an editor: rotate next time
                    pass
            with open(path, "ab") as fh:
                fh.write(entry.encode("utf-8", "replace"))
        finally:
            lock.release()
    except Exception:  # noqa: BLE001 - see the module text
        pass


def recent_errors(cfg: Config, limit: int = 5) -> list[str]:
    """First lines of the last entries, oldest first."""
    try:
        lines = cfg.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if _ENTRY.match(line)][-limit:]
