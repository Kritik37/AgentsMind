"""What happens to a session in the index after it is deleted in the agent."""

import shutil

from fixtures import AG_SESSION, CODEX_LEGACY

from agentsmind.indexer import Indexer
from agentsmind.search import Searcher


def _raw_bytes(cfg) -> bytes:
    data = b""
    for suffix in ("", "-wal"):
        p = cfg.db_path.with_name(cfg.db_path.name + suffix)
        if p.exists():
            data += p.read_bytes()
    return data


def _session_keys(store):
    return {r[0] for r in store.con.execute("SELECT key FROM sessions")}


def test_deleted_codex_session_leaves_nothing(cfg, store, homes, indexed):
    assert "restic".encode() in _raw_bytes(cfg)
    homes["cx_legacy"].unlink()
    rep = Indexer(cfg, store).run()
    assert rep.removed == 1 and not rep.errors
    assert f"codex:{CODEX_LEGACY}" not in _session_keys(store)
    assert Searcher(store).search("restic")["hits"] == []
    # not only invisible to search: the words are gone from the index file itself
    assert "restic".encode() not in _raw_bytes(cfg)
    assert "старый формат".encode() not in _raw_bytes(cfg)


def test_deleted_antigravity_conversation_drops_title_and_artifacts(cfg, store, homes, indexed):
    title = "Порог релевантности во Docfinder"
    assert store.con.execute("SELECT title FROM sessions WHERE key=?", (f"antigravity:{AG_SESSION}",)).fetchone()[0] == title
    shutil.rmtree(homes["antigravity"] / "brain" / AG_SESSION)
    rep = Indexer(cfg, store).run()
    assert rep.removed == 2  # transcript + implementation_plan.md
    assert f"antigravity:{AG_SESSION}" not in _session_keys(store)
    assert title.encode() not in _raw_bytes(cfg)
    assert "Порог косинуса".encode() not in _raw_bytes(cfg)


def test_session_stays_while_part_of_it_remains(cfg, store, homes, indexed):
    homes["ag_file"].unlink()  # transcript gone, implementation_plan.md still there
    Indexer(cfg, store).run()
    row = store.con.execute("SELECT turn_count FROM sessions WHERE key=?", (f"antigravity:{AG_SESSION}",)).fetchone()
    assert row is not None and row[0] >= 1
    assert Searcher(store).search("Порог косинуса")["hits"]


def test_missing_agent_folder_does_not_wipe_index(cfg, store, homes, indexed):
    before = store.con.execute("SELECT COUNT(*) FROM turns WHERE session_key LIKE 'codex:%'").fetchone()[0]
    moved = homes["codex"].with_name("codex-elsewhere")
    homes["codex"].rename(moved)  # e.g. wrong path or an unplugged drive
    rep = Indexer(cfg, store).run()
    assert rep.removed == 0
    assert any("codex" in e and "not available" in e for e in rep.errors)
    assert store.con.execute("SELECT COUNT(*) FROM turns WHERE session_key LIKE 'codex:%'").fetchone()[0] == before
    moved.rename(homes["codex"])
    homes["cx_legacy"].unlink()
    assert Indexer(cfg, store).run().removed == 1


def test_vacuum_keeps_live_data(cfg, store, indexed):
    store.vacuum()
    assert Searcher(store).search("restic")["hits"]


def test_session_titles_are_redacted(cfg, store, homes):
    from fixtures import CODEX_SESSION, FAKE_GH
    (homes["codex"] / "session_index.jsonl").write_text(
        '{"id": "%s", "thread_name": "Токен %s для деплоя"}\n' % (CODEX_SESSION, FAKE_GH), encoding="utf-8")
    Indexer(cfg, store).run()
    title = store.con.execute("SELECT title FROM sessions WHERE key=?", (f"codex:{CODEX_SESSION}",)).fetchone()[0]
    assert title and "деплоя" in title and FAKE_GH not in title
