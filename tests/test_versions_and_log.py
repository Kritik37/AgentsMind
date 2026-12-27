"""The index knows its layout version, and errors are kept in a file the user can read later."""

import json
import sqlite3
import threading

import pytest

from agentsmind import cli, errorlog
from agentsmind.errorlog import log_error, recent_errors
from agentsmind.indexer import Indexer
from agentsmind.mcp_server import Server
from agentsmind.store import INDEX_VERSION, IndexTooNew, Store


def _call(server, name, **args):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}})["result"]


def _set_version(cfg, version):
    con = sqlite3.connect(cfg.db_path)
    con.execute(f"PRAGMA user_version={version}")
    con.commit()
    con.close()


@pytest.fixture
def server(cfg):
    s = Server(cfg)
    yield s
    if s.store is not None:
        s.store.close()


# ---- index version ---------------------------------------------------------

def test_new_index_has_the_current_version(store):
    assert store.version() == INDEX_VERSION


def _make_old(store):
    """An index from before numbering: no new columns, a long-path project key."""
    store.con.execute("ALTER TABLE files DROP COLUMN skipped")
    store.con.execute("ALTER TABLE sessions DROP COLUMN subagent")
    store.con.execute("UPDATE sessions SET project_key='//?/c:/demo' WHERE agent='codex'")
    store.con.execute("PRAGMA user_version=0")
    store.commit()


def test_old_index_is_upgraded_and_keeps_its_data(cfg, store, indexed):
    turns = store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    _make_old(store)
    again = Store(cfg.db_path)
    try:
        assert again.version() == INDEX_VERSION and again._missing_columns() == []
        assert {r[0] for r in again.con.execute("SELECT project_key FROM sessions WHERE agent='codex'")} == {"c:/demo"}
        assert again.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == turns
        assert Indexer(cfg, again).run().updated == 0
    finally:
        again.close()


def test_failed_upgrade_changes_nothing(cfg, store, indexed, monkeypatch):
    _make_old(store)
    monkeypatch.setattr(Store, "_fix_project_keys", lambda self: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        Store(cfg.db_path)
    assert store.version() == 0 and len(store._missing_columns()) == 2
    monkeypatch.undo()
    again = Store(cfg.db_path)
    assert again.version() == INDEX_VERSION
    again.close()


def test_newer_index_is_refused_and_left_alone(cfg, store, indexed, capsys):
    store.close()
    _set_version(cfg, INDEX_VERSION + 1)
    before = cfg.db_path.read_bytes()
    with pytest.raises(IndexTooNew):
        Store(cfg.db_path)
    assert cli.main(["search", "xhttp"]) == 2
    assert "newer AgentsMind" in capsys.readouterr().err
    assert cli.main(["doctor"]) == 0
    assert "newer AgentsMind" in json.loads(capsys.readouterr().out)["index_check"]
    assert cfg.db_path.read_bytes() == before


def test_running_server_notices_an_upgraded_index(cfg, server):
    """An agent left open during an update must stop writing in the old layout."""
    assert not _call(server, "search_history", query="xhttp")["isError"]
    _set_version(cfg, INDEX_VERSION + 1)
    for _ in range(3):
        res = _call(server, "search_history", query="xhttp")
        assert res["isError"] and "Restart this agent" in res["content"][0]["text"]
    assert len(recent_errors(cfg)) == 1, "logged once, not on every call"
    _set_version(cfg, INDEX_VERSION)
    assert not _call(server, "search_history", query="xhttp")["isError"]


def test_indexer_does_not_write_to_an_upgraded_index(cfg, store):
    _set_version(cfg, INDEX_VERSION + 1)
    with pytest.raises(IndexTooNew):
        Indexer(cfg, store).run()
    assert store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0


def test_rebuild_goes_back_to_this_version(cfg, store, indexed, capsys):
    store.close()
    _set_version(cfg, INDEX_VERSION + 1)
    assert cli.main(["index", "--rebuild"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rebuild"] == "file of a newer version replaced" and out["new_turns"] == indexed.new_turns
    again = Store(cfg.db_path)
    assert again.version() == INDEX_VERSION
    again.close()


# ---- error log -------------------------------------------------------------

def test_healthy_work_leaves_no_log(cfg, server):
    assert not _call(server, "search_history", query="xhttp")["isError"]
    status = _call(server, "index_status")["structuredContent"]
    assert "error_log" not in status and status["index_version"] == INDEX_VERSION
    assert _call(server, "handoff_write", project_path="relative", goal="x")["isError"]
    assert not cfg.log_path.exists(), "a wrong argument is explained to the agent, not logged"


def test_crash_in_a_tool_is_logged_with_its_place(cfg, server, monkeypatch):
    def boom(args):
        raise RuntimeError("boom")

    monkeypatch.setitem(server.handlers, "list_sessions", boom)
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_sessions"}})
    text = cfg.log_path.read_text(encoding="utf-8")
    assert "tools/call list_sessions: RuntimeError: boom" in text and "in boom" in text
    assert _call(server, "index_status")["structuredContent"]["error_log"] == str(cfg.log_path)


def test_lasting_problem_is_logged_once(cfg, store, server, monkeypatch):
    monkeypatch.setattr("agentsmind.indexer.claude_code.discover", lambda _: 1 / 0)
    for _ in range(3):
        Indexer(cfg, store).run()
    assert len(recent_errors(cfg)) == 1
    monkeypatch.undo()
    Indexer(cfg, store).run()
    monkeypatch.setattr("agentsmind.indexer.claude_code.discover", lambda _: 1 / 0)
    Indexer(cfg, store).run()
    assert len(recent_errors(cfg)) == 2, "it went away and came back"

    def busy(wait=0):
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(server.indexer, "run", busy)
    for _ in range(3):
        _call(server, "search_history", query="xhttp")
    assert [e for e in recent_errors(cfg) if "disk is full" in e] == recent_errors(cfg)[2:]
    assert len(recent_errors(cfg)) == 3


def test_command_line_crash_is_logged_and_shown_by_doctor(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Searcher", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        cli.main(["show", "x"])
    assert cli.main(["doctor"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["error_log"] == str(cfg.log_path)
    assert len(out["recent_errors"]) == 1 and "show: ZeroDivisionError" in out["recent_errors"][0]


def test_log_masks_secrets_and_keeps_one_line_per_error(cfg):
    key = "sk-ant-" + "a1B2" * 10
    log_error(cfg, "test", exc=ValueError("x" * 480 + f"\n{key}\n2026-01-01T00:00:00Z fake \ud800"))
    text = cfg.log_path.read_text(encoding="utf-8")
    assert "a1B2" not in text and text.count("\n") == 1


def test_log_is_rotated(cfg, monkeypatch):
    monkeypatch.setattr(errorlog, "MAX_BYTES", 300)
    for i in range(20):
        log_error(cfg, "test", f"error {i}")
    old = cfg.log_path.with_name("errors.log.1")
    assert cfg.log_path.stat().st_size < 400 and old.stat().st_size < 400
    assert recent_errors(cfg)[-1].endswith("error 19")


def test_parallel_writers_lose_nothing(cfg):
    threads = [threading.Thread(target=lambda n=n: [log_error(cfg, f"t{n}", f"e{i}") for i in range(10)])
               for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(recent_errors(cfg, 100)) == 40


def test_unwritable_log_does_not_break_anything(cfg):
    cfg.log_path.mkdir(parents=True)
    log_error(cfg, "test", "x")
    assert recent_errors(cfg) == []
