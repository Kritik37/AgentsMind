"""Codex (CLI and desktop app): ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
and ~/.codex/archived_sessions/rollout-*.jsonl

Current format, one envelope per line:
  {"timestamp", "type":"session_meta", "payload":{"id","cwd","timestamp","originator",...}}
  {"timestamp", "type":"response_item", "payload":{"type":"message","role","content":[
        {"type":"input_text"|"output_text","text"}]}}
  {"timestamp", "type":"response_item", "payload":{"type":"function_call","name","arguments","call_id"}}
  {"timestamp", "type":"response_item", "payload":{"type":"function_call_output","call_id","output"}}
  {"timestamp", "type":"response_item", "payload":{"type":"custom_tool_call","name","input"}}
  {"timestamp", "type":"response_item", "payload":{"type":"agent_message","author","recipient","content":[...]}}
  {"timestamp", "type":"response_item", "payload":{"type":"reasoning", ...}} skipped
  {"timestamp", "type":"event_msg", ...}     duplicates of the above, skipped
  {"timestamp", "type":"turn_context", ...}  model settings, skipped
  {"timestamp", "type":"token_usage_record"|"world_state", ...}  skipped
  {"timestamp", "type":"compacted", "payload":{"message","retained_context","replacement_history"}}
  session_index.jsonl  read-only session titles ({"id", "thread_name"})

Old rollouts are compressed to .jsonl.zst. Their text is taken from Codex's own SQLite
history (see codex_history.py); Python 3.14+ can also unpack the file itself.

Legacy format (early 2025): the first line is the bare meta object
{"id","timestamp","instructions"} and later lines are bare items
{"type":"message","role",...}.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

try:
    from compression import zstd as _zstd  # Python 3.14+
except ImportError:
    _zstd = None

from ..model import MESSAGE, SUMMARY, TOOL_CALL, TOOL_RESULT, ParseResult, SessionMeta, Turn
from .codex_history import CodexHistory, is_subagent
from .common import (compact_json, cut, each_record, files_from_args, iter_files, read_jsonl_tail, str_or_none,
                     text_of)

AGENT = "codex"

_INJECTED = ("<environment_context>", "<user_instructions>", "# AGENTS.md instructions",
             "<permissions instructions>", "<user_shell_command>", "<turn_aborted>")
_UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
_EXIT_RE = re.compile(
    r"""(?:exit[_ ]?code|exited with code|exit status|return[_ ]?code)["']?\s*(?:[:=]\s*|\s+)(-?\d+)""",
    re.I,
)
_SKIP_RAW_LINE_RE = re.compile(
    rb'^\{\s*(?:"(?:timestamp|ordinal)"\s*:\s*(?:"[^"]*"|\d+)\s*,\s*){0,4}"type"\s*:\s*'
    rb'"(?:event_msg|turn_context|token_usage_record|world_state|inter_agent_communication_metadata)"'
)


def _skip_raw_line(raw: bytes) -> bool:
    return _SKIP_RAW_LINE_RE.match(raw) is not None


def read_titles(codex_dir: Path) -> dict[str, str]:
    """Read session_id (lowercased) -> thread_name from session_index.jsonl (read-only)."""
    idx = codex_dir / "session_index.jsonl"
    if not idx.is_file():
        return {}
    titles: dict[str, str] = {}
    try:
        with open(idx, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(rec, dict):
                    continue
                sid = rec.get("id")
                name = rec.get("thread_name")
                if isinstance(sid, str) and sid.strip() and isinstance(name, str) and name.strip():
                    titles[sid.strip().lower()] = name.strip()
    except OSError:
        return titles
    return titles


def _compacted_summary(payload: dict) -> str:
    """Extract readable summary text from a compacted record."""
    direct = text_of(payload.get("message")).strip()
    if direct:
        return direct

    parts: list[str] = []
    seen: set[str] = set()

    def _add(label: str, raw: str) -> None:
        txt = raw.strip()
        if not txt or txt.lstrip().startswith(_INJECTED) or txt in seen:
            return
        seen.add(txt)
        parts.append(f"{label}: {txt}" if label else txt)

    rc = payload.get("retained_context")
    if isinstance(rc, dict):
        ordered: list[tuple[int, str, str]] = []
        for idx_i, (key, label) in enumerate((("user_messages", "user"), ("assistant_messages", "assistant"))):
            for pos, el in enumerate(rc.get(key) or []):
                if isinstance(el, dict):
                    txt = text_of(el.get("text") or el.get("content"))
                    order = el.get("order") if isinstance(el.get("order"), int) else (idx_i * 10000 + pos)
                    ordered.append((order, label, txt))
                elif isinstance(el, str):
                    ordered.append((idx_i * 10000 + pos, label, el))
        ordered.sort(key=lambda x: x[0])
        for _, label, txt in ordered:
            _add(label, txt)
        for el in rc.get("verified_answers") or []:
            _add("verified", text_of(el))

    for item in payload.get("replacement_history") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "message":
            continue
        role = item.get("role")
        if role in ("developer", "system"):
            continue
        _add(str(role or ""), text_of(item.get("content")))

    return "\n".join(parts)


def has_zstd() -> bool:
    return _zstd is not None


def _jsonl_files(codex_dir: Path) -> list[Path]:
    files = list(iter_files(codex_dir / "sessions", "**/rollout-*.jsonl"))
    files += list(iter_files(codex_dir / "archived_sessions", "**/rollout-*.jsonl"))
    return files


def discover_zst(codex_dir: Path) -> list[Path]:
    """Compressed .jsonl.zst rollouts whose session id is not already present as .jsonl."""
    plain_ids = {session_id_from_path(p).lower() for p in _jsonl_files(codex_dir)}
    raw = list(iter_files(codex_dir / "sessions", "**/rollout-*.jsonl.zst"))
    raw += list(iter_files(codex_dir / "archived_sessions", "**/rollout-*.jsonl.zst"))
    out: list[Path] = []
    seen = set(plain_ids)
    for p in raw:
        sid = session_id_from_path(p).lower()
        if sid not in seen:
            seen.add(sid)
            out.append(p)
    return out


def skipped_zst_count(codex_dir: Path, indexed: Iterable[str] = ()) -> int:
    """Compressed sessions that are not in the index (``indexed``: source paths it holds)."""
    if has_zstd():
        return 0
    known = set(indexed)
    return sum(1 for p in discover_zst(codex_dir) if str(p) not in known)


def skipped_zst_warning(count: int) -> str:
    return (f"{count} compressed .jsonl.zst session file(s) not indexed yet: close Codex and run "
            "`agentsmind index` (their text is read from Codex's SQLite history while Codex is not "
            "writing to it), or use Python 3.14+")


def discover(codex_dir: Path) -> list[Path]:
    files = _jsonl_files(codex_dir)
    if has_zstd():
        files += discover_zst(codex_dir)
    return files


def discover_all(codex_dir: Path) -> list[Path]:
    """Every rollout, including compressed ones that may turn out to be unreadable for now."""
    return _jsonl_files(codex_dir) + discover_zst(codex_dir)


def session_id_from_path(path: Path) -> str:
    m = _UUID_RE.search(path.stem)
    return m.group(1) if m else path.stem


def _item_turns(item: dict, ts: str | None) -> list[Turn]:
    itype = item.get("type")
    if itype in (None, "message") and item.get("role"):
        role = item["role"]
        if role in ("developer", "system"):
            return []
        text = text_of(item.get("content"))
        if not text.strip() or text.lstrip().startswith(_INJECTED):
            return []
        return [Turn(role, MESSAGE, cut(text), ts)]
    if itype == "agent_message":
        text = text_of(item.get("content")).strip()
        if not text or text.lstrip().startswith(_INJECTED):
            return []
        author = str(item.get("author") or "").strip()
        role = "user" if author.lower() == "user" else "assistant"
        prefix = f"[{author}] " if author else ""
        return [Turn(role, MESSAGE, cut(prefix + text), ts)]
    if itype in ("function_call", "custom_tool_call", "local_shell_call"):
        name = item.get("name") or itype
        args = item.get("arguments") if "arguments" in item else item.get("input", item.get("action"))
        return [Turn("assistant", TOOL_CALL, f"{name}: {compact_json(args)}", ts,
                     tool=name, files=files_from_args(args))]
    if itype in ("function_call_output", "custom_tool_call_output"):
        out = item.get("output")
        if isinstance(out, dict):
            text = text_of(out)
        else:
            text = str(out or "")
            try:  # output is often a JSON string {"output": "...", "metadata": {"exit_code": 1}}
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    text = text_of(parsed.get("output", parsed)) + (
                        f"\nexit_code: {parsed['metadata'].get('exit_code')}"
                        if isinstance(parsed.get("metadata"), dict) and "exit_code" in parsed["metadata"] else "")
            except (json.JSONDecodeError, ValueError):
                pass
        matches = list(_EXIT_RE.finditer(text))
        is_error = bool(matches and matches[-1].group(1) not in ("0",))
        return [Turn("tool", TOOL_RESULT, cut(text), ts, is_error=is_error)]
    return []


def _lookup_title(titles: dict[str, str] | None, *candidates: str | None) -> str | None:
    if not titles:
        return None
    for c in candidates:
        if isinstance(c, str) and c.lower() in titles:
            return titles[c.lower()]
    return None


def _read_zst_records(path: Path) -> tuple[list[dict], int]:
    if _zstd is None:
        return [], 0
    raw_bytes = path.read_bytes()
    data = _zstd.decompress(raw_bytes)
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    records: list[dict] = []
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw or _skip_raw_line(raw):
            continue
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records, len(raw_bytes)


def _parse_from_history(path: Path, titles: dict[str, str] | None, history: CodexHistory) -> ParseResult | None:
    sid = session_id_from_path(path)
    # A continued chat is stored as rollout-...-<id>_<continuation id>; its text is under the latter.
    for tid in reversed(_UUID_RE.findall(path.name)):
        turns = history.turns(tid.lower())
        if turns:
            break
    else:
        return None
    info = history.thread(sid.lower())
    sub = is_subagent(info.get("source"), info.get("thread_source"))
    title = _lookup_title(titles, sid) or info.get("name") or None
    if sub and not title:
        title = "subagent " + str(info.get("agent_nickname") or info.get("agent_role") or sid[:8])
    meta = SessionMeta(agent=AGENT, session_id=sid, project=info.get("cwd") or None, title=title,
                       started_at=turns[0].ts, extra={"native_id": sid, "subagent": sub})
    return ParseResult(meta=meta, turns=turns, new_offset=path.stat().st_size,
                       skipped=history.skipped)


def parse(path: Path, offset: int = 0, titles: dict[str, str] | None = None,
          history: CodexHistory | None = None) -> ParseResult:
    if path.suffix.lower() == ".zst":
        from_db = _parse_from_history(path, titles, history) if history is not None else None
        if from_db is not None:
            return from_db
        if _zstd is None:
            return ParseResult(meta=None, turns=[], new_offset=0)
        try:
            records, new_offset = _read_zst_records(path)
        except _zstd.ZstdError:
            return ParseResult(meta=None, turns=[], new_offset=0)
        offset = 0
    else:
        records, new_offset = read_jsonl_tail(path, offset, skip_line=_skip_raw_line)
    meta: SessionMeta | None = None
    turns: list[Turn] = []
    sid = session_id_from_path(path)

    def read(numbered: tuple[int, dict]) -> None:
        nonlocal meta
        i, rec = numbered
        rtype = rec.get("type")
        ts = rec.get("timestamp")
        if rtype == "session_meta":
            p = rec.get("payload") or {}
            if meta is None:
                native_id = p.get("id")
                meta = SessionMeta(agent=AGENT, session_id=sid,
                                   project=str_or_none(p.get("cwd")),
                                   title=_lookup_title(titles, native_id, sid),
                                   started_at=p.get("timestamp") or ts,
                                   extra={"native_id": native_id, "originator": p.get("originator"),
                                          "subagent": is_subagent(p.get("source"), p.get("thread_source"))})
            return
        if rtype == "response_item":
            turns.extend(_item_turns(rec.get("payload") or {}, ts))
            return
        if rtype == "compacted":
            text = _compacted_summary(rec.get("payload") or {})
            if text:
                turns.append(Turn("system", SUMMARY, cut(text), ts))
            return
        if rtype in ("event_msg", "turn_context", "token_usage_record",
                     "world_state", "inter_agent_communication_metadata"):
            return
        # legacy: bare meta on the first line, bare items afterwards
        if offset == 0 and i == 0 and "id" in rec and "type" not in rec:
            meta = SessionMeta(agent=AGENT, session_id=sid,
                               title=_lookup_title(titles, rec.get("id"), sid),
                               started_at=rec.get("timestamp"), extra={"legacy": True})
            return
        if rtype in ("message", "agent_message", "function_call", "function_call_output",
                     "custom_tool_call", "custom_tool_call_output", "local_shell_call"):
            turns.extend(_item_turns(rec, ts))

    skipped = each_record(enumerate(records), read)
    if meta is None and offset == 0:
        meta = SessionMeta(agent=AGENT, session_id=sid, title=_lookup_title(titles, sid))
    return ParseResult(meta=meta, turns=turns, new_offset=new_offset, skipped=skipped)
