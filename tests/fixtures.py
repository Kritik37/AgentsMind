"""Synthetic agent histories that mimic the on-disk formats of the three agents.

The secrets below are fake and exist only to prove they get masked.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

CC_SESSION = "11111111-aaaa-4bbb-8ccc-000000000001"
CODEX_SESSION = "22222222-aaaa-4bbb-8ccc-000000000002"
CODEX_LEGACY = "22222222-aaaa-4bbb-8ccc-000000000003"
AG_SESSION = "33333333-aaaa-4bbb-8ccc-000000000004"

FAKE_ANTHROPIC = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0" * 3
FAKE_VLESS = "vless://0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b@203.0.113.7:443?security=reality&pbk=abcDEF123#my-vps"
FAKE_GH = "ghp_" + "Zx9" * 12

PROJECT_ATLAS = "C:\\Users\\alex\\proj\\atlas"
PROJECT_VPN = "C:\\Users\\alex\\proj\\vpn"
PROJECT_DF_URI = "file:///c%3A/Users/alex/proj/docfinder"


def _jsonl(path: Path, records: list[dict], trailing_newline: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    path.write_text(text + ("\n" if trailing_newline else ""), encoding="utf-8")
    return path


def claude_records() -> list[dict]:
    base = {"sessionId": CC_SESSION, "cwd": PROJECT_ATLAS, "gitBranch": "main", "isSidechain": False}
    return [
        {"type": "summary", "summary": "Выбор эмбеддера для Атлас", "leafUuid": "x"},
        {**base, "type": "user", "isMeta": True, "timestamp": "2026-11-20T09:00:00Z",
         "message": {"role": "user", "content": "<local-command-stdout>ignored</local-command-stdout>"}},
        {**base, "type": "user", "timestamp": "2026-11-20T09:00:05Z",
         "message": {"role": "user", "content": "Какой эмбеддер выбрать для Атлас на Ryzen? Ключ " + FAKE_ANTHROPIC}},
        {**base, "type": "assistant", "timestamp": "2026-11-20T09:00:30Z",
         "message": {"role": "assistant", "content": [
             {"type": "thinking", "thinking": "private reasoning"},
             {"type": "text", "text": "Предлагаю Qwen3-Embedding-0.6B через llama.cpp с Vulkan."},
             {"type": "tool_use", "id": "tu1", "name": "Bash",
              "input": {"command": "llama-server --embedding --backend rocm"}}]}},
        {**base, "type": "user", "timestamp": "2026-11-20T09:01:00Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "tu1", "is_error": True,
              "content": "error: ROCm device not found for gfx1150"}]}},
        {**base, "type": "assistant", "timestamp": "2026-11-20T09:01:30Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "ROCm на этой видеокарте не работает, переходим на Vulkan."},
             {"type": "tool_use", "id": "tu2", "name": "Edit",
              "input": {"file_path": "C:\\Users\\alex\\proj\\atlas\\config\\embedder.yaml",
                        "old_string": "rocm", "new_string": "vulkan"}}]}},
        {**base, "type": "user", "timestamp": "2026-11-20T09:02:00Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "tu2", "content": "File updated"}]}},
        {**base, "type": "assistant", "timestamp": "2026-11-20T09:02:30Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "Готово: эмбеддер переведён на Vulkan, осталось замерить скорость."}]}},
    ]


def codex_records() -> list[dict]:
    return [
        {"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta",
         "payload": {"id": CODEX_SESSION, "timestamp": "2026-12-01T10:00:00Z", "cwd": PROJECT_VPN,
                     "originator": "codex_cli_rs", "cli_version": "0.70.0"}},
        {"timestamp": "2026-12-01T10:00:01Z", "type": "response_item",
         "payload": {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "<permissions instructions>sandbox</permissions instructions>"}]}},
        {"timestamp": "2026-12-01T10:00:01Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "<environment_context>\n  <cwd>C:\\x</cwd>\n</environment_context>"}]}},
        {"timestamp": "2026-12-01T10:00:02Z", "type": "turn_context", "payload": {"model": "gpt-5-codex"}},
        {"timestamp": "2026-12-01T10:00:03Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "Почему транспорт XHTTP не поднимается на VPS? Токен " + FAKE_GH}]}},
        {"timestamp": "2026-12-01T10:00:03Z", "type": "event_msg",
         "payload": {"type": "user_message", "message": "duplicate of the prompt"}},
        {"timestamp": "2026-12-01T10:00:10Z", "type": "response_item",
         "payload": {"type": "function_call", "name": "shell", "call_id": "c1",
                     "arguments": json.dumps({"command": ["xray", "run", "-test", "-c", "config.json"]})}},
        {"timestamp": "2026-12-01T10:00:12Z", "type": "response_item",
         "payload": {"type": "function_call_output", "call_id": "c1",
                     "output": json.dumps({"output": "Failed to start: invalid xhttp path", "metadata": {"exit_code": 1}})}},
        {"timestamp": "2026-12-01T10:00:20Z", "type": "response_item",
         "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c2",
                     "input": "*** Begin Patch\n*** Update File: server/config.json\n@@\n-  \"path\": \"x\"\n+  \"path\": \"/xh\"\n*** End Patch"}},
        {"timestamp": "2026-12-01T10:00:21Z", "type": "response_item",
         "payload": {"type": "custom_tool_call_output", "call_id": "c2", "output": "Success. Updated files: server/config.json"}},
        {"timestamp": "2026-12-01T10:00:30Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "Путь XHTTP исправлен. Ссылка клиента: " + FAKE_VLESS}]}},
        {"timestamp": "2026-12-01T10:00:30Z", "type": "event_msg",
         "payload": {"type": "agent_message", "message": "duplicate of the answer"}},
    ]


def codex_legacy_records() -> list[dict]:
    return [
        {"id": CODEX_LEGACY, "timestamp": "2025-04-01T08:00:00Z", "instructions": ""},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "старый формат: настроить бэкап"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Бэкап настроен через restic."}]},
    ]


def antigravity_records() -> list[dict]:
    return [
        {"step_index": 0, "source": "SYSTEM", "type": "CONVERSATION_HISTORY", "status": "DONE",
         "created_at": "2026-12-05T12:00:00Z"},
        {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-12-05T12:00:01Z",
         "content": "<USER_REQUEST>\nДобавь в Docfinder отсечение слабых результатов по порогу\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>local time 15:00</ADDITIONAL_METADATA>"},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-05T12:00:05Z", "content": "Сначала посмотрю модуль поиска.",
         "thinking": "hidden", "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "C:\\Users\\alex\\proj\\docfinder\\search.py"}}]},
        {"step_index": 3, "source": "MODEL", "type": "VIEW_FILE", "status": "DONE",
         "created_at": "2026-12-05T12:00:06Z", "content": "def search(q): ..."},
        {"step_index": 5, "source": "MODEL", "type": "RUN_COMMAND", "status": "ERROR",
         "created_at": "2026-12-05T12:00:09Z", "content": "pytest: 2 failed, cosine threshold too strict"},
        {"step_index": 4, "source": "SYSTEM", "type": "EPHEMERAL_MESSAGE", "status": "DONE",
         "created_at": "2026-12-05T12:00:07Z", "content": "reminder"},
        {"step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-05T12:00:20Z", "content": "Порог косинуса 0.35 и отрыв от лучшего результата добавлены."},
    ]


def build_homes(root: Path) -> dict[str, Path]:
    """Create Claude Code, Codex and Antigravity homes under ``root``."""
    claude = root / "claude"
    codex = root / "codex"
    ag = root / "gemini" / "antigravity"
    cc_file = _jsonl(claude / "projects" / "C--Users-alex-proj-atlas" / f"{CC_SESSION}.jsonl", claude_records())
    cx_file = _jsonl(codex / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{CODEX_SESSION}.jsonl",
                     codex_records())
    cx_legacy = _jsonl(codex / "sessions" / "2025" / "04" / "01" / f"rollout-2025-04-01T08-00-00-{CODEX_LEGACY}.jsonl",
                       codex_legacy_records())
    conv = ag / "brain" / AG_SESSION
    ag_file = _jsonl(conv / ".system_generated" / "logs" / "transcript.jsonl", antigravity_records())
    (conv / "implementation_plan.md").write_text(
        "# План\n\n1. Порог косинуса\n2. Отрыв от лучшего результата\n3. Тесты на пороги\n", encoding="utf-8")
    (ag / "annotations").mkdir(parents=True)
    (ag / "annotations" / f"{AG_SESSION}.pbtxt").write_text('title: "Порог релевантности во Docfinder"\n', encoding="utf-8")
    con = sqlite3.connect(ag / "conversation_summaries.db")
    con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, "
                "workspace_uris TEXT, parent_conversation_id TEXT)")
    con.execute("INSERT INTO conversation_summaries VALUES (?,?,?,NULL)",
                (AG_SESSION, None, json.dumps([PROJECT_DF_URI])))
    con.commit()
    con.close()
    return {"claude": claude, "codex": codex, "antigravity": ag, "cc_file": cc_file, "cx_file": cx_file,
            "cx_legacy": cx_legacy, "ag_file": ag_file, "home": root / "am-home"}


def append_jsonl(path: Path, records: list[dict], newline: bool = True) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if newline else ""))
