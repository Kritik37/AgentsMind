import sys

import pytest
from fixtures import AG_SESSION, CC_SESSION, CODEX_LEGACY, CODEX_SESSION

from agentsmind.parsers import antigravity, claude_code, codex


def test_claude_code(homes):
    res = claude_code.parse(homes["cc_file"])
    assert res.meta.session_id == CC_SESSION
    assert res.meta.project.endswith("atlas")
    assert res.meta.title == "Выбор эмбеддера для Атлас"
    texts = [t.text for t in res.turns]
    assert not any("local-command-stdout" in t for t in texts), "isMeta lines are skipped"
    assert not any("private reasoning" in t for t in texts), "thinking is not indexed"
    edit = next(t for t in res.turns if t.tool == "Edit")
    assert edit.files == ["C:\\Users\\alex\\proj\\atlas\\config\\embedder.yaml"]
    assert any(t.is_error and "ROCm" in t.text for t in res.turns)
    assert res.new_offset == homes["cc_file"].stat().st_size


def test_claude_code_custom_title(tmp_path):
    from fixtures import CC_SESSION, _jsonl, claude_records

    def title(name):
        return {"type": "custom-title", "customTitle": name, "sessionId": CC_SESSION}

    recs = [title("Первое имя"), *claude_records(), title("Новое имя"), title("  ")]
    res = claude_code.parse(_jsonl(tmp_path / f"{CC_SESSION}.jsonl", recs))
    assert res.meta.title == "Новое имя", "the last non-empty name wins, also over a summary"
    plain = claude_code.parse(_jsonl(tmp_path / "plain" / f"{CC_SESSION}.jsonl", claude_records()))
    assert len(res.turns) == len(plain.turns), "title records are not turns"


def test_codex(homes):
    res = codex.parse(homes["cx_file"])
    assert res.meta.session_id == CODEX_SESSION
    assert res.meta.project.endswith("vpn")
    users = [t for t in res.turns if t.role == "user"]
    assert len(users) == 1, "environment context, developer text and event_msg copies are skipped"
    assert "XHTTP" in users[0].text
    failing = [t for t in res.turns if t.kind == "tool_result" and t.is_error]
    assert failing and "invalid xhttp path" in failing[0].text
    patch = next(t for t in res.turns if t.tool == "apply_patch")
    assert patch.files == ["server/config.json"]
    assert sum(1 for t in res.turns if t.role == "assistant" and t.kind == "message") == 1


def test_codex_legacy(homes):
    res = codex.parse(homes["cx_legacy"])
    assert res.meta.session_id == CODEX_LEGACY
    assert [t.role for t in res.turns] == ["user", "assistant"]


def test_codex_compacted_agent_message_titles_and_exit_codes(tmp_path):
    from fixtures import CODEX_SESSION, _jsonl

    codex_dir = tmp_path / "codex"
    _jsonl(codex_dir / "session_index.jsonl", [
        {"id": CODEX_SESSION, "thread_name": "Old synthetic title", "updated_at": "2026-12-01T10:00:00Z"},
        {"id": CODEX_SESSION, "thread_name": "Updated synthetic title", "updated_at": "2026-12-01T11:00:00Z"},
    ])
    records = [
        {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta",
         "payload": {"id": CODEX_SESSION, "timestamp": "2026-12-01T10:00:00Z", "cwd": "C:\\proj\\demo"}},
        {"timestamp": "2026-12-01T10:00:01Z", "type": "token_usage_record", "payload": {"total_tokens": 999}},
        {"timestamp": "2026-12-01T10:00:02Z", "type": "world_state", "payload": {"full": True, "state": {"k": "v"}}},
        {"timestamp": "2026-12-01T10:00:03Z", "type": "response_item",
         "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "hidden thought"}]}},
        {"timestamp": "2026-12-01T10:00:04Z", "type": "response_item",
         "payload": {"type": "agent_message", "id": "am1", "author": "worker_a", "recipient": "main",
                     "content": [{"type": "input_text", "text": "Synthetic subagent report done"}]}},
        {"timestamp": "2026-12-01T10:00:05Z", "type": "response_item",
         "payload": {"type": "function_call_output", "call_id": "c1",
                     "output": "Command exited with code 2\nstderr: synthetic fail"}},
        {"timestamp": "2026-12-01T10:00:06Z", "type": "response_item",
         "payload": {"type": "function_call_output", "call_id": "c2",
                     "output": "exit status 0\nall green"}},
        {"timestamp": "2026-12-01T10:00:07Z", "type": "compacted",
         "payload": {
             "message": "",
             "retained_context": {
                 "user_messages": [{"order": 1, "text": "Retained user goal synthetic"}],
                 "assistant_messages": [{"order": 2, "text": "Retained assistant summary synthetic"}],
             },
             "replacement_history": [
                 {"type": "compaction", "encrypted_content": "ENCRYPTED_BLOB_SHOULD_NOT_APPEAR"},
                 {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "dev boilerplate"}]},
                 {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Replacement user note synthetic"}]},
             ],
         }},
    ]
    rollout = _jsonl(codex_dir / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{CODEX_SESSION}.jsonl", records)
    titles = codex.read_titles(codex_dir)
    res = codex.parse(rollout, 0, titles=titles)

    assert res.meta.title == "Updated synthetic title"
    texts = [t.text for t in res.turns]
    assert not any("hidden thought" in t for t in texts)
    assert not any("ENCRYPTED_BLOB" in t for t in texts)
    assert not any("dev boilerplate" in t for t in texts)

    agent_msgs = [t for t in res.turns if t.kind == "message" and "worker_a" in t.text]
    assert len(agent_msgs) == 1 and "Synthetic subagent report done" in agent_msgs[0].text

    tool_outs = [t for t in res.turns if t.kind == "tool_result"]
    assert len(tool_outs) == 2
    assert tool_outs[0].is_error is True
    assert tool_outs[1].is_error is False

    summaries = [t for t in res.turns if t.kind == "summary"]
    assert len(summaries) == 1
    assert "Retained user goal synthetic" in summaries[0].text
    assert "Retained assistant summary synthetic" in summaries[0].text
    assert "Replacement user note synthetic" in summaries[0].text


def test_codex_skips_event_msg_before_json_loads(tmp_path, monkeypatch):
    import json as json_mod
    from fixtures import CODEX_SESSION, _jsonl

    rollout = _jsonl(tmp_path / f"rollout-2026-12-01T10-00-00-{CODEX_SESSION}.jsonl", [
        {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta",
         "payload": {"id": CODEX_SESSION, "timestamp": "2026-12-01T10:00:00Z", "cwd": "C:\\proj\\demo"}},
        {"timestamp": "2026-12-01T10:00:01Z", "ordinal": 42, "type": "event_msg",
         "payload": {"type": "item_completed", "big": "x" * 200}},
        {"timestamp": "2026-12-01T10:00:02Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": 'Check line {"type":"event_msg"} inside text'}]}},
    ])
    orig_loads = json_mod.loads
    seen_types: list[str] = []

    def tracking_loads(s, *a, **kw):
        obj = orig_loads(s, *a, **kw)
        if isinstance(obj, dict) and "type" in obj:
            seen_types.append(obj["type"])
        return obj

    monkeypatch.setattr("agentsmind.parsers.common.json.loads", tracking_loads)
    res = codex.parse(rollout)
    assert "event_msg" not in seen_types
    assert seen_types == ["session_meta", "response_item"]
    assert len(res.turns) == 1 and '"type":"event_msg"' in res.turns[0].text


def test_codex_zst_warning_and_dedup(cfg, homes, capsys):
    import json as json_mod
    from agentsmind.cli import main as cli_main
    from agentsmind.mcp_server import Server

    sessions_dir = homes["codex"] / "sessions" / "2026" / "12" / "02"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    # 1. Duplicate UUID of existing CODEX_SESSION -> should NOT be counted as skipped
    (sessions_dir / f"rollout-2026-12-02T10-00-00-{CODEX_SESSION}.jsonl.zst").write_bytes(b"fake-zst")
    # 2. Unique UUID -> counted as skipped on Python < 3.14
    unique_id = "99999999-aaaa-4bbb-8ccc-000000000099"
    (sessions_dir / f"rollout-2026-12-02T11-00-00-{unique_id}.jsonl.zst").write_bytes(b"fake-zst")

    if not codex.has_zstd():
        assert codex.skipped_zst_count(homes["codex"]) == 1
        assert all(p.suffix == ".jsonl" for p in codex.discover(homes["codex"]))
        assert cli_main(["doctor"]) == 0
        doc = json_mod.loads(capsys.readouterr().out)
        assert doc["codex"]["skipped_zst_files"] == 1
        assert "warning" in doc["codex"]
        srv = Server(cfg)
        try:
            st = srv.t_status({})
        finally:
            srv.store.close()
        assert st["skipped_zst_files"] == 1
        assert any(".jsonl.zst" in w for w in st.get("warnings", []))


@pytest.mark.skipif(sys.version_info < (3, 14), reason="requires Python 3.14+ stdlib compression.zstd")
def test_codex_zst_parse_py314(tmp_path):
    from compression import zstd
    import json as json_mod

    codex_dir = tmp_path / "codex"
    unique_id = "88888888-aaaa-4bbb-8ccc-000000000088"
    records = [
        {"timestamp": "2026-12-02T10:00:00Z", "type": "session_meta",
         "payload": {"id": unique_id, "timestamp": "2026-12-02T10:00:00Z", "cwd": "C:\\proj\\zst"}},
        {"timestamp": "2026-12-02T10:00:05Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Compressed synthetic prompt"}]}},
    ]
    raw = ("\n".join(json_mod.dumps(r) for r in records) + "\n").encode("utf-8")
    zpath = codex_dir / "sessions" / "2026" / "12" / "02" / f"rollout-2026-12-02T10-00-00-{unique_id}.jsonl.zst"
    zpath.parent.mkdir(parents=True, exist_ok=True)
    zpath.write_bytes(zstd.compress(raw))

    found = codex.discover(codex_dir)
    assert zpath in found
    res = codex.parse(zpath)
    assert res.meta.session_id == unique_id
    assert any("Compressed synthetic prompt" in t.text for t in res.turns)


def test_antigravity(homes):
    summaries = antigravity.read_summaries(homes["antigravity"])
    res = antigravity.parse_transcript(homes["ag_file"], 0, homes["antigravity"], summaries)
    assert res.meta.session_id == AG_SESSION
    assert res.meta.project == "file:///c%3A/Users/alex/proj/docfinder"
    assert res.meta.title == "Порог релевантности во Docfinder"
    first = res.turns[0]
    assert first.role == "user" and "USER_REQUEST" not in first.text and "ADDITIONAL_METADATA" not in first.text
    assert not any(t.text == "reminder" for t in res.turns), "ephemeral reminders are skipped"
    # steps are ordered by step_index even when written out of order
    err = next(t for t in res.turns if t.is_error)
    assert "cosine threshold" in err.text
    assert any(t.files and t.files[0].endswith("search.py") for t in res.turns)


def test_antigravity_discover(homes):
    found = antigravity.discover([homes["antigravity"]])
    kinds = sorted(k for _, _, k in found)
    assert kinds == ["artifact", "transcript"]


def test_antigravity_generic_tool_names_and_errors(tmp_path):
    from fixtures import AG_SESSION, _jsonl

    ag = tmp_path / "antigravity"
    conv = ag / "brain" / AG_SESSION
    records = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-12-06T10:00:00Z", "content": "<USER_REQUEST>Check build</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-06T10:00:01Z", "content": None,
         "tool_calls": [
             {"name": "read_file", "args": {"Path": "C:\\proj\\demo\\app.py"}},
             {"name": "run_command", "args": {"CommandLine": "pytest"}},
         ]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-12-06T10:00:02Z", "content": "def main(): pass"},
        {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-12-06T10:00:03Z", "content": "1 failed", "error": "nonzero exit synthetic"},
        {"step_index": 4, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "ERROR",
         "created_at": "2026-12-06T10:00:04Z", "content": None, "error": "rate limit synthetic"},
    ]
    tf = _jsonl(conv / ".system_generated" / "logs" / "transcript.jsonl", records)
    res = antigravity.parse_transcript(tf, 0, ag, {})
    results = [t for t in res.turns if t.kind == "tool_result"]
    assert [t.tool for t in results] == ["read_file", "run_command"]
    assert results[0].is_error is False
    assert results[1].is_error is True and "nonzero exit synthetic" in results[1].text
    sys_errs = [t for t in res.turns if t.role == "system" and t.is_error]
    assert len(sys_errs) == 1 and "rate limit synthetic" in sys_errs[0].text


def test_antigravity_discover_all_root_md_with_size_limit(tmp_path):
    from fixtures import AG_SESSION, _jsonl

    ag = tmp_path / "antigravity"
    conv = ag / "brain" / AG_SESSION
    _jsonl(conv / ".system_generated" / "logs" / "transcript.jsonl", [])
    (conv / "custom_audit_report.md").write_text("# Synthetic Report\nOK\n", encoding="utf-8")
    (conv / "nested").mkdir(parents=True)
    (conv / "nested" / "ignored.md").write_text("# Nested\n", encoding="utf-8")
    (conv / "huge_dump.md").write_text("x" * (antigravity.MAX_ARTIFACT_BYTES + 100), encoding="utf-8")

    found = antigravity.discover([ag])
    art_names = sorted(p.name for p, _, k in found if k == "artifact")
    assert art_names == ["custom_audit_report.md"]


def test_incomplete_last_line_is_left_for_later(tmp_path):
    from fixtures import _jsonl, claude_records

    p = _jsonl(tmp_path / "s.jsonl", claude_records(), trailing_newline=False)
    res = claude_code.parse(p)
    assert res.new_offset < p.stat().st_size
    assert not any("замерить скорость" in t.text for t in res.turns)
