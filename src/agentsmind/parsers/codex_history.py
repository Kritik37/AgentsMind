"""Text of compressed Codex sessions, taken from Codex's own SQLite history.

Codex compresses old rollouts to .jsonl.zst, which Python can only unpack from 3.14 on.
The same conversations are also in CODEX_HOME:
  thread_history_<n>.sqlite  thread_items(thread_id, rollout_ordinal, created_at_ms, item_type, item_json)
  state_<n>.sqlite           threads(id, cwd, name, created_at, source, thread_source, agent_nickname, ...)

The format is internal to Codex, so everything unexpected means "not available" and never an error.

Nothing in the Codex folder may be locked or changed, and the history file is too big to copy
(hundreds of MB). It is therefore opened with immutable=1 (no locks, no -shm/-wal files), and only
while Codex has no write-ahead log next to it. If the file changes during a read, the result is
thrown away and the next run tries again. The small state file is copied and read from the copy.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..model import MESSAGE, TOOL_CALL, TOOL_RESULT, Turn
from .common import compact_json, cut, each_record, text_of

_ITEM_COLUMNS = {"thread_id", "rollout_ordinal", "created_at_ms", "item_type", "item_json"}
_THREAD_COLUMNS = ("cwd", "name", "created_at", "source", "thread_source", "agent_nickname", "agent_role")
_SKIPPED = ("reasoning", "sleep", "contextCompaction", "subAgentActivity")


def _latest(codex_dir: Path, stem: str) -> Path | None:
    found = []
    for p in codex_dir.glob(f"{stem}_*.sqlite"):
        m = re.fullmatch(rf"{stem}_(\d+)\.sqlite", p.name)
        if m and p.is_file():
            found.append((int(m.group(1)), p))
    return max(found)[1] if found else None


def _iso(ms: Any) -> str | None:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(ms / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class CodexHistory:
    """One indexing run's view of the Codex databases. Opened on first use."""

    def __init__(self, codex_dir: Path):
        self.codex_dir = codex_dir
        self._con: sqlite3.Connection | None = None
        self._opened = False
        self._path: Path | None = None
        self._signature: tuple | None = None
        self._threads: dict[str, dict] | None = None
        self.skipped = 0  # items of an unexpected shape in the thread read last

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def _current_signature(self) -> tuple | None:
        """Size and mtime of the history file, or None while Codex may be writing to it."""
        if self._path is None:
            return None
        try:
            for suffix in ("-wal", "-journal"):
                side = self._path.with_name(self._path.name + suffix)
                if side.exists() and side.stat().st_size > 0:
                    return None
            st = self._path.stat()
        except OSError:
            return None
        return st.st_size, st.st_mtime_ns

    def _open(self) -> sqlite3.Connection | None:
        if self._opened:
            return self._con
        self._opened = True
        self._path = _latest(self.codex_dir, "thread_history")
        self._signature = self._current_signature()
        if self._path is None or self._signature is None:
            return None
        con = None
        try:
            con = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
            cols = {r[1] for r in con.execute("PRAGMA table_info(thread_items)")}
            if _ITEM_COLUMNS <= cols:
                self._con = con
                return con
        except sqlite3.Error:
            pass
        if con is not None:
            con.close()
        return None

    def turns(self, thread_id: str) -> list[Turn] | None:
        """Turns of one thread, or None if it is not there or cannot be read safely right now."""
        con = self._open()
        if con is None:
            return None
        marks = ",".join("?" * len(_SKIPPED))
        out: list[Turn] = []
        self.skipped = 0
        try:
            for ms, itype, raw in con.execute(
                    "SELECT created_at_ms, item_type, item_json FROM thread_items "
                    f"WHERE thread_id=? AND item_type NOT IN ({marks}) ORDER BY rollout_ordinal",
                    (thread_id, *_SKIPPED)):
                try:
                    item = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    continue
                if isinstance(item, dict):
                    self.skipped += each_record([item], lambda it: out.extend(item_turns(itype, it, _iso(ms))))
        except sqlite3.Error:
            return None
        if self._current_signature() != self._signature:
            self.close()  # Codex woke up: what was read may be inconsistent
            return None
        return out or None

    def thread(self, thread_id: str) -> dict:
        """Folder, name and origin of a thread; {} if unknown."""
        if self._threads is None:
            self._threads = self._read_threads()
        return self._threads.get(thread_id, {})

    def _read_threads(self) -> dict[str, dict]:
        db = _latest(self.codex_dir, "state")
        if db is None:
            return {}
        try:
            with tempfile.TemporaryDirectory(prefix="agentsmind-") as tmp:
                copy = Path(tmp) / "state.sqlite"
                shutil.copy2(db, copy)
                wal = db.with_name(db.name + "-wal")
                if wal.is_file():
                    shutil.copy2(wal, copy.with_name("state.sqlite-wal"))
                con = sqlite3.connect(copy)
                try:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                    if "id" not in cols:
                        return {}
                    pick = [c for c in _THREAD_COLUMNS if c in cols]
                    return {str(r[0]).lower(): dict(zip(pick, r[1:]))
                            for r in con.execute(f"SELECT {', '.join(['id', *pick])} FROM threads")}
                finally:
                    con.close()
        except (OSError, sqlite3.Error):
            return {}


def is_subagent(source: Any, thread_source: Any = None) -> bool:
    """Codex marks subagents as source={"subagent": ...} (JSON text in SQLite) or thread_source="subagent"."""
    if isinstance(source, str) and source.lstrip().startswith("{"):
        try:
            source = json.loads(source)
        except ValueError:
            pass
    if isinstance(source, dict):
        return "subagent" in source
    return "subagent" in (source, thread_source)


def _failed(item: dict) -> bool:
    return str(item.get("status") or "").lower() in ("failed", "declined") or bool(item.get("error"))


def item_turns(itype: str, item: dict, ts: str | None) -> list[Turn]:
    from .codex import _INJECTED

    if itype in ("userMessage", "agentMessage"):
        text = text_of(item.get("content") if itype == "userMessage" else item.get("text"))
        if not text.strip() or text.lstrip().startswith(_INJECTED):
            return []
        return [Turn("user" if itype == "userMessage" else "assistant", MESSAGE, cut(text), ts)]

    if itype == "commandExecution":
        out = [Turn("assistant", TOOL_CALL, f"shell: {compact_json(item.get('command') or '')}", ts, tool="shell")]
        text, code = text_of(item.get("aggregatedOutput")), item.get("exitCode")
        if code is not None:
            text += f"\nexit_code: {code}"
        if text.strip():
            out.append(Turn("tool", TOOL_RESULT, cut(text), ts, is_error=code not in (0, None) or _failed(item)))
        return out

    if itype == "fileChange":
        changes = [c for c in item.get("changes") or [] if isinstance(c, dict)]
        files = [c["path"] for c in changes if isinstance(c.get("path"), str)]
        body = "\n".join(f"{c.get('path')}\n{text_of(c.get('diff'))}" for c in changes)
        return [Turn("assistant", TOOL_CALL, f"apply_patch: {compact_json(body)}", ts, tool="apply_patch",
                     is_error=_failed(item), files=list(dict.fromkeys(files)))]

    if itype == "mcpToolCall":
        name = ".".join(str(x) for x in (item.get("server"), item.get("tool")) if x) or "mcp"
        out = [Turn("assistant", TOOL_CALL, f"{name}: {compact_json(item.get('arguments'))}", ts, tool=name)]
        err = item.get("error")
        if err:
            text = (text_of(err.get("message")) if isinstance(err, dict) else text_of(err)) or compact_json(err)
        else:
            text = text_of(item.get("result"))
        if text.strip():
            out.append(Turn("tool", TOOL_RESULT, cut(text), ts, is_error=_failed(item)))
        return out

    if itype == "functionCallOutput":
        text = text_of(item.get("output"))
        return [Turn("tool", TOOL_RESULT, cut(text), ts, tool=item.get("name"))] if text.strip() else []

    if itype == "webSearch":
        out = [Turn("assistant", TOOL_CALL, f"web_search: {compact_json(item.get('query') or '')}", ts,
                    tool="web_search")]
        found = [" | ".join(str(r[k]) for k in ("title", "url", "snippet") if r.get(k))
                 for r in item.get("results") or [] if isinstance(r, dict)]
        if any(found):
            out.append(Turn("tool", TOOL_RESULT, cut("\n".join(f for f in found if f)), ts, tool="web_search"))
        return out

    if itype == "imageView" and isinstance(item.get("path"), str):
        return [Turn("assistant", TOOL_CALL, f"view_image: {item['path']}", ts, tool="view_image",
                     files=[item["path"]])]
    return []
