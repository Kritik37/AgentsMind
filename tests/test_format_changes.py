"""An agent may change its history format at any time: that must never break the shared search."""

import copy
import json
import sqlite3

import pytest
from fixtures import (CC_SESSION, antigravity_records, append_jsonl, claude_records, codex_legacy_records,
                      codex_records)

from agentsmind.cli import main
from agentsmind.embed import Embedder
from agentsmind.indexer import Indexer
from agentsmind.mcp_server import Server
from agentsmind.parsers import antigravity
from agentsmind.parsers.codex_history import CodexHistory

BAD_VALUES = (None, 5, "str", [1], {"k": 1}, "\ud800")
SOURCES = {"claude_code": ("cc_file", claude_records), "codex": ("cx_file", codex_records),
           "codex_legacy": ("cx_legacy", codex_legacy_records), "antigravity": ("ag_file", antigravity_records)}


def _paths(node, prefix=()):
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, value in items:
        yield (*prefix, key)
        yield from _paths(value, (*prefix, key))


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _tool(server, name, **args):
    resp = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}})
    assert "error" not in resp, resp
    assert not resp["result"]["isError"], resp
    json.dumps(resp, ensure_ascii=False).encode("utf-8")  # the server must be able to send it
    return resp["result"]["structuredContent"]


@pytest.fixture
def server(cfg):
    s = Server(cfg)
    yield s
    s.store.close()


@pytest.mark.parametrize("source", SOURCES)
def test_any_field_may_change_its_type(homes, cfg, store, source):
    """Every field of every record gets every wrong type; each file must still be indexed."""
    file_key, build = SOURCES[source]
    original, records = homes[file_key], build()
    marker = {"claude_code": {"type": "user", "cwd": "C:\\demo", "message": {"role": "user", "content": "zebra"}},
              "codex": {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "zebra"}},
              "codex_legacy": {"type": "message", "role": "user", "content": "zebra"},
              "antigravity": {"type": "USER_INPUT", "content": "zebra"}}[source]
    cases = {}
    for where in _paths(records):
        for bad in BAD_VALUES:
            broken = copy.deepcopy(records)
            node = broken
            for key in where[:-1]:
                node = node[key]
            node[where[-1]] = bad
            sid = f"44444444-aaaa-4bbb-8ccc-{len(cases):012d}"  # one session file per case, all read in one run
            path = {"claude_code": original.with_name(f"{sid}.jsonl"),
                    "antigravity": homes["antigravity"] / "brain" / sid / ".system_generated" / "logs" / original.name,
                    }.get(source, original.with_name(f"rollout-2026-01-01T00-00-00-{sid}.jsonl"))
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, [*broken, marker])
            cases[str(path)] = (where, bad)
    assert len(cases) > 50
    rep = Indexer(cfg, store).run()
    assert rep.errors == []
    found = {r[0] for r in store.con.execute("SELECT source_path FROM turns WHERE text='zebra'")}
    assert [case for path, case in cases.items() if path not in found] == []


def test_skipped_records_are_counted_and_shown(homes, cfg, server, capsys):
    append_jsonl(homes["cc_file"], [{"type": "user", "cwd": "C:\\demo", "message": ["new shape"]},
                                    {"type": "user", "cwd": "C:\\demo",
                                     "message": {"role": "user", "content": "zebra after the change"}}])
    assert _tool(server, "search_history", query="zebra")["hits"]
    status = _tool(server, "index_status")
    assert status["skipped_records"] == {"claude_code": 1}
    assert "rebuild" in status["warnings"][-1]
    # The count belongs to the file: a later tail adds to it, a full re-read starts over.
    append_jsonl(homes["cc_file"], [{"type": "assistant", "message": 7}])
    assert _tool(server, "refresh_index")["skipped_records"] == {"claude_code": 1}
    assert _tool(server, "index_status")["skipped_records"] == {"claude_code": 2}
    assert main(["doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_records"] == {"claude_code": 2}
    _write(homes["cc_file"], claude_records()[1:])
    _tool(server, "refresh_index")
    assert "skipped_records" not in _tool(server, "index_status")


def test_healthy_history_has_no_warnings(indexed, store):
    assert "skipped_records" not in indexed.as_dict()
    assert store.problems() == {}


def test_failing_file_keeps_its_old_turns(homes, cfg, store, indexed, monkeypatch):
    """A crash in the middle of one file leaves that file as it was and the others are read."""
    before = store.con.execute("SELECT COUNT(*) FROM turns WHERE source_path=?", (str(homes["cc_file"]),)).fetchone()[0]
    _write(homes["cc_file"], claude_records()[2:])  # new head: the file is dropped and read again
    append_jsonl(homes["cx_file"], [{"type": "response_item",
                                     "payload": {"type": "message", "role": "user", "content": "zebra"}}])
    real = store.add_turns

    def add_turns(session_key, *a):
        if session_key.startswith("claude_code"):
            raise TypeError("boom")
        return real(session_key, *a)

    monkeypatch.setattr(store, "add_turns", add_turns)
    rep = Indexer(cfg, store).run()
    assert len(rep.errors) == 1 and "boom" in rep.errors[0] and rep.new_turns == 1
    assert store.problems()["last_errors"] == rep.errors
    assert store.con.execute("SELECT COUNT(*) FROM turns WHERE source_path=?",
                             (str(homes["cc_file"]),)).fetchone()[0] == before
    monkeypatch.undo()
    assert Indexer(cfg, store).run().errors == []
    assert store.problems() == {}


def test_one_agent_failing_does_not_stop_the_others(cfg, store, monkeypatch):
    monkeypatch.setattr("agentsmind.indexer.claude_code.discover", lambda _: 1 / 0)
    rep = Indexer(cfg, store).run()
    assert rep.errors == ["claude_code: ZeroDivisionError: division by zero"]
    assert rep.per_agent.get("codex") and rep.per_agent.get("antigravity")


def test_search_answers_from_old_index_when_refresh_fails(server, monkeypatch):
    assert "warning" not in _tool(server, "search_history", query="Vulkan")
    server._last_refresh = None

    def fail(wait=0):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(server.indexer, "run", fail)
    res = _tool(server, "search_history", query="Vulkan")
    assert res["hits"] and "disk is full" in res["warning"]
    assert "disk is full" in _tool(server, "index_status")["warnings"][-1]
    monkeypatch.undo()
    assert "warning" not in _tool(server, "search_history", query="Vulkan")


def test_failed_run_does_not_keep_the_index_locked(cfg, store, monkeypatch):
    def fail(rep):
        store.con.execute("INSERT INTO state(k, v) VALUES('x', 'y')")
        raise sqlite3.OperationalError("database or disk is full")

    ix = Indexer(cfg, store)
    monkeypatch.setattr(ix, "_run_codex", fail)
    with pytest.raises(sqlite3.OperationalError):
        ix.run()
    assert not store.con.in_transaction


def test_index_of_an_older_version_gets_the_new_column(cfg, store, indexed):
    from agentsmind.store import Store

    store.con.execute("ALTER TABLE files DROP COLUMN skipped")
    store.con.execute("PRAGMA user_version=0")
    store.commit()
    again = Store(cfg.db_path)
    try:
        assert again.problems() == {}
        assert Indexer(cfg, again).run().updated == 0  # nothing has to be read again
    finally:
        again.close()


def test_unknown_items_in_codex_sqlite_history(tmp_path):
    con = sqlite3.connect(tmp_path / "thread_history_1.sqlite")
    con.execute("CREATE TABLE thread_items (thread_id, rollout_ordinal, created_at_ms, item_type, item_json)")
    con.executemany("INSERT INTO thread_items VALUES ('t', ?, 1, ?, ?)", [
        (1, "fileChange", json.dumps({"changes": 5})),
        (2, "agentMessage", json.dumps({"text": "zebra"}))])
    con.commit()
    con.close()
    history = CodexHistory(tmp_path)
    assert [t.text for t in history.turns("t")] == ["zebra"]
    assert history.skipped == 1
    history.close()


def test_bad_title_escape_costs_only_the_title(tmp_path):
    (tmp_path / "annotations").mkdir()
    (tmp_path / "annotations" / "c.pbtxt").write_text('title: "\\xZZ"\n', encoding="utf-8")
    assert antigravity.annotation_title(tmp_path, "c") is None


def test_nonsense_from_the_embedding_server(cfg, store, monkeypatch):
    emb = Embedder("http://127.0.0.1:1/v1/embeddings")
    monkeypatch.setattr(emb, "_request", lambda texts: {}["data"])
    rep = Indexer(cfg, store, emb).run()
    assert rep.errors == [] and rep.new_turns
    assert emb.search(store, "zebra", 5) == []
    assert store.get_session(f"claude_code:{CC_SESSION}")
