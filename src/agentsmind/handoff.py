"""Task hand-off between agents through <project>/.agent-context/HANDOFF.md.

* draft(session)  - deterministic draft from a session's own history (no LLM):
                    goal, last request, files touched, failed commands, last answer.
* write(...)      - the agent fills in goal, done, open questions, failed attempts
                    and next steps; the file is written atomically, the previous
                    one is kept in .agent-context/history/.
* read(project)   - what the next agent reads first.

Nothing is ever written outside <project>/.agent-context/, and never inside an
agent's own history folder.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from .config import Config, normalize_project
from .model import truncate
from .redact import redact
from .store import Store, now_iso

CONTEXT_DIR = ".agent-context"
FILE_NAME = "HANDOFF.md"
_ERR_HINT = re.compile(r"(error|exception|traceback|failed|не удалось|ошибка|exit_code: [1-9])", re.I)


class HandoffError(ValueError):
    pass


def _bullets(items: list[str] | str | None) -> str:
    if not items:
        return "- —"
    if isinstance(items, str):
        items = [line for line in items.splitlines() if line.strip()]
    return "\n".join(f"- {redact(str(i).strip().lstrip('-* ').strip())}" for i in items if str(i).strip()) or "- —"


def _check_project(cfg: Config, project_path: str) -> Path:
    p = Path(project_path).expanduser()
    if not p.is_absolute():
        raise HandoffError("project_path must be an absolute path")
    if not p.is_dir():
        raise HandoffError(f"project folder does not exist: {p}")
    resolved = p.resolve()
    for root in cfg.source_roots():
        try:
            r = root.resolve()
        except OSError:
            continue
        if resolved == r or r in resolved.parents:
            raise HandoffError("refusing to write into an agent's history folder")
    return resolved


_IDE_REQUEST = re.compile(r"^.*?##\s*My request for Codex:\s*", re.S)
# Codex clients put pasted or mentioned files (and optional referenced conversations) above the request:
# a "# Files ... by the user:" header, "## <name>" headings, fenced blocks, and sometimes "## My request:".
_FILES_HEADER = re.compile(r"^\s*#\s*Files (?:pasted|mentioned|attached) by the user:\s*$", re.I | re.M)
_PREAMBLE_HEAD = re.compile(
    r"^\s*(?:#\s*(?:Files (?:pasted|mentioned|attached) by the user|Context from my IDE setup)|"
    r"##\s*Referenced ChatGPT conversation)\s*:",
    re.I,
)
_MY_REQUEST = re.compile(r"^.*?^\s*##\s*My request(?:\s+for\s+Codex)?:\s*\n?", re.S | re.I | re.M)
_FENCE = re.compile(r"^(`{3,}|~{3,})[^\n]*\n.*?^\1[ \t]*$\n?", re.S | re.M)
_SUBHEADING = re.compile(r"^\s*##\s+\S.*$\n?", re.M)
_WRAPPER_BLOCK = re.compile(
    r"<(environment_context|user_instructions|system-reminder|ide_context|attached_files?)>.*?</\1>\s*", re.S | re.I)
_ATTACH_LINE = re.compile(r"^\s*(\[(image|file|attachment)[^\]]*\]|<image[^>]*>)\s*$", re.I | re.M)
LONG_SESSION = 12  # user messages; beyond this the first request is rarely still the goal


def clean_request(text: str) -> str:
    """User text without IDE context headers, wrapper blocks and attachment markers."""
    t = text or ""
    if "My request for Codex:" in t:
        t = _IDE_REQUEST.sub("", t, count=1)
    t = _WRAPPER_BLOCK.sub("", t)
    if _PREAMBLE_HEAD.match(t) and _MY_REQUEST.search(t):
        t = _MY_REQUEST.sub("", t, count=1)
    elif _FILES_HEADER.match(t):
        t = _SUBHEADING.sub("", _FENCE.sub("", _FILES_HEADER.sub("", t, count=1)))
    t = _ATTACH_LINE.sub("", t)
    return t.strip()


def _flat(text: str, n: int) -> str:
    return truncate(" ".join((text or "").replace("\\n", " ").split()), n)


def _errors(turns) -> list[str]:
    """Failed attempts: turns the parsers marked as errors; text hints only when none are marked."""
    marked = [i for i, t in enumerate(turns) if t["is_error"]]
    if not marked:
        marked = [i for i, t in enumerate(turns)
                  if t["kind"] == "tool_result" and _ERR_HINT.search((t["text"] or "")[:400])]
    out, seen = [], set()
    for i in marked:
        t = turns[i]
        what = t["tool"] or t["role"]
        if t["kind"] == "tool_result":
            call = next((c for c in reversed(turns[max(0, i - 20):i]) if c["kind"] == "tool_call"), None)
            if call:
                what = _flat(call["text"], 160)
        err = _flat(t["text"], 200)
        key = (what[:60], err[:80])
        if key in seen:
            continue
        seen.add(key)
        out.append(f"{what} → {err}")
    return out


def draft(store: Store, session_ref: str) -> dict:
    row = store.resolve_session(session_ref)
    if row is None:
        return {"error": f"session not found: {session_ref}"}
    turns = store.turns(row["key"])
    requests = [r for r in (clean_request(t["text"]) for t in turns
                            if t["role"] == "user" and t["kind"] == "message") if r]
    substantive = [r for r in requests if len(r) >= 15] or requests
    answers = [t for t in turns if t["role"] == "assistant" and t["kind"] == "message"]
    artifacts = [t for t in turns if t["kind"] == "artifact"]
    summaries = [t for t in turns if t["kind"] == "summary"]
    files: list[str] = []
    for t in turns:
        if t["files"]:
            files.extend(f for f in t["files"].split("\n") if f)
    long_session = len(requests) > LONG_SESSION
    original = substantive[0] if substantive else None
    goal = (substantive[-1] if long_session else original) if substantive else None
    out = {
        "session": row["key"],
        "from_agent": row["agent"],
        "project": row["project"],
        "title": row["title"],
        "goal": truncate(goal, 600) if goal else None,
        "original_request": truncate(original, 600) if long_session and original else None,
        "last_request": truncate(requests[-1], 600) if len(requests) > 1 else None,
        "recent_requests": [truncate(r, 300) for r in substantive[-3:]] if long_session else [],
        "latest_summary": truncate(summaries[-1]["text"], 1500) if summaries else None,
        "last_answer": truncate(answers[-1]["text"], 1200) if answers else None,
        "recent_artifacts": [truncate(a["text"], 300) for a in artifacts[-3:]],
        "files_touched": list(dict.fromkeys(files))[-30:],
        "failed_attempts_seen": _errors(turns)[-10:],
        "note": "Draft from history. Check it, then call handoff_write with goal, done, "
                "open_questions, failed_attempts and next_steps in your own words.",
    }
    if long_session:
        out["note"] += (" Long session: goal is the latest substantial request; "
                        "original_request and latest_summary show how it started and where it stands.")
    optional = ("title", "original_request", "recent_requests", "latest_summary", "recent_artifacts")
    return {k: v for k, v in out.items() if k not in optional or v not in (None, [])}


def render(goal: str, done, open_questions, failed_attempts, next_steps, files, from_agent: str | None,
           to_agent: str | None, session: str | None, notes: str | None) -> str:
    header = [f"# Handoff", "", f"- Written: {now_iso()}"]
    if from_agent:
        header.append(f"- From: {from_agent}" + (f" (session {session})" if session else ""))
    if to_agent:
        header.append(f"- For: {to_agent}")
    parts = [
        "\n".join(header),
        "## Goal\n" + redact(goal.strip()),
        "## Done\n" + _bullets(done),
        "## Open questions\n" + _bullets(open_questions),
        "## Failed attempts (do not repeat without new evidence)\n" + _bullets(failed_attempts),
        "## Next steps\n" + _bullets(next_steps),
    ]
    if files:
        parts.append("## Files\n" + _bullets(files))
    if notes:
        parts.append("## Notes\n" + redact(notes.strip()))
    return "\n\n".join(parts) + "\n"


def write(cfg: Config, store: Store, project_path: str, goal: str, done=None, open_questions=None,
          failed_attempts=None, next_steps=None, files=None, from_agent: str | None = None,
          to_agent: str | None = None, session: str | None = None, notes: str | None = None) -> dict:
    if not goal or not goal.strip():
        raise HandoffError("goal is required")
    project = _check_project(cfg, project_path)
    ctx = project / CONTEXT_DIR
    ctx.mkdir(exist_ok=True)
    target = ctx / FILE_NAME
    archived = None
    if target.is_file():
        hist = ctx / "history"
        hist.mkdir(exist_ok=True)
        stamp = now_iso().replace(":", "").replace("-", "")
        archived = hist / f"HANDOFF-{stamp}.md"
        n = 1
        while archived.exists():
            archived = hist / f"HANDOFF-{stamp}-{n}.md"
            n += 1
        archived.write_bytes(target.read_bytes())
    body = render(goal, done, open_questions, failed_attempts, next_steps, files,
                  from_agent, to_agent, session, notes)
    fd, tmp = tempfile.mkstemp(dir=ctx, prefix=".handoff-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    os.replace(tmp, target)
    store.con.execute(
        "INSERT INTO handoffs(project, project_key, created_at, from_agent, to_agent, session_key, path, body) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (str(project), normalize_project(str(project)), now_iso(), from_agent, to_agent, session,
         str(target), body))
    store.commit()
    return {"path": str(target), "archived_previous": str(archived) if archived else None, "bytes": len(body)}


def read(cfg: Config, store: Store, project_path: str) -> dict:
    p = Path(project_path).expanduser()
    target = p / CONTEXT_DIR / FILE_NAME
    if target.is_file():
        return {"path": str(target), "content": target.read_text(encoding="utf-8", errors="replace")}
    row = store.con.execute("SELECT * FROM handoffs WHERE project_key=? ORDER BY id DESC LIMIT 1",
                            (normalize_project(str(p)),)).fetchone()
    if row:
        return {"path": row["path"], "content": row["body"], "note": "file missing, last copy from the index"}
    return {"path": str(target), "content": None, "note": "no handoff for this project yet"}
