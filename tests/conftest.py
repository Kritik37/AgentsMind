from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fixtures import build_homes  # noqa: E402

from agentsmind.config import Config  # noqa: E402
from agentsmind.indexer import Indexer  # noqa: E402
from agentsmind.store import Store  # noqa: E402


@pytest.fixture
def homes(tmp_path):
    return build_homes(tmp_path)


@pytest.fixture
def cfg(homes, monkeypatch):
    env = {
        "AGENTSMIND_HOME": str(homes["home"]),
        "AGENTSMIND_CLAUDE_DIR": str(homes["claude"]),
        "AGENTSMIND_CODEX_DIR": str(homes["codex"]),
        "AGENTSMIND_ANTIGRAVITY_DIRS": str(homes["antigravity"]),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in ("AGENTSMIND_EMBED_URL", "AGENTSMIND_EMBED_MODEL", "AGENTSMIND_ALLOW_REMOTE_EMBED"):
        monkeypatch.delenv(k, raising=False)
    return Config.from_env()


@pytest.fixture
def env_vars(cfg):
    return {k: v for k, v in os.environ.items()}


@pytest.fixture
def store(cfg):
    s = Store(cfg.db_path)
    yield s
    s.close()


@pytest.fixture
def indexed(cfg, store):
    rep = Indexer(cfg, store).run()
    return rep
