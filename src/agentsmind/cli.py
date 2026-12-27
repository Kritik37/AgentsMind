"""Command line: agentsmind <command>."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import __version__
from . import handoff as handoff_mod
from .config import Config
from .embed import from_config
from .errorlog import log_error, recent_errors
from . import indexer as indexer_mod
from .indexer import Indexer
from .lock import index_lock
from .parsers import antigravity, claude_code, codex
from .search import Filters, Searcher
from .store import SKIPPED_RECORDS_WARNING, IndexDamaged, IndexUnavailable, Store, is_damage

AGENTS_MD_BLOCK = """\
<!-- agentsmind:start -->
## Shared memory between agents (AgentsMind)

This project is worked on by several coding agents (Codex, Claude Code, Antigravity).
They share history and hand-offs through the `agentsmind` MCP server.

1. Before you start: call `handoff_read` with this project's absolute path and follow
   `.agent-context/HANDOFF.md`. Do not repeat anything listed under "Failed attempts"
   without new evidence.
2. When you need earlier decisions, commands or errors: call `search_history`
   (pass `project` = this folder), then `read_session` for the hit you need.
3. Before you stop, or when the user says they will continue in another agent:
   call `handoff_draft` for your session, check it, then `handoff_write` with goal,
   done, open questions, failed attempts and next steps.

If the MCP server is not available, read and update `.agent-context/HANDOFF.md` directly.
<!-- agentsmind:end -->
"""


def _print(data) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _open(cfg: Config):
    store = Store(cfg.db_path)
    return store, from_config(cfg)


def cmd_index(cfg: Config, args) -> int:
    if getattr(args, "rebuild", False):
        rep, mode = indexer_mod.rebuild(cfg, from_config(cfg))
        out = rep.as_dict()
        out["rebuild"] = mode
        _print(out)
        return 0
    store, emb = _open(cfg)
    rep = Indexer(cfg, store, emb).run(wait=600)
    _print(rep.as_dict())
    return 1 if rep.busy else 0


def cmd_vacuum(cfg: Config, args) -> int:
    store, _ = _open(cfg)
    lock = index_lock(cfg.db_path)
    if not lock.acquire(wait=600):
        print("error: another AgentsMind process is updating the index; try again in a minute", file=sys.stderr)
        return 1
    try:
        rep = Indexer(cfg, store)._run()
        store.vacuum()
    finally:
        lock.release()
    _print({"files_removed": rep.removed, "errors": rep.errors[:20], "vacuumed": str(cfg.db_path)})
    return 0


def cmd_search(cfg: Config, args) -> int:
    store, emb = _open(cfg)
    if not args.no_refresh:
        Indexer(cfg, store, emb).run(wait=5)
    res = Searcher(store, emb).search(" ".join(args.query), Filters(args.agent, args.project, args.since),
                                     limit=args.limit, mode=args.mode)
    if args.json:
        _print(res)
        return 0
    if not res["hits"]:
        print(res.get("note") or "nothing found")
    for h in res["hits"]:
        print(f"[{h['agent']}] {h['session']}  turn {h['turn']}  {h['ts'] or ''}  {h['project'] or ''}")
        print(f"    {h['snippet']}")
    return 0


def cmd_sessions(cfg: Config, args) -> int:
    store, emb = _open(cfg)
    if not args.no_refresh:
        Indexer(cfg, store, emb).run(wait=5)
    res = Searcher(store, emb).list_sessions(Filters(args.agent, args.project, args.since), args.limit)
    if args.json:
        _print(res)
        return 0
    for s in res["sessions"]:
        print(f"{s['updated_at'] or s['started_at'] or '':20}  {s['session']}  {s['turns']:>4} turns  "
              f"{s['project'] or ''}\n    {s['title'] or ''}")
    if not res["sessions"]:
        print(res.get("note") or "no sessions")
    return 0


def cmd_show(cfg: Config, args) -> int:
    store, emb = _open(cfg)
    _print(Searcher(store, emb).read_session(args.session, args.turn, args.window))
    return 0


def cmd_handoff(cfg: Config, args) -> int:
    store, emb = _open(cfg)
    if args.action == "draft":
        Indexer(cfg, store, emb).run(wait=5)
        _print(handoff_mod.draft(store, args.session))
    elif args.action == "read":
        res = handoff_mod.read(cfg, store, args.project)
        print(res["content"] if res.get("content") else res.get("note"))
    else:
        res = handoff_mod.write(cfg, store, args.project, args.goal, args.done, args.open, args.failed,
                                args.next, args.file, args.from_agent, args.to_agent, args.session)
        _print(res)
    return 0


def cmd_doctor(cfg: Config, args) -> int:
    codex_info: dict = {
        "dir": str(cfg.codex_dir),
        "exists": cfg.codex_dir.is_dir(),
        "session_files": len(codex.discover(cfg.codex_dir)),
    }

    checks = {
        "agentsmind": __version__,
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "sqlite": sqlite3.sqlite_version,
        "index_db": str(cfg.db_path),
        "claude_code": {"dir": str(cfg.claude_dir), "exists": cfg.claude_dir.is_dir(),
                        "session_files": len(claude_code.discover(cfg.claude_dir))},
        "codex": codex_info,
        "antigravity": [{"dir": str(b), "exists": b.is_dir(),
                         "conversations": len(antigravity.conversation_dirs(b))}
                        for b in cfg.antigravity_dirs],
        "embeddings": cfg.embed_url or "off",
    }
    indexed: list[str] = []
    if cfg.db_path.exists():
        try:
            st = Store(cfg.db_path)
            checks["index_version"] = st.version()
            checks["index_check"] = st.check()
            if checks["index_check"] == "ok":
                indexed = st.known_files("codex")
                problems = st.problems()
                checks.update(problems)
                if "skipped_records" in problems:
                    checks["skipped_records_warning"] = SKIPPED_RECORDS_WARNING
            st.close()
        except IndexUnavailable as e:
            checks["index_check"] = str(e)
    else:
        checks["index_check"] = "no index yet: run `agentsmind index`"
    checks["error_log"] = str(cfg.log_path)
    checks["recent_errors"] = recent_errors(cfg)
    zst_skipped = codex.skipped_zst_count(cfg.codex_dir, indexed)
    if zst_skipped:
        codex_info["skipped_zst_files"] = zst_skipped
        codex_info["warning"] = codex.skipped_zst_warning(zst_skipped)
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        checks["fts5"] = True
    except sqlite3.OperationalError:
        checks["fts5"] = False
    _print(checks)
    return 0


def snippets(python: str, cfg: Config | None = None) -> str:
    """MCP settings for the three agents.

    Paths are written out in full and passed as environment variables, because
    some agents start MCP servers with a trimmed environment.
    """
    py_json = json.dumps(python)
    env = {}
    if cfg is not None:
        env = {"AGENTSMIND_HOME": str(cfg.home), "AGENTSMIND_CLAUDE_DIR": str(cfg.claude_dir),
               "AGENTSMIND_CODEX_DIR": str(cfg.codex_dir),
               "AGENTSMIND_ANTIGRAVITY_DIRS": os.pathsep.join(str(p) for p in cfg.antigravity_dirs)}
        if cfg.embed_url:
            env["AGENTSMIND_EMBED_URL"] = cfg.embed_url
            if cfg.embed_model:
                env["AGENTSMIND_EMBED_MODEL"] = cfg.embed_model
    toml_env = ", ".join(f"{k} = {json.dumps(v)}" for k, v in env.items())
    json_env = ",\n    ".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in env.items())
    claude_env = " ".join(f'-e {k}="{v}"' for k, v in env.items())
    codex_env = f"\nenv = {{ {toml_env} }}" if env else ""
    ag_env = f',\n  "env": {{\n    {json_env}\n  }}' if env else ""
    return f"""\
# Claude Code (run once in a terminal):
claude mcp add --scope user agentsmind {claude_env + " " if claude_env else ""}-- "{python}" -m agentsmind serve

# Codex: add to %USERPROFILE%\\.codex\\config.toml
[mcp_servers.agentsmind]
command = {py_json}
args = ["-m", "agentsmind", "serve"]{codex_env}

# Antigravity: Agent panel -> ... -> MCP Servers -> Manage MCP Servers -> View raw config
# (usually %USERPROFILE%\\.gemini\\config\\mcp_config.json), add inside "mcpServers":
"agentsmind": {{
  "command": {py_json},
  "args": ["-m", "agentsmind", "serve"]{ag_env}
}}
"""


def cmd_snippets(cfg: Config, args) -> int:
    print(snippets(args.python or sys.executable, cfg))
    return 0


def cmd_init_project(cfg: Config, args) -> int:
    project = Path(args.project).expanduser().resolve()
    target = project / "AGENTS.md"
    if not args.write:
        print(f"# Would add to {target} (run again with --write):\n")
        print(AGENTS_MD_BLOCK)
        return 0
    if not project.is_dir():
        print(f"no such folder: {project}", file=sys.stderr)
        return 2
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    if "<!-- agentsmind:start -->" in existing:
        print(f"{target} already has the AgentsMind block")
    else:
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
        with target.open("ab") as f:  # append only: the project's own rules stay byte for byte
            f.write((sep + AGENTS_MD_BLOCK).encode("utf-8"))
        print(f"added the AgentsMind block to {target}")
    (project / handoff_mod.CONTEXT_DIR).mkdir(exist_ok=True)
    return 0


def cmd_serve(cfg: Config, args) -> int:
    from .mcp_server import serve

    serve(cfg)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentsmind", description="Bridge between Codex, Claude Code and Antigravity")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("index", help="read new parts of agent histories")
    s.add_argument("--rebuild", action="store_true",
                   help="forget the whole index and read all history again (also repairs a damaged index file)")

    def filters(sp):
        sp.add_argument("--agent", choices=["claude_code", "codex", "antigravity"])
        sp.add_argument("--project")
        sp.add_argument("--since")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--no-refresh", action="store_true")

    s = sub.add_parser("search", help="search all agents' history")
    s.add_argument("query", nargs="+")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--mode", choices=["auto", "lexical", "hybrid"], default="auto")
    filters(s)

    s = sub.add_parser("sessions", help="list recent sessions")
    s.add_argument("--limit", type=int, default=20)
    filters(s)

    s = sub.add_parser("show", help="print turns of a session")
    s.add_argument("session")
    s.add_argument("--turn", type=int)
    s.add_argument("--window", type=int, default=6)

    h = sub.add_parser("handoff", help="hand a task over to another agent")
    hs = h.add_subparsers(dest="action", required=True)
    d = hs.add_parser("draft")
    d.add_argument("session")
    r = hs.add_parser("read")
    r.add_argument("project")
    w = hs.add_parser("write")
    w.add_argument("project")
    w.add_argument("--goal", required=True)
    for flag in ("done", "open", "failed", "next", "file"):
        w.add_argument(f"--{flag}", action="append")
    w.add_argument("--from-agent")
    w.add_argument("--to-agent")
    w.add_argument("--session")

    sub.add_parser("vacuum", help="drop deleted sessions and rewrite the index file without their traces")
    sub.add_parser("serve", help="run the MCP server on stdio")
    sub.add_parser("doctor", help="show detected folders and checks")
    s = sub.add_parser("snippets", help="print MCP config for the three agents")
    s.add_argument("--python")
    s = sub.add_parser("init-project", help="add the AgentsMind block to a project's AGENTS.md")
    s.add_argument("project")
    s.add_argument("--write", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    cfg = Config.from_env()
    fn = {"index": cmd_index, "search": cmd_search, "sessions": cmd_sessions, "show": cmd_show,
          "handoff": cmd_handoff, "serve": cmd_serve, "doctor": cmd_doctor, "snippets": cmd_snippets,
          "init-project": cmd_init_project, "vacuum": cmd_vacuum}[args.cmd]
    try:
        return fn(cfg, args)
    except (handoff_mod.HandoffError, IndexUnavailable, indexer_mod.RebuildError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        log_error(cfg, args.cmd, exc=e)
        if is_damage(e):
            print(f"error: {IndexDamaged(cfg.db_path, e)}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    raise SystemExit(main())
