import os

from fixtures import AG_SESSION, CC_SESSION, FAKE_ANTHROPIC, FAKE_GH, FAKE_VLESS, append_jsonl, claude_records

from agentsmind.indexer import Indexer
from agentsmind.search import Filters, Searcher, build_match


def all_text(store):
    return "\n".join(r[0] for r in store.con.execute("SELECT text || ' ' || COALESCE(files,'') FROM turns"))


def test_index_all_agents(indexed, store):
    rep = indexed.as_dict()
    assert set(rep["turns_by_agent"]) == {"claude_code", "codex", "antigravity"}
    assert not rep["errors"]
    keys = {r[0] for r in store.con.execute("SELECT key FROM sessions")}
    assert f"claude_code:{CC_SESSION}" in keys and f"antigravity:{AG_SESSION}" in keys


def test_secrets_never_reach_the_index(indexed, store):
    text = all_text(store)
    for secret in (FAKE_ANTHROPIC, FAKE_GH, FAKE_VLESS, "0f1e2d3c-4b5a"):
        assert secret not in text
    fts = "\n".join(r[0] for r in store.con.execute("SELECT text FROM turns_fts"))
    assert FAKE_ANTHROPIC not in fts


def test_second_run_reads_nothing(cfg, store, indexed):
    rep = Indexer(cfg, store).run()
    assert rep.new_turns == 0 and rep.updated == 0


def test_only_new_lines_are_read(cfg, store, homes, indexed):
    before = store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    rec = dict(claude_records()[-1])
    rec["message"] = {"role": "user", "content": "Замер скорости эмбеддера на Vulkan: 420 токенов в секунду"}
    rec["type"] = "user"
    append_jsonl(homes["cc_file"], [rec], newline=False)  # still being written
    rep = Indexer(cfg, store).run()
    assert rep.new_turns == 0
    with open(homes["cc_file"], "a", encoding="utf-8") as fh:
        fh.write("\n")
    rep = Indexer(cfg, store).run()
    assert rep.new_turns == 1
    after = store.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    assert after == before + 1
    seqs = [r[0] for r in store.con.execute(
        "SELECT seq FROM turns WHERE session_key=? ORDER BY seq", (f"claude_code:{CC_SESSION}",))]
    assert seqs == list(range(len(seqs))), "turn numbers continue after an incremental read"


def test_rewritten_file_is_reindexed(cfg, store, homes, indexed):
    homes["cc_file"].write_text(homes["cc_file"].read_text(encoding="utf-8")[:400].rsplit("\n", 1)[0] + "\n",
                                encoding="utf-8")
    Indexer(cfg, store).run()
    n = store.con.execute("SELECT COUNT(*) FROM turns WHERE session_key=?",
                          (f"claude_code:{CC_SESSION}",)).fetchone()[0]
    assert n <= 2


def test_deleted_file_is_dropped(cfg, store, homes, indexed):
    os.remove(homes["cx_legacy"])
    rep = Indexer(cfg, store).run()
    assert rep.removed == 1
    assert "restic" not in all_text(store)


def test_search_across_agents_with_russian_forms(indexed, store):
    s = Searcher(store)
    res = s.search("эмбеддеры vulkan")
    assert res["hits"] and res["hits"][0]["agent"] == "claude_code"
    res = s.search("порогом косинуса")
    assert any(h["agent"] == "antigravity" for h in res["hits"])
    res = s.search("xhttp")
    assert res["hits"][0]["agent"] == "codex"


def test_project_filter_by_path_and_name(indexed, store):
    s = Searcher(store)
    by_path = s.search("порог", Filters(project="c:/users/alex/proj/docfinder"))
    by_name = s.search("порог", Filters(project="docfinder"))
    windows = s.search("порог", Filters(project="C:\\Users\\Alex\\proj\\DocFinder\\"))
    for res in (by_path, by_name, windows):
        assert res["hits"] and all(h["agent"] == "antigravity" for h in res["hits"])


def test_unknown_project_fails_closed(indexed, store):
    s = Searcher(store)
    res = s.search("порог", Filters(project="D:\\nowhere"))
    assert res["hits"] == [] and "not found" in res["note"]
    assert s.list_sessions(Filters(project="nowhere"))["sessions"] == []


def test_agent_filter_and_dedupe(indexed, store):
    s = Searcher(store)
    res = s.search("эмбеддер vulkan rocm", Filters(agent="claude_code"), per_session=2)
    assert res["hits"] and all(h["agent"] == "claude_code" for h in res["hits"])
    assert len(res["hits"]) <= 2


def test_weak_matches_are_cut(indexed, store):
    s = Searcher(store)
    res = s.search("vulkan", min_relative=0.99)
    scores = [h["score"] for h in res["hits"]]
    assert scores and min(scores) >= 0.99 * max(scores)


def test_layered_read(indexed, store):
    s = Searcher(store)
    hit = s.search("ROCm")["hits"][0]
    ctx = s.read_session(hit["session"], hit["turn"], window=1)
    assert any(t["turn"] == hit["turn"] for t in ctx["turns"])
    assert len(ctx["turns"]) <= 3
    assert s.read_session(CC_SESSION[:8])["session"] == f"claude_code:{CC_SESSION}"


def test_list_sessions(indexed, store):
    res = Searcher(store).list_sessions()
    assert len(res["sessions"]) == 4
    titles = {r["session"]: r["title"] for r in res["sessions"]}
    assert titles[f"antigravity:{AG_SESSION}"] == "Порог релевантности во Docfinder"


def test_match_expression_is_safe():
    assert build_match('"; DROP TABLE turns; --') is not None
    assert build_match("NOT AND OR") is not None
    assert build_match("!!") is None


def test_hostile_queries_do_not_crash(indexed, store):
    s = Searcher(store)
    for q in ['"', "NEAR(", "a*b", "OR", "файл.py:12", "C:\\Users\\x"]:
        assert "hits" in s.search(q)


def test_unfiltered_fts_avoids_joins(indexed, store):
    s = Searcher(store)
    traced: list[str] = []
    store.con.set_trace_callback(traced.append)
    try:
        unfiltered = s._fts('"vulkan"', Filters(), None, 20)
    finally:
        store.con.set_trace_callback(None)
    assert unfiltered
    assert traced and all("JOIN" not in sql.upper() for sql in traced)
    filtered = s._fts('"vulkan"', Filters(agent="claude_code"), None, 20)
    assert [i for i, _ in filtered] == [i for i, _ in unfiltered]


def test_claude_code_rename_updates_title_and_is_searchable(cfg, store, homes, indexed):
    key = f"claude_code:{CC_SESSION}"
    before = store.get_session(key)
    append_jsonl(homes["cc_file"], [
        {"type": "custom-title", "customTitle": "Квантовый телепорт " + FAKE_GH, "sessionId": CC_SESSION}])
    rep = Indexer(cfg, store).run()
    assert rep.new_turns == 0
    after = store.get_session(key)
    assert after["title"].startswith("Квантовый телепорт") and FAKE_GH not in after["title"]
    assert (after["project"], after["started_at"], after["turn_count"]) == (
        before["project"], before["started_at"], before["turn_count"])
    hits = Searcher(store).search("квантовый телепорт")["hits"]
    assert hits and hits[0]["session"] == key
