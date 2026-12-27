"""Search ranking on a small synthetic index: stop-words, AND before OR, titles, tool noise."""

import pytest

from agentsmind.config import normalize_project
from agentsmind.model import MESSAGE, TOOL_RESULT, SessionMeta, Turn
from agentsmind.search import Filters, Searcher, _is_name, build_match, latest_topic, query_terms
from agentsmind.store import Store


def _session(store, agent, sid, title, turns):
    store.upsert_session(SessionMeta(agent=agent, session_id=sid, project="C:\\Work\\demo", title=title))
    store.add_turns(f"{agent}:{sid}", f"/synthetic/{sid}.jsonl", turns)


@pytest.fixture
def qstore(tmp_path):
    store = Store(tmp_path / "q.db")
    _session(store, "codex", "chatty", "Разговор обо всём", [
        Turn("user", MESSAGE, "Как мы это сделали? Где это было?"),
        Turn("assistant", MESSAGE, "Мы это сделали там, где было удобно, как и раньше."),
        Turn("user", MESSAGE, "А как мы на Vulkan?"),
        Turn("assistant", MESSAGE, "Vulkan, Vulkan и ещё раз Vulkan."),
    ])
    _session(store, "antigravity", "target", None, [
        Turn("user", MESSAGE, "Нужно перевести эмбеддер с ROCm на другой бэкенд"),
        Turn("assistant", MESSAGE, "Перевели эмбеддер на Vulkan: ROCm не видит gfx1150, "
                                   "llama.cpp собран с поддержкой Vulkan, скорость выросла."),
    ])
    _session(store, "codex", "vpn", "Настройка Xray Reality на VPS", [
        Turn("user", MESSAGE, "Поднимаем сервер на новом хостинге"),
        Turn("assistant", MESSAGE, "Сервер поднят, порт 443 открыт."),
    ])
    _session(store, "antigravity", "tools", None, [
        Turn("tool", TOOL_RESULT, "grep: deploy script uses rsync over ssh", tool="run_command"),
        Turn("assistant", MESSAGE, "Deploy script uses rsync over ssh."),
    ])
    store.commit()
    yield store
    store.close()


def test_stop_words_are_dropped():
    assert query_terms("Как мы перевели эмбеддер на Vulkan?") == ["перевели", "эмбеддер", "Vulkan"]
    assert "Как" not in (build_match("Как мы перевели эмбеддер?") or "")
    # a query made only of stop-words still searches
    assert query_terms("что это") == ["что", "это"]


def test_topic_words_beat_chatty_turns(qstore):
    hits = Searcher(qstore).search("Как мы перевели эмбеддер на Vulkan?")["hits"]
    assert hits and hits[0]["session"] == "antigravity:target"


def test_turn_with_all_words_ranks_first(qstore):
    hits = Searcher(qstore).search("ROCm Vulkan")["hits"]
    assert hits[0]["session"] == "antigravity:target"


def test_session_title_is_searched(qstore):
    hits = Searcher(qstore).search("где настраивали Reality на VPS")["hits"]
    assert any(h["session"] == "codex:vpn" for h in hits)
    assert hits[0]["session"] == "codex:vpn"


def test_message_beats_tool_result_with_same_words(qstore):
    hits = Searcher(qstore).search("deploy rsync ssh", per_session=2)["hits"]
    assert hits[0]["kind"] == "message"


RARE_QUERY = "Утренний список: полить цветы, номер полки и Zephyrbook"


@pytest.fixture
def rare_store(tmp_path):
    """Everyday words in every session, one rare name in a single session that lacks them."""
    store = Store(tmp_path / "rare.db")
    for i in range(6):
        _session(store, "codex", f"daily{i}", None, [
            Turn("user", MESSAGE, f"Утренний список, номер {i}: полить цветы у полки"),
            Turn("assistant", MESSAGE, f"Утренний список {i} готов."),
        ])
    filler = " ".join(f"шаг{i} настройка сервера и проверка входа" for i in range(80))  # long turn, low BM25
    _session(store, "antigravity", "topic", None, [
        Turn("user", MESSAGE, f"Подключи Zephyrbook. {filler}"),
        Turn("assistant", MESSAGE, f"Zephyrbook подключён. {filler}"),
    ])
    store.commit()
    yield store
    store.close()


def test_rare_name_keeps_the_last_place(rare_store):
    query = RARE_QUERY
    hits = Searcher(rare_store).search(query, limit=5)["hits"]
    assert len(hits) == 5
    assert hits[-1]["session"] == "antigravity:topic" and "Zephyrbook" in hits[-1]["snippet"]
    assert all(h["session"].startswith("codex:daily") for h in hits[:-1])
    assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)


def test_rare_name_hit_respects_filters_and_a_single_place(rare_store):
    query = RARE_QUERY
    s = Searcher(rare_store)
    only_codex = s.search(query, Filters(agent="codex"), limit=5)["hits"]
    assert len(only_codex) == 5 and all(h["agent"] == "codex" for h in only_codex)
    assert s.search(query, limit=1)["hits"][0]["session"].startswith("codex:daily")


def test_rare_name_already_found_changes_nothing(qstore, monkeypatch):
    s = Searcher(qstore)
    query = "Как мы перевели эмбеддер на Vulkan?"
    with_rule = s.search(query, limit=3)["hits"]
    monkeypatch.setattr(Searcher, "_add_rare_name_hit", lambda *a: None)
    assert s.search(query, limit=3)["hits"] == with_rule


def test_session_that_only_quotes_the_query_does_not_hide_the_real_one(rare_store):
    _session(rare_store, "codex", "quotes", None, [Turn("user", MESSAGE, RARE_QUERY)])
    rare_store.commit()
    hits = Searcher(rare_store).search(RARE_QUERY, limit=5)["hits"]
    assert hits[0]["session"] == "codex:quotes"
    assert hits[-1]["session"] == "antigravity:topic"


def test_rare_everyday_word_does_not_take_a_place(rare_store):
    _session(rare_store, "codex", "verb", None, [Turn("user", MESSAGE, "Покрасили " + "разное " * 300)])
    rare_store.commit()
    hits = Searcher(rare_store).search("Покрасили утренний список, полить цветы, номер полки", limit=5)["hits"]
    assert all(h["session"].startswith("codex:daily") for h in hits)


@pytest.mark.parametrize("word,query,expected", [
    ("notebook", "утренний список и notebook", True),
    ("Zephyr", "what about Zephyr setup", True),
    ("rc5", "what changed in rc5", True),
    ("покрасили", "чем покрасили забор", False),
    ("Утренний", "Утренний список", False),
    ("setup", "network setup steps", False),
])
def test_is_name(word, query, expected):
    assert _is_name(word, query) is expected


@pytest.fixture
def dated_store(tmp_path):
    store = Store(tmp_path / "dated.db")
    _session(store, "codex", "main", None, [
        Turn("user", MESSAGE, "Установи Zephyrbook, это новая задача", ts="2026-01-01T10:00:00Z"),
        Turn("assistant", MESSAGE, "Zephyrbook установлен, Zephyrbook работает", ts="2026-01-01T11:00:00Z"),
        Turn("assistant", MESSAGE, "Zephyrbook: доступ к полкам выдан", ts="2026-01-05T10:00:00Z"),
        Turn("assistant", MESSAGE, "Обновил сервер. " + "Проверил вход и настройки. " * 60 + "Zephyrbook не трогал.",
             ts="2026-01-06T10:00:00Z"),
    ])
    _session(store, "antigravity", "older", None, [
        Turn("user", MESSAGE, "Последняя задача: полить цветы", ts="2025-12-01T10:00:00Z"),
        Turn("assistant", MESSAGE, "Последняя задача готова", ts="2025-12-01T11:00:00Z"),
        *[Turn("assistant", MESSAGE, f"Обычный ход {i} про погоду", ts="2025-12-02T10:00:00Z") for i in range(30)],
    ])
    store.commit()
    yield store
    store.close()


@pytest.mark.parametrize("query", ["Какая была последняя задача по Zephyrbook", "latest work on Zephyrbook"])
def test_latest_question_puts_the_newest_turn_on_the_topic_first(dated_store, query):
    hits = Searcher(dated_store).search(query, limit=5)["hits"]
    assert (hits[0]["session"], hits[0]["turn"]) == ("codex:main", 2)
    assert all(h["session"] == "codex:main" for h in hits)  # "last" and "task" are not the topic
    assert len({(h["session"], h["turn"]) for h in hits}) == len(hits)


def test_latest_question_respects_filters(dated_store):
    s = Searcher(dated_store)
    assert s.search("последняя задача по Zephyrbook", Filters(agent="antigravity"))["hits"] == []
    assert s.search("последняя задача по Zephyrbook", Filters(since="2026-02-01"))["hits"] == []


def test_question_without_latest_keeps_the_usual_order(dated_store, monkeypatch):
    s = Searcher(dated_store)
    monkeypatch.setattr(Searcher, "_latest_turn", lambda *a: pytest.fail("not a question about time"))
    assert s.search("как установили Zephyrbook")["hits"]


@pytest.mark.parametrize("query,topic", [
    ("последняя задача по Zephyrbook", "по Zephyrbook"),
    ("what was the latest task on Zephyrbook", "what was the on Zephyrbook"),
    ("недавние ошибки сборки", "ошибки сборки"),
    ("последняя задача", "задача"),
    ("последний", None),
    ("задача по Zephyrbook", None),
    ("последовательность запуска", None),
])
def test_latest_topic(query, topic):
    assert latest_topic(query) == topic


def test_long_path_prefix_does_not_hide_sessions_from_the_project_filter(tmp_path):
    path = tmp_path / "prefix.db"
    store = Store(path)
    store.upsert_session(SessionMeta(agent="codex", session_id="a", project="\\\\?\\C:\\Work\\demo"))
    store.add_turns("codex:a", "/synthetic/a.jsonl", [Turn("user", MESSAGE, "Zephyrbook")])
    store.commit()
    s = Searcher(store)
    assert s.search("Zephyrbook", Filters(project="C:\\Work\\demo"))["hits"]
    # an index made by an older version is repaired when it is opened
    store.con.execute("UPDATE sessions SET project_key='//?/c:/work/demo'")
    store.con.execute("PRAGMA user_version=0")
    store.commit()
    store.close()
    store = Store(path)
    assert Searcher(store).search("Zephyrbook", Filters(project="C:\\Work\\demo"))["hits"]
    store.close()


def test_normalize_project_long_paths():
    assert normalize_project("\\\\?\\C:\\Work\\Demo\\") == "c:/work/demo"
    assert normalize_project("\\\\?\\UNC\\server\\share") == normalize_project("\\\\server\\share")
