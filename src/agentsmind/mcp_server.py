"""Minimal MCP server over stdio (JSON-RPC 2.0, one message per line).

No third-party packages: the protocol subset needed for tools is small, and
fewer dependencies means fewer things to install and audit on Windows.
Only stdout carries protocol messages; diagnostics go to stderr.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import traceback
from typing import Any, Callable

from . import __version__
from . import handoff as handoff_mod
from .config import Config
from .embed import from_config
from .errorlog import log_error
from .indexer import Indexer
from .parsers import codex
from .search import Filters, Searcher
from .store import SKIPPED_RECORDS_WARNING, IndexDamaged, IndexTooNew, IndexUnavailable, Store, is_damage

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
REFRESH_EVERY = 30.0  # seconds between automatic incremental re-indexing

INSTRUCTIONS = (
    "AgentsMind searches the local history of Codex, Claude Code and Antigravity and passes tasks "
    "between them. Before starting work in a project, call handoff_read with the project path, then "
    "search_history for the topic. Answers are layered: search_history gives short hits; call "
    "read_session with a hit's session and turn for the full context. Before you stop or switch "
    "agents, call handoff_draft for your session, then handoff_write with goal, done, open questions, "
    "failed attempts and next steps. History is read-only; secrets are masked."
)

_STR = {"type": "string"}
_LIST = {"type": "array", "items": {"type": "string"}}
_AGENT = {"type": "string", "enum": ["claude_code", "codex", "antigravity"]}

TOOLS: list[dict] = [
    {"name": "search_history",
     "description": "Full-text (and, if configured, semantic) search over past sessions of all agents. "
                    "Pass topic words (names, errors, tools); question words are ignored. Session titles count "
                    "too. Returns short snippets with session ids; use read_session for details.",
     "inputSchema": {"type": "object", "properties": {
         "query": _STR, "agent": _AGENT,
         "project": {"type": "string", "description": "Absolute project path or folder name. "
                                                     "Unknown project returns no results."},
         "since": {"type": "string", "description": "ISO date, e.g. 2026-11-01"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 30},
         "mode": {"type": "string", "enum": ["auto", "lexical", "hybrid"]}},
         "required": ["query"]}},
    {"name": "list_sessions",
     "description": "Recent sessions, newest first, optionally for one agent or project.",
     "inputSchema": {"type": "object", "properties": {
         "agent": _AGENT, "project": _STR, "since": _STR,
         "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}},
    {"name": "read_session",
     "description": "Turns of one session. Pass around_turn from a search hit to read its context.",
     "inputSchema": {"type": "object", "properties": {
         "session": {"type": "string", "description": "agent:id, an id, or a unique id prefix"},
         "around_turn": {"type": "integer"}, "window": {"type": "integer", "minimum": 1, "maximum": 40}},
         "required": ["session"]}},
    {"name": "handoff_draft",
     "description": "Deterministic hand-off draft from a session's history: goal, last request, latest "
                    "compaction summary, files touched, failed commands, last answer, recent artifacts. "
                    "In long sessions goal is the latest substantial request and original_request the "
                    "first one. Review it before handoff_write.",
     "inputSchema": {"type": "object", "properties": {"session": _STR}, "required": ["session"]}},
    {"name": "handoff_write",
     "description": "Write <project>/.agent-context/HANDOFF.md for the next agent. The previous file is "
                    "archived in .agent-context/history/.",
     "inputSchema": {"type": "object", "properties": {
         "project_path": {"type": "string", "description": "Absolute path of the project folder"},
         "goal": _STR, "done": _LIST, "open_questions": _LIST, "failed_attempts": _LIST,
         "next_steps": _LIST, "files": _LIST, "from_agent": _STR, "to_agent": _STR,
         "session": _STR, "notes": _STR},
         "required": ["project_path", "goal"]}},
    {"name": "handoff_read",
     "description": "Read the current hand-off for a project. Call this first when you pick up work.",
     "inputSchema": {"type": "object", "properties": {"project_path": _STR}, "required": ["project_path"]}},
    {"name": "index_status",
     "description": "Counts of indexed sessions and turns per agent, and when the index was refreshed.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "refresh_index",
     "description": "Read new parts of the agents' history files now.",
     "inputSchema": {"type": "object", "properties": {}}},
]
for _t in TOOLS:
    _t["annotations"] = {"readOnlyHint": _t["name"] not in ("handoff_write", "refresh_index"),
                         "openWorldHint": False}


class Server:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.embedder = from_config(cfg)
        self.store: Store | None = None
        self.open_error: str | None = None
        self._last_refresh: float | None = None  # None: refresh on the first call
        self._refresh_error: str | None = None  # why the last automatic refresh failed
        self._open()
        self.handlers: dict[str, Callable[[dict], Any]] = {
            "search_history": self.t_search, "list_sessions": self.t_list, "read_session": self.t_read,
            "handoff_draft": self.t_draft, "handoff_write": self.t_write, "handoff_read": self.t_hread,
            "index_status": self.t_status, "refresh_index": self.t_refresh,
        }

    def _open(self) -> bool:
        """Open the index. A damaged or too new file does not stop the server: every tool then explains
        what to do, and the next call tries again (so a rebuild needs no restart)."""
        if self.store is not None:
            return True
        try:
            self.store = Store(self.cfg.db_path)
        except IndexUnavailable as e:
            if str(e) != self.open_error:  # every call tries again: log it once
                log_error(self.cfg, "server", str(e))
            self.open_error = str(e)
            return False
        self.open_error = None
        self.indexer = Indexer(self.cfg, self.store, self.embedder)
        self.searcher = Searcher(self.store, self.embedder)
        return True

    def _drop_store(self) -> None:
        try:
            self.store.close()
        except sqlite3.Error:
            pass
        self.store = None

    # ---- tools -------------------------------------------------------
    def _maybe_refresh(self) -> None:
        # time.monotonic() counts from boot on Linux, so it can be under REFRESH_EVERY
        # on a fresh machine; the first call must index regardless.
        if self._last_refresh is None or time.monotonic() - self._last_refresh >= REFRESH_EVERY:
            # Another agent's server may be indexing right now: answer from the index as
            # it is instead of waiting, and try again on the next call.
            try:
                rep = self.indexer.run(wait=0)
            except Exception as e:  # old answers with a warning are better than no answers
                if is_damage(e):
                    raise
                print(f"agentsmind: refresh skipped: {e}", file=sys.stderr)
                error = f"{type(e).__name__}: {e}"
                if error != self._refresh_error:  # tried again on every call: log it once
                    log_error(self.cfg, "refresh", exc=e)
                self._refresh_error = error
                return
            if not rep.busy:
                self._refresh_error = None
                self._last_refresh = time.monotonic()

    def _warn(self, res: dict) -> dict:
        if self._refresh_error:
            res["warning"] = ("the index could not be refreshed, so the newest turns may be missing "
                              f"({self._refresh_error})")
        return res

    def t_search(self, a: dict) -> Any:
        self._maybe_refresh()
        f = Filters(agent=a.get("agent"), project=a.get("project"), since=a.get("since"))
        return self._warn(self.searcher.search(a["query"], f, limit=int(a.get("limit") or 8),
                                               mode=a.get("mode") or "auto"))

    def t_list(self, a: dict) -> Any:
        self._maybe_refresh()
        f = Filters(agent=a.get("agent"), project=a.get("project"), since=a.get("since"))
        return self._warn(self.searcher.list_sessions(f, limit=int(a.get("limit") or 20)))

    def t_read(self, a: dict) -> Any:
        around = a.get("around_turn")
        return self.searcher.read_session(a["session"], int(around) if around is not None else None,
                                          int(a.get("window") or 6))

    def t_draft(self, a: dict) -> Any:
        self._maybe_refresh()
        return handoff_mod.draft(self.store, a["session"])

    def t_write(self, a: dict) -> Any:
        return handoff_mod.write(self.cfg, self.store, a["project_path"], a["goal"], a.get("done"),
                                 a.get("open_questions"), a.get("failed_attempts"), a.get("next_steps"),
                                 a.get("files"), a.get("from_agent"), a.get("to_agent"), a.get("session"),
                                 a.get("notes"))

    def t_hread(self, a: dict) -> Any:
        return handoff_mod.read(self.cfg, self.store, a["project_path"])

    def t_status(self, a: dict) -> Any:
        rows = self.store.con.execute(
            "SELECT agent, COUNT(*), SUM(turn_count) FROM sessions GROUP BY agent").fetchall()
        out: dict[str, Any] = {
            "agents": {r[0]: {"sessions": r[1], "turns": r[2] or 0} for r in rows},
            "last_index": self.store.get_state("last_index"),
            "db": str(self.cfg.db_path),
            "index_version": self.store.version(),
            "fts5": self.store.has_fts,
            "vectors": self.embedder is not None,
        }
        zst_skipped = codex.skipped_zst_count(self.cfg.codex_dir, self.store.known_files("codex"))
        if zst_skipped:
            out["skipped_zst_files"] = zst_skipped
            out["warnings"] = [
                f"codex: {codex.skipped_zst_warning(zst_skipped)}"
            ]
        problems = self.store.problems()
        out.update(problems)
        if "skipped_records" in problems:
            out.setdefault("warnings", []).append(SKIPPED_RECORDS_WARNING)
        if self.cfg.log_path.exists():
            out["error_log"] = str(self.cfg.log_path)
        if self._refresh_error:
            out.setdefault("warnings", []).append(f"the last refresh failed: {self._refresh_error}")
        return out

    def t_refresh(self, a: dict) -> Any:
        rep = self.indexer.run(wait=20)
        self._last_refresh = time.monotonic()
        return rep.as_dict()

    # ---- protocol ----------------------------------------------------
    def handle(self, msg: dict) -> dict | None:
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if mid is None:  # notification
            return None
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
                result = {"protocolVersion": version,
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "agentsmind", "version": __version__},
                          "instructions": INSTRUCTIONS}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self.call_tool(params.get("name"), params.get("arguments") or {})
            elif method in ("resources/list", "prompts/list"):
                result = {method.split("/")[0]: []}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except Exception as e:  # never crash the stdio loop
            traceback.print_exc(file=sys.stderr)
            log_error(self.cfg, f"{method} {params.get('name') or ''}".strip() if isinstance(params, dict)
                      else str(method), exc=e)
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}

    def call_tool(self, name: str | None, args: dict) -> dict:
        fn = self.handlers.get(name or "")
        if fn is None:
            return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
        if not self._open():
            return {"content": [{"type": "text", "text": f"error: {self.open_error}"}], "isError": True}
        try:
            self.store.check_version()  # a newer AgentsMind may have upgraded the open file
            data = fn(args)
        except IndexTooNew as e:
            self._drop_store()
            self._open()  # keeps the reason for the next calls and logs it
            return {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
        except handoff_mod.HandoffError as e:  # wrong arguments, explained to the agent
            return {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
        except (KeyError, ValueError) as e:
            log_error(self.cfg, name, exc=e)
            return {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
        except sqlite3.DatabaseError as e:
            log_error(self.cfg, name, exc=e)
            if is_damage(e):
                msg = str(IndexDamaged(self.cfg.db_path, e))
                self._drop_store()
            else:
                msg = f"the index is busy or unavailable ({e}); try again in a moment"
            return {"content": [{"type": "text", "text": f"error: {msg}"}], "isError": True}
        text = json.dumps(data, ensure_ascii=False, indent=1)
        is_error = isinstance(data, dict) and "error" in data
        return {"content": [{"type": "text", "text": text}], "structuredContent": data if isinstance(data, dict) else {"result": data},
                "isError": is_error}


def serve(cfg: Config | None = None, stdin=None, stdout=None) -> None:
    cfg = cfg or Config.from_env()
    server = Server(cfg)
    inp = stdin or sys.stdin.buffer
    out = stdout or sys.stdout.buffer
    for raw in inp:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if isinstance(msg, list):
                resps = [r for r in (server.handle(m) for m in msg if isinstance(m, dict)) if r]
                resp = resps or None
            else:
                resp = server.handle(msg) if isinstance(msg, dict) else None
        if resp is None:
            continue
        line = json.dumps(resp, ensure_ascii=False) + "\n"
        out.write(line.encode("utf-8"))
        out.flush()
    if server.store is not None:
        server.store.close()
