"""SQLite index: sessions, turns, a full-text index, handoffs and file offsets."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

from .config import normalize_project
from .model import SessionMeta, Turn

# Number of the index layout, kept in the file as PRAGMA user_version (0: made before numbering).
# Raise it when an older AgentsMind could no longer work with the file, and add a step to Store._upgrade.
INDEX_VERSION = 1

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    session_key TEXT,
    kind TEXT NOT NULL DEFAULT 'log',
    size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    offset INTEGER NOT NULL DEFAULT 0,
    head TEXT,
    skipped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    session_id TEXT NOT NULL,
    project TEXT,
    project_key TEXT,
    title TEXT,
    started_at TEXT,
    updated_at TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    subagent INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sessions_project ON sessions(project_key);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY,
    session_key TEXT NOT NULL,
    source_path TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts TEXT,
    tool TEXT,
    is_error INTEGER NOT NULL DEFAULT 0,
    files TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_session ON turns(session_key, seq);
CREATE INDEX IF NOT EXISTS turns_source ON turns(source_path);
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    project_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    from_agent TEXT,
    to_agent TEXT,
    session_key TEXT,
    path TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vectors (
    turn_id INTEGER PRIMARY KEY,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    text, tool, files,
    content='turns', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
  INSERT INTO turns_fts(rowid, text, tool, files) VALUES (new.id, new.text, new.tool, new.files);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, text, tool, files) VALUES ('delete', old.id, old.text, old.tool, old.files);
END;
"""


_DAMAGE_MARKERS = ("malformed", "not a database", "file is encrypted", "disk image", "corrupt")

SKIPPED_RECORDS_WARNING = (
    "some history records have an unknown shape and were skipped or read only partly; the agent may have "
    "changed its format: update AgentsMind, then run `agentsmind index --rebuild`")


class IndexUnavailable(Exception):
    """The index cannot be used until the user does something; the text says what."""


class IndexDamaged(IndexUnavailable):
    """The index file cannot be read; it has to be rebuilt from the agents' history."""

    def __init__(self, path: Path, cause: Exception | str):
        self.path = path
        super().__init__(
            f"the AgentsMind index {path} is damaged ({cause}). Rebuild it with "
            "`agentsmind index --rebuild`; if it says the file is in use, close Codex, "
            "Antigravity and Claude Code first.")


class IndexTooNew(IndexUnavailable):
    """A newer AgentsMind has changed the index layout; this version must not touch the file."""

    def __init__(self, path: Path, found: int):
        super().__init__(
            f"the AgentsMind index {path} was made by a newer AgentsMind (index version {found}, this program "
            f"knows {INDEX_VERSION}). Restart this agent if AgentsMind was just updated; otherwise update AgentsMind. "
            "To stay on this version, close Codex, Antigravity and Claude Code and run `agentsmind index --rebuild`.")


def is_damage(exc: BaseException) -> bool:
    """True for SQLite errors that mean a broken file, not a busy or missing one."""
    return isinstance(exc, sqlite3.DatabaseError) and any(m in str(exc).lower() for m in _DAMAGE_MARKERS)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # Several agents run their own server on this file: wait for a busy writer
        # instead of failing at once with "database is locked".
        self.con = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        try:
            self.con.execute("PRAGMA busy_timeout=30000")
            # Freed pages are overwritten with zeros, so text of a forgotten session
            # does not linger inside the index file.
            self.con.execute("PRAGMA secure_delete=ON")
            self.check_version()  # before anything is written
            self.con.executescript(SCHEMA)
            self._upgrade()
            try:
                self.con.executescript(FTS_SCHEMA)
                self.has_fts = True
            except sqlite3.OperationalError as e:  # SQLite built without FTS5
                if is_damage(e):
                    raise
                self.has_fts = False
            self.con.commit()
        except IndexTooNew:
            self.con.close()
            raise
        except sqlite3.DatabaseError as e:
            self.con.close()
            if is_damage(e):
                raise IndexDamaged(path, e) from e
            raise

    def version(self) -> int:
        return self.con.execute("PRAGMA user_version").fetchone()[0]

    def check_version(self) -> None:
        """Raise if a newer AgentsMind has upgraded the file, maybe while it was open here."""
        found = self.version()
        if found > INDEX_VERSION:
            raise IndexTooNew(self.path, found)

    def _upgrade(self) -> None:
        """Bring an index made by an older version up to date without a rebuild: all steps or none."""
        if self.version() == INDEX_VERSION:
            return
        try:
            self.con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            # Another process is writing. Without the new columns nothing works; the rest can wait
            # for the next start.
            if is_damage(e) or self._missing_columns():
                raise
            return
        try:
            self.check_version()  # another process may have been faster
            if self.version() < 1:
                for table, column in self._missing_columns():
                    self.con.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
                self._fix_project_keys()
            self.con.execute(f"PRAGMA user_version={INDEX_VERSION}")
            self.con.commit()
        except BaseException:
            self.con.rollback()
            raise

    def _missing_columns(self) -> list[tuple[str, str]]:
        return [(table, column) for table, column in (("sessions", "subagent"), ("files", "skipped"))
                if column not in {r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}]

    def _fix_project_keys(self) -> None:
        """Older versions kept the Windows long-path prefix in keys, so a project filter missed those sessions."""
        rows = self.con.execute("SELECT key, project_key FROM sessions WHERE project_key LIKE '//?/%'").fetchall()
        self.con.executemany("UPDATE sessions SET project_key=? WHERE key=?",
                             [(normalize_project(r[1]), r[0]) for r in rows])

    def close(self) -> None:
        self.con.close()

    # ---- files -----------------------------------------------------------
    def file_state(self, path: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()

    def set_file_state(self, path: str, agent: str, session_key: str | None, kind: str,
                       size: int, mtime_ns: int, offset: int, head: str | None, skipped: int = 0) -> None:
        self.con.execute(
            "INSERT INTO files(path, agent, session_key, kind, size, mtime_ns, offset, head, skipped) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET agent=excluded.agent, "
            "session_key=excluded.session_key, kind=excluded.kind, size=excluded.size, "
            "mtime_ns=excluded.mtime_ns, offset=excluded.offset, head=excluded.head, "
            "skipped=excluded.skipped",
            (path, agent, session_key, kind, size, mtime_ns, offset, head, skipped))

    def forget_file(self, path: str) -> None:
        """Drop everything indexed from one source file; drop its session once nothing of it is left."""
        row = self.con.execute("SELECT session_key FROM files WHERE path=?", (path,)).fetchone()
        keys = {r[0] for r in self.con.execute("SELECT DISTINCT session_key FROM turns WHERE source_path=?", (path,))}
        self.con.execute("DELETE FROM vectors WHERE turn_id IN (SELECT id FROM turns WHERE source_path=?)", (path,))
        self.con.execute("DELETE FROM turns WHERE source_path=?", (path,))
        self.con.execute("DELETE FROM files WHERE path=?", (path,))
        if row and row[0]:
            keys.add(row[0])
        for key in keys:
            left = self.con.execute("SELECT 1 FROM turns WHERE session_key=? LIMIT 1", (key,)).fetchone() or \
                self.con.execute("SELECT 1 FROM files WHERE session_key=? LIMIT 1", (key,)).fetchone()
            if left:
                self.con.execute("UPDATE sessions SET turn_count=(SELECT COUNT(*) FROM turns WHERE session_key=?) "
                                 "WHERE key=?", (key, key))
            else:
                self.con.execute("DELETE FROM sessions WHERE key=?", (key,))

    def scrub(self) -> None:
        """After forgetting files: rebuild the full-text index without the deleted words and
        fold the write-ahead log into the main file, so no copy of the deleted text is kept."""
        if self.has_fts:
            self.con.execute("INSERT INTO turns_fts(turns_fts) VALUES('optimize')")
        self.con.commit()
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def vacuum(self) -> None:
        """Rewrite the whole index file (also clears traces left by versions without secure_delete)."""
        self.scrub()
        self.con.execute("VACUUM")
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def check(self) -> str:
        """SQLite's own quick integrity check: 'ok' or the first problem found."""
        try:
            return str(self.con.execute("PRAGMA quick_check").fetchone()[0])
        except sqlite3.DatabaseError as e:
            return str(e)

    def wipe(self) -> None:
        """Empty everything taken from agent histories (written handoffs stay) and shrink the file."""
        self.con.commit()
        self.con.executescript(
            "DROP TRIGGER IF EXISTS turns_ai; DROP TRIGGER IF EXISTS turns_ad; DROP TABLE IF EXISTS turns_fts; "
            "DELETE FROM vectors; DELETE FROM turns; DELETE FROM sessions; DELETE FROM files; DELETE FROM state;")
        if self.has_fts:
            self.con.executescript(FTS_SCHEMA)
        self.con.commit()
        self.con.execute("VACUUM")
        self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @contextmanager
    def one_file(self) -> Iterator[None]:
        """Changes for one source file: all of them or, after an error, none."""
        self.con.execute("SAVEPOINT one_file")
        try:
            yield
        except BaseException:
            if self.con.in_transaction:  # SQLite may have rolled everything back itself (disk full)
                self.con.execute("ROLLBACK TO one_file")
                self.con.execute("RELEASE one_file")
            raise
        self.con.execute("RELEASE one_file")

    def problems(self) -> dict:
        """What the index could not read: records skipped per agent and errors of the last run."""
        out: dict = {}
        skipped = {r[0]: r[1] for r in self.con.execute(
            "SELECT agent, SUM(skipped) FROM files GROUP BY agent HAVING SUM(skipped) > 0")}
        if skipped:
            out["skipped_records"] = skipped
        errors = json.loads(self.get_state("last_errors") or "[]")
        if errors:
            out["last_errors"] = errors
        return out

    def known_files(self, agent: str) -> list[str]:
        return [r[0] for r in self.con.execute("SELECT path FROM files WHERE agent=?", (agent,))]

    def session_files(self, session_key: str) -> list[str]:
        return [r[0] for r in self.con.execute("SELECT path FROM files WHERE session_key=?", (session_key,))]

    # ---- sessions --------------------------------------------------------
    def upsert_session(self, meta: SessionMeta) -> None:
        self.con.execute(
            "INSERT INTO sessions(key, agent, session_id, project, project_key, title, started_at, subagent) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "project=COALESCE(excluded.project, sessions.project), "
            "project_key=COALESCE(excluded.project_key, sessions.project_key), "
            "title=COALESCE(excluded.title, sessions.title), "
            "started_at=COALESCE(sessions.started_at, excluded.started_at), "
            "subagent=MAX(sessions.subagent, excluded.subagent)",
            (meta.key, meta.agent, meta.session_id, meta.project, normalize_project(meta.project),
             meta.title, meta.started_at, int(bool(meta.extra.get("subagent")))))

    def add_turns(self, session_key: str, source_path: str, turns: Iterable[Turn]) -> list[int]:
        turns_list = list(turns)
        row = self.con.execute("SELECT COALESCE(MAX(seq), -1) FROM turns WHERE session_key=?",
                               (session_key,)).fetchone()
        seq = row[0] + 1
        ids: list[int] = []
        last_ts = None
        if turns_list:
            max_id = self.con.execute("SELECT COALESCE(MAX(id), 0) FROM turns").fetchone()[0]
            rows = []
            for i, t in enumerate(turns_list):
                tid = max_id + 1 + i
                ids.append(tid)
                rows.append((
                    tid, session_key, source_path, seq + i, t.role, t.kind, t.ts, t.tool,
                    int(t.is_error), "\n".join(t.files) if t.files else None, t.text,
                ))
                last_ts = t.ts or last_ts
            self.con.executemany(
                "INSERT INTO turns(id, session_key, source_path, seq, role, kind, ts, tool, is_error, files, text) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        self.con.execute(
            "UPDATE sessions SET turn_count=(SELECT COUNT(*) FROM turns WHERE session_key=?), "
            "updated_at=COALESCE(?, updated_at, started_at) WHERE key=?",
            (session_key, last_ts, session_key))
        return ids

    def get_session(self, key: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()

    def resolve_session(self, ref: str) -> sqlite3.Row | None:
        """Accept 'agent:id', a full id or a unique id prefix (>= 6 chars)."""
        row = self.get_session(ref)
        if row:
            return row
        rows = self.con.execute("SELECT * FROM sessions WHERE session_id=?", (ref,)).fetchall()
        if len(rows) == 1:
            return rows[0]
        if len(ref) >= 6:
            rows = self.con.execute("SELECT * FROM sessions WHERE session_id LIKE ? LIMIT 2",
                                    (ref.replace("%", "") + "%",)).fetchall()
            if len(rows) == 1:
                return rows[0]
        return None

    def turns(self, session_key: str, start: int = 0, end: int | None = None) -> list[sqlite3.Row]:
        if end is None:
            end = 1 << 62
        return self.con.execute(
            "SELECT * FROM turns WHERE session_key=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (session_key, start, end)).fetchall()

    def commit(self) -> None:
        self.con.commit()

    def get_state(self, k: str) -> str | None:
        r = self.con.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def set_state(self, k: str, v: str) -> None:
        self.con.execute("INSERT INTO state(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
        self.con.commit()
