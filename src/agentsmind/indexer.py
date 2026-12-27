"""Incremental, read-only indexing of agent histories.

For every source file the index remembers its size, mtime, the byte offset
already read and a hash of its first 4 KB. On the next run:
  * unchanged file             -> skipped
  * same head, grown           -> only the new complete lines are read
  * head changed or shrank     -> the file is re-read from the start
  * file gone                  -> its turns, its session (once empty) and their
                                  traces in the index file are dropped
  * Codex rollout compressed   -> re-read from Codex's SQLite history; until that is
                                  possible the turns already indexed are kept
  * record of unknown shape    -> that record is skipped and counted, the rest is read
  * file that cannot be read   -> its turns stay as they were; an error is reported
  * whole agent folder missing -> nothing is dropped; an error is reported
                                  (a wrong path or an unplugged drive must not wipe the index)
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errorlog import log_error
from .lock import index_lock
from .model import ParseResult, SessionMeta, Turn
from .parsers import antigravity, claude_code, codex
from .parsers.codex_history import CodexHistory
from .redact import redact
from .store import IndexDamaged, IndexTooNew, Store, is_damage, now_iso

HEAD_BYTES = 4096


@dataclass
class IndexReport:
    scanned: int = 0
    updated: int = 0
    new_turns: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    per_agent: dict[str, int] = field(default_factory=dict)
    busy: bool = False
    skipped: dict[str, int] = field(default_factory=dict)  # agent -> records not understood

    def as_dict(self) -> dict:
        out = {"files_scanned": self.scanned, "files_updated": self.updated,
               "new_turns": self.new_turns, "files_removed": self.removed,
               "turns_by_agent": self.per_agent, "errors": self.errors[:20]}
        if self.skipped:
            out["skipped_records"] = self.skipped
        if self.busy:
            out["busy"] = True
            out["note"] = "another AgentsMind process is updating the index; nothing was read this time"
        return out


def _head(path: Path, upto: int) -> str:
    """'<n>:<sha256>' of the first n bytes already read (n <= 4 KB)."""
    n = min(upto, HEAD_BYTES)
    with open(path, "rb") as fh:
        return f"{n}:" + hashlib.sha256(fh.read(n)).hexdigest()


def _head_matches(path: Path, stored: str | None) -> bool:
    if not stored or ":" not in stored:
        return False
    n = int(stored.split(":", 1)[0])
    return _head(path, n) == stored if n > 0 else False


def _storable(value) -> str | None:
    """Text SQLite can hold, or None. Broken JSON escapes may leave half of a surrogate pair."""
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


def _clean(turns: list[Turn]) -> list[Turn]:
    for t in turns:
        t.text = redact(_storable(t.text) or "")
        t.files = [redact(f) for f in map(_storable, t.files) if f]
        t.role = _storable(t.role) or "unknown"
        t.ts = _storable(t.ts)
        t.tool = _storable(t.tool)
    return turns


def _clean_meta(meta: SessionMeta) -> None:
    meta.project = _storable(meta.project)
    meta.started_at = _storable(meta.started_at)
    meta.title = _storable(meta.title)
    if meta.title:
        meta.title = redact(meta.title)


def _stops_everything(exc: Exception) -> bool:
    """Trouble with the index itself (damaged, locked, disk full), not with one source file."""
    return is_damage(exc) or isinstance(exc, sqlite3.OperationalError)


class Indexer:
    def __init__(self, cfg: Config, store: Store, embedder=None):
        self.cfg = cfg
        self.store = store
        self.embedder = embedder

    def run(self, wait: float = 60.0) -> IndexReport:
        """Index new history. Waits up to ``wait`` seconds if another process is indexing;
        if it is still busy after that, returns a report with ``busy`` set and reads nothing."""
        lock = index_lock(self.store.path)
        if not lock.acquire(wait=wait):
            return IndexReport(busy=True)
        try:
            self.store.check_version()  # a newer AgentsMind may have upgraded the open file
            return self._run()
        except BaseException:
            try:
                self.store.con.rollback()  # do not keep the index locked for the other agents
            except sqlite3.Error:
                pass
            raise
        finally:
            lock.release()

    def _run(self) -> IndexReport:
        rep = IndexReport()
        for agent, step in (("claude_code", self._run_claude), ("codex", self._run_codex),
                            ("antigravity", self._run_antigravity)):
            try:
                step(rep)
            except Exception as e:  # one agent's folder must not take the other two down
                if _stops_everything(e):
                    raise
                rep.errors.append(f"{agent}: {type(e).__name__}: {e}")
        errors = [redact(_storable(e) or "") for e in rep.errors[:20]]
        before = json.loads(self.store.get_state("last_errors") or "[]")
        self.store.set_state("last_errors", json.dumps(errors, ensure_ascii=False))
        for e in errors:
            if e not in before:  # a lasting problem is met again every 30 seconds: log it once
                log_error(self.cfg, "index", e)
        for agent, n in rep.skipped.items():
            log_error(self.cfg, "index", f"{agent}: {n} new records of unknown shape were skipped")
        self.store.set_state("last_index", now_iso())
        return rep

    def _run_claude(self, rep: IndexReport) -> None:
        self._run_agent(rep, "claude_code",
                        [(p, None, "log") for p in claude_code.discover(self.cfg.claude_dir)])

    def _run_codex(self, rep: IndexReport) -> None:
        self._codex_titles = codex.read_titles(self.cfg.codex_dir)
        self._codex_history = CodexHistory(self.cfg.codex_dir)
        try:
            self._run_agent(rep, "codex", [(p, None, "log") for p in codex.discover_all(self.cfg.codex_dir)])
        finally:
            self._codex_history.close()

    def _run_antigravity(self, rep: IndexReport) -> None:
        ag = antigravity.discover(self.cfg.antigravity_dirs)
        self._summaries = {}
        for base in {b for _, b, _ in ag}:
            try:
                self._summaries[base] = antigravity.read_summaries(base)
            except Exception as e:  # noqa: BLE001 - only titles and project folders are lost
                rep.errors.append(f"antigravity summaries {base}: {e}")
                self._summaries[base] = {}
        self._run_agent(rep, "antigravity", [(p, b, k) for p, b, k in ag])

    # ------------------------------------------------------------------
    def _run_agent(self, rep: IndexReport, agent: str, items: list[tuple[Path, Path | None, str]]) -> None:
        seen = set()
        self._current = {str(p) for p, _, _ in items}
        for path, base, kind in items:
            rep.scanned += 1
            key = str(path)
            seen.add(key)
            try:
                with self.store.one_file():
                    added = self._index_file(rep, agent, path, base, kind)
            except Exception as e:
                if _stops_everything(e):
                    raise
                rep.errors.append(f"{agent} {path.name}: {type(e).__name__}: {e}")
                continue
            if added is not None:
                rep.updated += 1
                rep.new_turns += added
                rep.per_agent[agent] = rep.per_agent.get(agent, 0) + added
        roots = self._roots(agent)
        missing = [r for r in roots if not r.is_dir()]
        kept = set()
        removed = 0
        # Compressed but not readable yet: the session still exists, so keep what the index has.
        waiting = {codex.session_id_from_path(p) for p, _, _ in items
                   if p.suffix.lower() == ".zst" and self.store.file_state(str(p)) is None}
        for old in self.store.known_files(agent):
            if old in seen:
                continue
            root = next((r for r in roots if _under(old, r)), None)
            if root is not None and root in missing:
                kept.add(root)
                continue
            if waiting and codex.session_id_from_path(Path(old)) in waiting:
                continue
            self.store.forget_file(old)
            removed += 1
        for root in sorted(kept, key=str):
            rep.errors.append(f"{agent}: folder {root} is not available; its sessions were kept in the index")
        rep.removed += removed
        if removed:
            self.store.scrub()
        self.store.commit()

    def _roots(self, agent: str) -> list[Path]:
        if agent == "claude_code":
            return [self.cfg.claude_dir]
        if agent == "codex":
            return [self.cfg.codex_dir]
        return list(self.cfg.antigravity_dirs)

    def _index_file(self, rep: IndexReport, agent: str, path: Path, base: Path | None, kind: str) -> int | None:
        st = os.stat(path)
        key = str(path)
        prev = self.store.file_state(key)
        offset = 0
        skipped = 0
        session_key = None
        result = None
        if prev is not None and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns:
            return None
        if path.suffix.lower() == ".zst":
            result = self._parse(agent, path, base, kind, 0)
            if result.meta is None:  # not readable now: leave the index as it is and try again later
                return None
        if prev is not None:
            appendable = (
                kind in ("log", "transcript")
                and path.suffix.lower() != ".zst"
                and st.st_size >= prev["offset"] > 0
            )
            if appendable and _head_matches(path, prev["head"]):
                offset = prev["offset"]
                session_key = prev["session_key"]
                skipped = prev["skipped"]
            else:
                self.store.forget_file(key)

        if result is None:
            result = self._parse(agent, path, base, kind, offset)
        if result.meta is not None:
            if agent == "codex" and prev is None:
                # The same session under a file that is gone (compressed, unpacked or archived since).
                for old in self.store.session_files(result.meta.key):
                    if old not in self._current:
                        self.store.forget_file(old)
            if offset:
                result.meta.started_at = None
            _clean_meta(result.meta)
            self.store.upsert_session(result.meta)
            session_key = session_key or result.meta.key
        if session_key is None:
            return None
        turns = _clean(result.turns)
        ids = self.store.add_turns(session_key, key, turns)
        if self.embedder is not None and ids:
            self.embedder.embed_turns(self.store, ids, [t.text for t in turns])
        self.store.set_file_state(key, agent, session_key, kind, st.st_size, st.st_mtime_ns,
                                  result.new_offset, _head(path, result.new_offset),
                                  skipped + result.skipped)
        if result.skipped:
            rep.skipped[agent] = rep.skipped.get(agent, 0) + result.skipped
        return len(turns)

    def _parse(self, agent: str, path: Path, base: Path | None, kind: str, offset: int) -> ParseResult:
        if agent == "claude_code":
            return claude_code.parse(path, offset)
        if agent == "codex":
            return codex.parse(path, offset, getattr(self, "_codex_titles", None),
                               getattr(self, "_codex_history", None))
        if kind == "artifact":
            return antigravity.parse_artifact(path)
        return antigravity.parse_transcript(path, offset, base, self._summaries.get(base, {}))


def _under(path: str, root: Path) -> bool:
    r = os.path.normcase(os.path.abspath(str(root)))
    p = os.path.normcase(os.path.abspath(path))
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


class RebuildError(Exception):
    pass


def rebuild(cfg: Config, embedder=None, wait: float = 600.0) -> tuple[IndexReport, str]:
    """Re-read all agent history from scratch. Returns the report and how the old index was dropped.

    A readable index is emptied in place, so agents that have it open keep working (and
    written handoffs are kept). A damaged file is deleted and created anew; Windows refuses
    that while an agent's server has the file open, so the error asks to close the agents.
    """
    lock = index_lock(cfg.db_path)
    if not lock.acquire(wait=wait):
        raise RebuildError("another AgentsMind process is updating the index; try again in a minute")
    try:
        store: Store | None = None
        replaced = "damaged file replaced"
        try:
            store = Store(cfg.db_path)
            healthy = store.check() == "ok"
        except IndexDamaged:
            healthy = False
        except IndexTooNew:  # going back to an older AgentsMind: its index has to be made anew
            healthy, replaced = False, "file of a newer version replaced"
        if healthy:
            store.wipe()
            mode = "emptied in place"
        else:
            if store is not None:
                store.close()
            for suffix in ("", "-wal", "-shm"):
                p = cfg.db_path.with_name(cfg.db_path.name + suffix)
                try:
                    p.unlink(missing_ok=True)
                except PermissionError as e:
                    raise RebuildError(
                        f"cannot replace the index {cfg.db_path}: it is open in another program. "
                        "Close Codex, Antigravity and Claude Code, then run `agentsmind index --rebuild` again."
                    ) from e
            store = Store(cfg.db_path)
            mode = replaced
        try:
            rep = Indexer(cfg, store, embedder)._run()
        finally:
            store.close()
        return rep, mode
    finally:
        lock.release()
