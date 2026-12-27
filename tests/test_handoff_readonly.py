import hashlib
from pathlib import Path

import pytest
from fixtures import CC_SESSION, CODEX_SESSION, FAKE_GH

from agentsmind import handoff
from agentsmind.indexer import Indexer
from agentsmind.search import Searcher


def snapshot(*roots: Path) -> dict[str, tuple[str, int]]:
    out = {}
    for root in roots:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                out[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


def test_sources_are_never_modified(cfg, store, homes):
    roots = (homes["claude"], homes["codex"], homes["antigravity"])
    before = snapshot(*roots)
    Indexer(cfg, store).run()
    Searcher(store).search("vulkan")
    handoff.draft(store, CC_SESSION)
    Indexer(cfg, store).run()
    assert snapshot(*roots) == before, "no file in an agent folder was changed, created or deleted"


def test_draft_from_history(indexed, store):
    d = handoff.draft(store, CC_SESSION)
    assert "эмбеддер" in d["goal"]
    assert any(f.endswith("embedder.yaml") for f in d["files_touched"])
    assert any("ROCm" in f for f in d["failed_attempts_seen"])
    assert "Vulkan" in d["last_answer"]
    d = handoff.draft(store, CODEX_SESSION)
    assert any("invalid xhttp path" in f for f in d["failed_attempts_seen"])
    assert "server/config.json" in d["files_touched"]
    assert FAKE_GH not in str(d)


def test_write_read_and_archive(cfg, store, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    r1 = handoff.write(cfg, store, str(project), "Перевести эмбеддер на Vulkan",
                       done=["Конфиг исправлен"], open_questions=["Хватит ли 0.6B?"],
                       failed_attempts=["ROCm: устройство gfx1150 не найдено"], next_steps=["Замерить скорость"],
                       from_agent="claude_code", to_agent="codex", session=f"claude_code:{CC_SESSION}",
                       notes="токен " + FAKE_GH)
    path = Path(r1["path"])
    assert path == project.resolve() / ".agent-context" / "HANDOFF.md"
    body = path.read_text(encoding="utf-8")
    assert "## Failed attempts" in body and "ROCm" in body and FAKE_GH not in body
    r2 = handoff.write(cfg, store, str(project), "Вторая передача")
    assert r2["archived_previous"] and Path(r2["archived_previous"]).read_text(encoding="utf-8") == body
    assert "Вторая передача" in handoff.read(cfg, store, str(project))["content"]


def test_write_refuses_bad_targets(cfg, store, homes, tmp_path):
    with pytest.raises(handoff.HandoffError):
        handoff.write(cfg, store, str(homes["claude"] / "projects"), "x")
    with pytest.raises(handoff.HandoffError):
        handoff.write(cfg, store, "relative/path", "x")
    with pytest.raises(handoff.HandoffError):
        handoff.write(cfg, store, str(tmp_path / "missing"), "x")
    with pytest.raises(handoff.HandoffError):
        handoff.write(cfg, store, str(tmp_path), "   ")


def test_read_without_handoff(cfg, store, tmp_path):
    assert handoff.read(cfg, store, str(tmp_path))["content"] is None
