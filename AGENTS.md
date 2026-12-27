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
