"""Claude Code: ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl

One JSON object per line. Relevant shapes:
  {"type":"user"|"assistant", "sessionId", "cwd", "timestamp", "isSidechain",
   "isMeta", "message":{"role", "content": str | [blocks]}}
  blocks: {"type":"text"}, {"type":"tool_use","name","input"},
          {"type":"tool_result","content","is_error"}, {"type":"thinking"}
  {"type":"summary","summary": "..."}  (titles of compacted sessions)
  {"type":"custom-title","customTitle": "...","sessionId"}  (session name; written again
      as the session goes on, so the last one is current and wins over a summary)
"""

from __future__ import annotations

from pathlib import Path

from ..model import MESSAGE, SUMMARY, TOOL_CALL, TOOL_RESULT, ParseResult, SessionMeta, Turn
from .common import (compact_json, cut, each_record, files_from_args, iter_files, read_jsonl_tail, str_or_none,
                     text_of)

AGENT = "claude_code"

_NOISE_PREFIXES = ("<command-name>", "<local-command-stdout>", "<command-message>",
                   "Caveat: The messages below were generated")


def discover(claude_dir: Path) -> list[Path]:
    return list(iter_files(claude_dir / "projects", "*/*.jsonl"))


def parse(path: Path, offset: int = 0) -> ParseResult:
    records, new_offset = read_jsonl_tail(path, offset)
    meta: SessionMeta | None = None
    turns: list[Turn] = []
    custom_title: str | None = None

    def read(rec: dict) -> None:
        nonlocal meta, custom_title
        rtype = rec.get("type")
        if rec.get("sessionId") or rec.get("cwd"):
            if meta is None:
                meta = SessionMeta(agent=AGENT, session_id=path.stem)
            meta.project = meta.project or str_or_none(rec.get("cwd"))
            meta.started_at = meta.started_at or str_or_none(rec.get("timestamp"))
            meta.extra.setdefault("git_branch", rec.get("gitBranch"))
        if rtype == "custom-title":
            name = rec.get("customTitle")
            if isinstance(name, str) and name.strip():
                custom_title = name.strip()
            return
        if rtype == "summary" and rec.get("summary"):
            turns.append(Turn("system", SUMMARY, str(rec["summary"])))
            if meta is None:
                meta = SessionMeta(agent=AGENT, session_id=path.stem)
            meta.title = meta.title or str(rec["summary"])
            return
        if rtype not in ("user", "assistant") or rec.get("isMeta"):
            return
        ts = rec.get("timestamp")
        msg = rec.get("message") or {}
        content = msg.get("content")
        role = msg.get("role") or rtype
        if rec.get("isCompactSummary"):
            turns.append(Turn("system", SUMMARY, cut(text_of(content)), ts))
            return
        if isinstance(content, str):
            if content.strip() and not content.lstrip().startswith(_NOISE_PREFIXES):
                turns.append(Turn(role, MESSAGE, cut(content), ts))
            return
        if content is not None and not isinstance(content, list):
            raise ValueError("unknown message content")
        for block in content or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = block.get("text") or ""
                if text.strip() and not text.lstrip().startswith(_NOISE_PREFIXES):
                    turns.append(Turn("assistant" if role == "assistant" else role,
                                      MESSAGE, cut(text), ts))
            elif btype == "tool_use":
                args = block.get("input")
                name = block.get("name") or "tool"
                turns.append(Turn("assistant", TOOL_CALL, f"{name}: {compact_json(args)}", ts,
                                  tool=name, files=files_from_args(args)))
            elif btype == "tool_result":
                turns.append(Turn("tool", TOOL_RESULT, cut(text_of(block.get("content"))), ts,
                                  is_error=bool(block.get("is_error"))))

    skipped = each_record(records, read)
    if custom_title:
        if meta is None:
            meta = SessionMeta(agent=AGENT, session_id=path.stem)
        meta.title = custom_title
    if meta is not None and offset > 0:
        # tail read: the session row already exists; keep only what we learned
        meta.started_at = None
    return ParseResult(meta=meta, turns=turns, new_offset=new_offset, skipped=skipped)
