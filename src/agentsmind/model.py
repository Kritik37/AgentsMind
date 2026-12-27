"""Common data model shared by parsers, the index and the MCP server."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

AGENTS = ("claude_code", "codex", "antigravity")

# Turn kinds
MESSAGE = "message"      # visible user / assistant text
TOOL_CALL = "tool_call"  # agent invoked a tool (command, edit, read ...)
TOOL_RESULT = "tool_result"
ARTIFACT = "artifact"    # Antigravity plan / task / walkthrough documents
SUMMARY = "summary"      # compaction summaries


@dataclass
class Turn:
    role: str                      # user | assistant | tool | system
    kind: str                      # see constants above
    text: str
    ts: Optional[str] = None       # ISO-8601 if known
    tool: Optional[str] = None     # tool name for tool_call / tool_result
    is_error: bool = False
    files: list[str] = field(default_factory=list)  # paths touched by a tool call


@dataclass
class SessionMeta:
    agent: str
    session_id: str                # agent-native id
    project: Optional[str] = None  # working directory / workspace path
    title: Optional[str] = None
    started_at: Optional[str] = None
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.agent}:{self.session_id}"


@dataclass
class ParseResult:
    """What a parser returns for one source file (or the new tail of it)."""

    meta: Optional[SessionMeta]
    turns: list[Turn]
    new_offset: int                # byte offset of the first unread byte
    skipped: int = 0               # records of an unexpected shape, not read or read only partly


def truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
