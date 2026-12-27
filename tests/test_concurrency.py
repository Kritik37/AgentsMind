"""Several agents share one index: concurrent indexing, a busy index, a damaged index file."""

import json
import os
import subprocess
import sys
import time

from fixtures import append_jsonl

from agentsmind.indexer import Indexer
from agentsmind.lock import IndexLock, index_lock
from agentsmind.mcp_server import Server
from agentsmind.store import Store


def run(*args):
    out = subprocess.run([sys.executable, "-m", "agentsmind", *args], capture_output=True, env=dict(os.environ),
                         timeout=120)
    return out.returncode, out.stdout.decode("utf-8"), out.stderr.decode("utf-8")


def _big_codex_history(homes, n=4000):
    recs = [{"timestamp": "2026-12-01T11:00:00Z", "type": "response_item",
             "payload": {"type": "message", "role": "user" if i % 2 == 0 else "assistant",
                         "content": [{"type": "input_text" if i % 2 == 0 else "output_text",
                                      "text": f"шаг {i}: проверка конфигурации сервера номер {i}"}]}}
            for i in range(n)]
    append_jsonl(homes["cx_file"], recs)


def test_lock_is_exclusive(tmp_path):
    a, b = IndexLock(tmp_path / "x.lock"), IndexLock(tmp_path / "x.lock")
    assert a.acquire(wait=0)
    assert not b.acquire(wait=0.3)
    a.release()
    assert b.acquire(wait=0)
    b.release()


def test_two_agents_indexing_at_once_give_one_copy_of_each_turn(cfg, homes):
    _big_codex_history(homes)
    env = dict(os.environ)
    procs = [subprocess.Popen([sys.executable, "-m", "agentsmind", "index"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) for _ in range(3)]
    results = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [r[1].decode() for r in results]
    store = Store(cfg.db_path)
    dups = store.con.execute("SELECT COUNT(*) FROM (SELECT source_path, seq, COUNT(*) c FROM turns "
                             "GROUP BY source_path, seq HAVING c > 1)").fetchone()[0]
    total = store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    store.close()
    assert dups == 0
    assert total > 4000


def test_server_answers_from_current_index_while_another_process_indexes(cfg, store, indexed):
    server = Server(cfg)
    lock = index_lock(cfg.db_path)
    assert lock.acquire(wait=0)  # another agent's server is busy indexing
    try:
        t = time.monotonic()
        res = server.call_tool("search_history", {"query": "xhttp"})
        assert time.monotonic() - t < 5
        assert not res["isError"] and json.loads(res["content"][0]["text"])["hits"]
        assert server._last_refresh is None  # it will try to refresh again on the next call
    finally:
        lock.release()
    assert Indexer(cfg, store).run(wait=0).busy is False


def _damage(cfg):
    for suffix in ("-wal", "-shm"):
        p = cfg.db_path.with_name(cfg.db_path.name + suffix)
        if p.exists():
            p.unlink()
    cfg.db_path.write_bytes(b"this is not an sqlite file " * 400)


def test_damaged_index_is_explained_and_rebuilt(cfg, homes):
    assert run("index")[0] == 0
    _damage(cfg)
    code, _, err = run("search", "xhttp", "--no-refresh")
    assert code == 2 and "damaged" in err and "--rebuild" in err
    server = Server(cfg)  # starts even with a damaged file
    res = server.call_tool("search_history", {"query": "xhttp"})
    assert res["isError"] and "--rebuild" in res["content"][0]["text"]
    code, out, err = run("doctor")
    assert code == 0 and "damaged" in json.loads(out)["index_check"]
    code, out, err = run("index", "--rebuild")
    assert code == 0, err
    assert json.loads(out)["rebuild"] == "damaged file replaced"
    res = server.call_tool("search_history", {"query": "xhttp"})  # same server recovers, no restart
    assert not res["isError"] and json.loads(res["content"][0]["text"])["hits"][0]["agent"] == "codex"


def test_rebuild_of_healthy_index_keeps_handoffs(cfg, homes, tmp_path):
    assert run("index")[0] == 0
    project = tmp_path / "proj"
    project.mkdir()
    assert run("handoff", "write", str(project), "--goal", "Проверить пересборку", "--from-agent", "codex")[0] == 0
    store = Store(cfg.db_path)
    before = store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    store.close()
    code, out, err = run("index", "--rebuild")
    assert code == 0, err
    assert json.loads(out)["rebuild"] == "emptied in place"
    store = Store(cfg.db_path)
    assert store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == before
    assert store.con.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0] == 1
    store.close()
    code, out, _ = run("search", "xhttp", "--json", "--no-refresh")
    assert json.loads(out)["hits"][0]["agent"] == "codex"
