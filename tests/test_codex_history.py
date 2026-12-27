"""Compressed Codex sessions are read from Codex's SQLite history (synthetic databases)."""

import hashlib
import json
import sqlite3

import pytest
from fixtures import CODEX_SESSION, FAKE_GH, PROJECT_VPN

from agentsmind.indexer import Indexer
from agentsmind.mcp_server import Server
from agentsmind.parsers import codex
from agentsmind.parsers.codex_history import CodexHistory
from agentsmind.search import Filters, Searcher
from agentsmind.store import Store

CHAT = "77777777-aaaa-4bbb-8ccc-000000000071"
HELPER = "77777777-aaaa-4bbb-8ccc-000000000072"
T0 = 1_796_205_600_000

ITEMS = [
    ("userMessage", {"content": [{"type": "text", "text": "Настрой резервирование гидропоники " + FAKE_GH},
                                 {"type": "localImage", "path": "C:\\x.png"}]}),
    ("reasoning", {"content": ["private reasoning"]}),
    ("commandExecution", {"command": "hydro check", "status": "failed", "exitCode": 2,
                          "aggregatedOutput": "pump offline"}),
    ("commandExecution", {"command": "hydro status", "status": "completed", "exitCode": 0, "aggregatedOutput": "ok"}),
    ("fileChange", {"status": "completed", "changes": [{"path": "C:\\proj\\hydro.yaml", "kind": {}, "diff": "+pump: 2"}]}),
    ("mcpToolCall", {"server": "docs", "tool": "find", "status": "completed", "arguments": {"q": "pump"},
                     "result": {"content": [{"type": "text", "text": "pump manual"}]}, "error": None}),
    ("mcpToolCall", {"server": "docs", "tool": "find", "status": "failed", "arguments": {},
                     "result": None, "error": {"message": "docs timeout"}}),
    ("webSearch", {"query": "pump relay", "results": [{"title": "Relay guide", "url": "https://example.test/r"}]}),
    ("contextCompaction", {}),
    ("somethingNew", {"text": "unknown"}),
    ("agentMessage", {"text": "Гидропоника переведена на второй насос."}),
]


def add_zst(home, sid):
    p = home / "sessions" / "2026" / "12" / "02" / f"rollout-2026-12-02T10-00-00-{sid}.jsonl.zst"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"not really zstd")
    return p


def add_thread(home, sid, items, name=None, source="vscode", thread_source="user", nickname=None):
    con = sqlite3.connect(home / "thread_history_1.sqlite")
    con.execute("CREATE TABLE IF NOT EXISTS thread_items(thread_id TEXT, turn_id TEXT, item_id TEXT, "
                "rollout_ordinal INTEGER, created_at_ms INTEGER, item_json TEXT, item_type TEXT)")
    con.executemany("INSERT INTO thread_items VALUES(?,?,?,?,?,?,?)",
                    [(sid, "t", str(i), i, T0 + i * 1000, json.dumps({"type": t, **d}, ensure_ascii=False), t)
                     for i, (t, d) in enumerate(items)][::-1])
    con.commit()
    con.close()
    con = sqlite3.connect(home / "state_5.sqlite")
    con.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT, cwd TEXT, name TEXT, title TEXT, created_at INTEGER, "
                "source TEXT, thread_source TEXT, agent_nickname TEXT)")
    con.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?)",
                (sid, PROJECT_VPN, name, "raw first prompt", T0 // 1000, source, thread_source, nickname))
    con.commit()
    con.close()


@pytest.fixture
def home(homes):
    add_zst(homes["codex"], CHAT)
    add_thread(homes["codex"], CHAT, ITEMS, name="Гидропоника")
    return homes["codex"]


def test_items_become_turns(home):
    h = CodexHistory(home)
    res = codex.parse(add_zst(home, CHAT), history=h)
    h.close()
    assert res.meta.project == PROJECT_VPN and res.meta.title == "Гидропоника"
    assert not res.meta.extra["subagent"]
    assert [(t.role, t.kind) for t in res.turns[:3]] == [
        ("user", "message"), ("assistant", "tool_call"), ("tool", "tool_result")]
    assert res.turns[0].ts.endswith("Z") and res.meta.started_at == res.turns[0].ts
    assert [t.text for t in res.turns if t.is_error] == ["pump offline\nexit_code: 2", "docs timeout"]
    assert next(t for t in res.turns if t.tool == "apply_patch").files == ["C:\\proj\\hydro.yaml"]
    text = "\n".join(t.text for t in res.turns)
    assert "pump manual" in text and "Relay guide" in text
    assert "private reasoning" not in text and "unknown" not in text


def test_compressed_session_is_indexed_masked_and_searchable(cfg, store, home):
    rep = Indexer(cfg, store).run()
    assert rep.errors == []
    hits = Searcher(store).search("гидропоника насос", Filters(project=PROJECT_VPN))["hits"]
    assert hits and hits[0]["session"] == f"codex:{CHAT}" and "subagent" not in hits[0]
    assert not store.con.execute("SELECT 1 FROM turns WHERE instr(text, ?)", (FAKE_GH,)).fetchone()
    assert Indexer(cfg, store).run().new_turns == 0
    srv = Server(cfg)
    try:
        assert "skipped_zst_files" not in srv.t_status({})
    finally:
        srv.store.close()


def test_codex_folder_is_not_changed(cfg, store, home):
    def snapshot():
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in home.rglob("*") if p.is_file()}

    con = sqlite3.connect(home / "thread_history_1.sqlite")
    con.execute("PRAGMA journal_mode=WAL")  # as Codex keeps it; closing removes the -wal file
    con.close()
    before = snapshot()
    assert Indexer(cfg, store).run().per_agent["codex"] > 0
    assert store.get_session(f"codex:{CHAT}")
    assert snapshot() == before


@pytest.mark.skipif(codex.has_zstd(), reason="the fake .zst is only skipped where zstd is missing")
def test_database_in_use_is_left_alone_and_read_later(cfg, store, home):
    wal = home / "thread_history_1.sqlite-wal"
    wal.write_bytes(b"codex is writing")
    Indexer(cfg, store).run()
    assert store.get_session(f"codex:{CHAT}") is None
    assert codex.skipped_zst_count(home, store.known_files("codex")) == 1
    wal.unlink()
    Indexer(cfg, store).run()
    assert store.get_session(f"codex:{CHAT}")
    assert codex.skipped_zst_count(home, store.known_files("codex")) == 0


def test_read_is_discarded_if_the_database_changes_meanwhile(home):
    h = CodexHistory(home)
    assert h._open() is not None
    with open(home / "thread_history_1.sqlite", "ab") as fh:
        fh.write(b"\0" * 4096)
    assert h.turns(CHAT) is None
    h.close()


@pytest.mark.parametrize("content", [b"garbage" * 1000, b""])
def test_unknown_database_is_ignored(homes, content):
    (homes["codex"] / "thread_history_1.sqlite").write_bytes(content)
    h = CodexHistory(homes["codex"])
    assert h.turns(CHAT) is None
    h.close()


def test_rollout_compressed_after_indexing(cfg, store, homes, indexed):
    """The indexed turns stay until the SQLite copy can be read, then replace them without gaps."""
    key = f"codex:{CODEX_SESSION}"
    turns = store.get_session(key)["turn_count"]
    homes["cx_file"].unlink()
    z = add_zst(homes["codex"], CODEX_SESSION)
    Indexer(cfg, store).run()
    assert store.get_session(key)["turn_count"] == turns
    add_thread(homes["codex"], CODEX_SESSION, ITEMS)
    Indexer(cfg, store).run()
    assert store.session_files(key) == [str(z)]
    rows = store.turns(key)
    assert rows[0]["seq"] == 0 and "гидропоники" in rows[0]["text"]
    assert len(rows) == store.get_session(key)["turn_count"]
    # deleting the compressed file deletes the session, although SQLite still has it
    z.unlink()
    Indexer(cfg, store).run()
    assert store.get_session(key) is None


def test_subagents_are_marked_and_rank_lower(cfg, store, home):
    add_zst(home, HELPER)
    add_thread(home, HELPER, [ITEMS[-1]], source='{"subagent": {"other": "x"}}', thread_source="subagent",
               nickname="Ada")
    Indexer(cfg, store).run()
    assert store.get_session(f"codex:{HELPER}")["title"] == "subagent Ada"
    listed = {s["session"]: s.get("subagent") for s in Searcher(store).list_sessions()["sessions"]}
    assert listed[f"codex:{HELPER}"] is True and listed[f"codex:{CHAT}"] is None
    hits = Searcher(store).search("переведена второй насос")["hits"]
    assert [h["session"] for h in hits[:2]] == [f"codex:{CHAT}", f"codex:{HELPER}"]
    assert hits[1]["subagent"] is True


def test_old_index_gets_the_new_column(cfg):
    s = Store(cfg.db_path)
    s.con.execute("ALTER TABLE sessions DROP COLUMN subagent")
    s.con.execute("PRAGMA user_version=0")
    s.con.commit()
    s.close()
    s = Store(cfg.db_path)
    Indexer(cfg, s).run()
    assert Searcher(s).list_sessions()["sessions"]
    s.close()
