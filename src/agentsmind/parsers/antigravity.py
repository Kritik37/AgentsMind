"""Antigravity (IDE and the agy CLI).

Bases: ~/.gemini/antigravity (IDE) and ~/.gemini/antigravity-cli (CLI).
Inside a base:
  brain/<uuid>/.system_generated/logs/transcript.jsonl   clean transcript, read here
  brain/<uuid>/.system_generated/logs/transcript_full.jsonl  read only if the first is missing
  brain/<uuid>/*.md        task.md, implementation_plan.md, walkthrough.md (artifacts)
  conversation_summaries.db  SQLite: conversation_id, title, workspace_uris (JSON list of file:// URIs)
  annotations/<uuid>.pbtxt  may hold  title: "..."
  conversations/<uuid>.db|.pb  protobuf; NOT read

transcript.jsonl lines:
  {"step_index", "source": USER_EXPLICIT|MODEL|SYSTEM, "type": USER_INPUT|PLANNER_RESPONSE|
   VIEW_FILE|EDIT_FILE|RUN_COMMAND|...|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE|CHECKPOINT,
   "status", "created_at", "content", "thinking", "tool_calls":[{"name","args"}]}
A user prompt is wrapped in <USER_REQUEST>...</USER_REQUEST>.

The summaries database is never opened in place: it is copied with its WAL to
a temporary folder and read there, so nothing in the Antigravity folder can be
locked or changed.
"""

from __future__ import annotations

import codecs
import json
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from ..model import ARTIFACT, MESSAGE, SUMMARY, TOOL_CALL, TOOL_RESULT, ParseResult, SessionMeta, Turn
from .common import compact_json, cut, each_record, files_from_args, read_jsonl_tail, str_or_none, text_of

AGENT = "antigravity"
ARTIFACT_NAMES = ("task.md", "implementation_plan.md", "walkthrough.md")
MAX_ARTIFACT_BYTES = 256 * 1024  # skip unexpectedly huge root .md dumps
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_REQ_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.S)
_TITLE_RE = re.compile(r'^\s*title\s*:\s*"((?:[^"\\]|\\.)*)"', re.M)


def conversation_dirs(base: Path) -> list[Path]:
    brain = base / "brain"
    if not brain.is_dir():
        return []
    return sorted(d for d in brain.iterdir() if d.is_dir() and _UUID_RE.match(d.name))


def transcript_path(conv_dir: Path) -> Path | None:
    logs = conv_dir / ".system_generated" / "logs"
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        if (logs / name).is_file():
            return logs / name
    return None


def discover(bases: list[Path]) -> list[tuple[Path, Path, str]]:
    """Return (file, base, kind) where kind is 'transcript' or 'artifact'."""
    out: list[tuple[Path, Path, str]] = []
    for base in bases:
        for conv in conversation_dirs(base):
            t = transcript_path(conv)
            if t:
                out.append((t, base, "transcript"))
            for md in sorted(conv.glob("*.md")):
                if md.is_file():
                    try:
                        if md.stat().st_size <= MAX_ARTIFACT_BYTES:
                            out.append((md, base, "artifact"))
                    except OSError:
                        pass
    return out


def conversation_id(path: Path) -> str:
    for parent in path.parents:
        if _UUID_RE.match(parent.name) and parent.parent.name == "brain":
            return parent.name
    return path.parent.name


def read_summaries(base: Path) -> dict[str, dict]:
    """conversation_id -> {title, workspace}. Reads a private copy of the DB."""
    db = base / "conversation_summaries.db"
    if not db.is_file():
        return {}
    result: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="agentsmind-") as tmp:
        copy = Path(tmp) / "summaries.db"
        shutil.copy2(db, copy)
        wal = db.with_name(db.name + "-wal")
        if wal.is_file():
            shutil.copy2(wal, Path(tmp) / "summaries.db-wal")
        con = sqlite3.connect(copy)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)")}
            if "conversation_id" not in cols:
                return {}
            pick = [c if c in cols else "NULL" for c in ("title", "workspace_uris")]
            for cid, title, uris in con.execute(
                    f"SELECT conversation_id, {pick[0]}, {pick[1]} FROM conversation_summaries"):
                workspace = None
                if uris:
                    try:
                        lst = json.loads(uris)
                        workspace = lst[0] if isinstance(lst, list) and lst else None
                    except (TypeError, ValueError, RecursionError):
                        workspace = str(uris)
                result[str(cid)] = {"title": title, "workspace": workspace}
        except sqlite3.Error:
            return result
        finally:
            con.close()
    return result


def annotation_title(base: Path, cid: str) -> str | None:
    p = base / "annotations" / f"{cid}.pbtxt"
    if not p.is_file():
        return None
    m = _TITLE_RE.search(p.read_text(encoding="utf-8", errors="replace"))
    if not m:
        return None
    # protobuf text format may escape bytes as octal (\320\237); decode them as UTF-8
    try:
        return codecs.escape_decode(m.group(1).encode("utf-8"))[0].decode("utf-8", errors="replace")
    except ValueError:  # an escape Python does not know: the session just has no title
        return None


def _user_text(content: str) -> str:
    blocks = _REQ_RE.findall(content or "")
    return "\n".join(b.strip() for b in blocks) if blocks else (content or "").strip()


def parse_transcript(path: Path, offset: int = 0, base: Path | None = None,
                     summaries: dict[str, dict] | None = None) -> ParseResult:
    records, new_offset = read_jsonl_tail(path, offset)
    records.sort(key=lambda r: r.get("step_index") if isinstance(r.get("step_index"), int) else 0)
    cid = conversation_id(path)
    turns: list[Turn] = []
    started = None
    pending_tools: list[str] = []

    def read(rec: dict) -> None:
        nonlocal started
        ts = rec.get("created_at")
        started = started or str_or_none(ts)
        stype = rec.get("type") or ""
        source = rec.get("source") or ""
        content = text_of(rec.get("content"))
        if stype == "USER_INPUT":
            pending_tools.clear()
            text = _user_text(content)
            if text:
                turns.append(Turn("user", MESSAGE, cut(text), ts))
        elif stype == "PLANNER_RESPONSE":
            pending_tools.clear()
            if content.strip():
                turns.append(Turn("assistant", MESSAGE, cut(content), ts))
            for call in rec.get("tool_calls") or []:
                if isinstance(call, dict):
                    name = str(call.get("name") or call.get("tool_name") or "tool")
                    pending_tools.append(name)
                    args = call.get("args", call.get("arguments"))
                    turns.append(Turn("assistant", TOOL_CALL, f"{name}: {compact_json(args)}", ts,
                                      tool=name, files=files_from_args(args)))
        elif stype == "CHECKPOINT":
            if content.strip():
                turns.append(Turn("system", SUMMARY, cut(content), ts))
        elif stype == "ERROR_MESSAGE":
            err_raw = rec.get("error")
            err_text = err_raw if isinstance(err_raw, str) else (compact_json(err_raw) if err_raw else "")
            text = err_text.strip() or content.strip()
            if text:
                turns.append(Turn("system", MESSAGE, cut(text), ts, is_error=True))
        elif stype in ("CONVERSATION_HISTORY", "EPHEMERAL_MESSAGE", "SYSTEM_MESSAGE"):
            return
        elif source == "MODEL":
            if stype == "GENERIC" and pending_tools:
                name = pending_tools.pop(0)
            else:
                name = stype.lower() or "tool"
                if pending_tools and pending_tools[0].lower() == name:
                    pending_tools.pop(0)
            files: list[str] = []
            for call in rec.get("tool_calls") or []:
                if isinstance(call, dict):
                    files += files_from_args(call.get("args", call.get("arguments")))
            status = str(rec.get("status") or "")
            err_raw = rec.get("error")
            err_text = err_raw if isinstance(err_raw, str) else (compact_json(err_raw) if err_raw else "")
            has_err = bool(err_text.strip())
            body = content
            if has_err and err_text.strip() not in body:
                body = f"{body}\nerror: {err_text.strip()}" if body.strip() else err_text.strip()
            turns.append(Turn("tool", TOOL_RESULT, cut(f"{name}: {body}" if body else name), ts,
                              tool=name, is_error=status.upper() in ("ERROR", "FAILED", "CANCELED") or has_err,
                              files=files))
        elif content.strip():
            turns.append(Turn("user" if source == "USER_EXPLICIT" else "system", MESSAGE, cut(content), ts))

    skipped = each_record(records, read)
    meta = None
    if offset == 0:
        info = (summaries or {}).get(cid, {})
        title = info.get("title") or (annotation_title(base, cid) if base else None)
        meta = SessionMeta(agent=AGENT, session_id=cid, project=info.get("workspace"), title=title,
                           started_at=started,
                           extra={"layout": base.name if base else None})
    return ParseResult(meta=meta, turns=turns, new_offset=new_offset, skipped=skipped)


def parse_artifact(path: Path) -> ParseResult:
    """Artifacts are rewritten in place, so they are always read whole."""
    text = path.read_text(encoding="utf-8", errors="replace")
    turn = Turn("assistant", ARTIFACT, cut(f"[{path.name}]\n{text}"), tool=path.stem)
    meta = SessionMeta(agent=AGENT, session_id=conversation_id(path))
    return ParseResult(meta=meta, turns=[turn] if text.strip() else [], new_offset=len(text.encode()))
