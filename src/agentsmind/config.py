"""Where agent histories live and where AgentsMind keeps its own data.

Every path can be overridden by an environment variable, so tests and unusual
installs never need code changes:

  AGENTSMIND_HOME          index and error log (default ~/.agentsmind)
  AGENTSMIND_CLAUDE_DIR    Claude Code home        (default ~/.claude)
  AGENTSMIND_CODEX_DIR     Codex home              (default $CODEX_HOME or ~/.codex)
  AGENTSMIND_ANTIGRAVITY_DIRS  Antigravity bases, separated by os.pathsep
                           (default ~/.gemini/antigravity and ~/.gemini/antigravity-cli)
  AGENTSMIND_EMBED_URL     optional OpenAI-compatible /v1/embeddings endpoint
  AGENTSMIND_EMBED_MODEL   model name sent to that endpoint
  AGENTSMIND_ALLOW_REMOTE_EMBED=1  allow a non-loopback embeddings host
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


@dataclass
class Config:
    home: Path
    claude_dir: Path
    codex_dir: Path
    antigravity_dirs: list[Path] = field(default_factory=list)
    embed_url: str | None = None
    embed_model: str | None = None
    allow_remote_embed: bool = False

    @property
    def db_path(self) -> Path:
        return self.home / "index.db"

    @property
    def log_path(self) -> Path:
        return self.home / "errors.log"

    def source_roots(self) -> list[Path]:
        """Directories AgentsMind must never write into."""
        return [self.claude_dir, self.codex_dir, *self.antigravity_dirs]

    @classmethod
    def from_env(cls) -> "Config":
        user = Path.home()
        codex_default = Path(os.environ["CODEX_HOME"]).expanduser() if os.environ.get("CODEX_HOME") else user / ".codex"
        ag_env = os.environ.get("AGENTSMIND_ANTIGRAVITY_DIRS")
        if ag_env:
            ag_dirs = [Path(p).expanduser() for p in ag_env.split(os.pathsep) if p.strip()]
        else:
            ag_dirs = [user / ".gemini" / "antigravity", user / ".gemini" / "antigravity-cli"]
        return cls(
            home=_env_path("AGENTSMIND_HOME", user / ".agentsmind"),
            claude_dir=_env_path("AGENTSMIND_CLAUDE_DIR", user / ".claude"),
            codex_dir=_env_path("AGENTSMIND_CODEX_DIR", codex_default),
            antigravity_dirs=ag_dirs,
            embed_url=os.environ.get("AGENTSMIND_EMBED_URL") or None,
            embed_model=os.environ.get("AGENTSMIND_EMBED_MODEL") or None,
            allow_remote_embed=os.environ.get("AGENTSMIND_ALLOW_REMOTE_EMBED") == "1",
        )


def normalize_project(path: str | None) -> str | None:
    """Comparable project key: forward slashes, no trailing slash, casefolded.

    Casefolding matches Windows semantics, where most of these paths live.
    """
    if not path:
        return None
    p = str(path).strip().strip('"')
    if p.lower().startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(p)
        p = unquote(parsed.path)
        if len(p) >= 3 and p[0] == "/" and p[2] == ":":  # /C:/x -> C:/x
            p = p[1:]
    p = p.replace("\\", "/")
    if p.startswith("//?/"):  # Windows long-path prefix, which Codex writes
        p = "//" + p[8:] if p[4:8].lower() == "unc/" else p[4:]
    while len(p) > 1 and p.endswith("/") and not p.endswith(":/"):
        p = p[:-1]
    return p.casefold() or None
