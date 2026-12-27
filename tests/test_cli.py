import json
import os
import subprocess
import sys

from agentsmind.cli import AGENTS_MD_BLOCK, main, snippets
from agentsmind.search import Searcher
from agentsmind.store import Store


def run(*args):
    out = subprocess.run([sys.executable, "-m", "agentsmind", *args], capture_output=True, env=dict(os.environ),
                         timeout=60)
    return out.returncode, out.stdout.decode("utf-8"), out.stderr.decode("utf-8")


def test_cli_end_to_end(cfg, tmp_path):
    code, out, _ = run("index")
    assert code == 0 and json.loads(out)["new_turns"] > 0
    code, out, _ = run("search", "xhttp", "--json", "--no-refresh")
    assert json.loads(out)["hits"][0]["agent"] == "codex"
    code, out, _ = run("sessions", "--agent", "antigravity", "--no-refresh")
    assert "Docfinder" in out
    project = tmp_path / "p"
    project.mkdir()
    code, out, err = run("handoff", "write", str(project), "--goal", "Проверить мост",
                         "--failed", "ROCm", "--next", "Vulkan", "--from-agent", "codex")
    assert code == 0, err
    code, out, _ = run("handoff", "read", str(project))
    assert "Проверить мост" in out and "ROCm" in out
    code, out, _ = run("doctor")
    assert json.loads(out)["fts5"] in (True, False)


def test_init_project(cfg, tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    rules = "# Rules\r\nПравило\n".encode("utf-8")  # mixed line ends must survive
    (project / "AGENTS.md").write_bytes(rules)
    assert main(["init-project", str(project)]) == 0
    assert "agentsmind:start" not in (project / "AGENTS.md").read_text(encoding="utf-8"), "dry run by default"
    assert main(["init-project", str(project), "--write"]) == 0
    assert main(["init-project", str(project), "--write"]) == 0
    text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert (project / "AGENTS.md").read_bytes().startswith(rules) and text.count("agentsmind:start") == 1
    assert (project / ".agent-context").is_dir()
    assert "handoff_read" in AGENTS_MD_BLOCK


def test_snippets_quote_windows_paths():
    s = snippets(r"C:\Users\alex\AgentsMind\.venv\Scripts\python.exe")
    assert r'command = "C:\\Users\\alex\\AgentsMind\\.venv\\Scripts\\python.exe"' in s
    assert '"args": ["-m", "agentsmind", "serve"]' in s
    assert r"%USERPROFILE%\.gemini\config\mcp_config.json" in s


def test_claude_snippet_puts_the_name_before_the_variables(cfg):
    """`claude mcp add -e` takes every following word as a variable, so the name must come first."""
    line = next(x for x in snippets("python", cfg).splitlines() if x.startswith("claude mcp add"))
    assert line.startswith("claude mcp add --scope user agentsmind -e AGENTSMIND_HOME=")
    assert line.endswith('-- "python" -m agentsmind serve')


def test_search_works_without_fts5(cfg, indexed, store):
    store.has_fts = False  # as on a Python whose SQLite lacks FTS5
    res = Searcher(store).search("xhttp")
    assert res["hits"] and res["hits"][0]["agent"] == "codex"


def test_reopening_index_keeps_data(cfg, indexed):
    s = Store(cfg.db_path)
    try:
        assert s.con.execute("SELECT COUNT(*) FROM turns").fetchone()[0] > 0
    finally:
        s.close()


def test_cli_vacuum_drops_deleted_sessions(cfg, homes):
    assert run("index")[0] == 0
    homes["cx_legacy"].unlink()
    code, out, err = run("vacuum")
    assert code == 0, err
    assert json.loads(out)["files_removed"] == 1
    assert b"restic" not in cfg.db_path.read_bytes()
