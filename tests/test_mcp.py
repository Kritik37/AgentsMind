"""The MCP server as an agent sees it: a child process speaking JSON-RPC on stdio."""

import json
import os
import subprocess
import sys

import pytest
from fixtures import CC_SESSION


class Client:
    def __init__(self, env):
        self.proc = subprocess.Popen([sys.executable, "-m", "agentsmind", "serve"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read().decode()
        resp = json.loads(line)
        assert resp["id"] == self.next_id
        return resp

    def notify(self, method):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method}) + "\n").encode())
        self.proc.stdin.flush()

    def tool(self, name, **args):
        resp = self.call("tools/call", {"name": name, "arguments": args})
        res = resp["result"]
        return res, json.loads(res["content"][0]["text"]) if not res.get("isError") else res["content"][0]["text"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


@pytest.fixture
def client(cfg):
    c = Client(dict(os.environ))
    yield c
    c.close()


def test_handshake_and_tools(client):
    init = client.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "0"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "agentsmind"
    client.notify("notifications/initialized")
    old = client.call("initialize", {"protocolVersion": "1999-01-01"})
    assert old["result"]["protocolVersion"] == "2025-11-25"
    names = {t["name"] for t in client.call("tools/list")["result"]["tools"]}
    assert names == {"search_history", "list_sessions", "read_session", "handoff_draft", "handoff_write",
                     "handoff_read", "index_status", "refresh_index"}
    assert client.call("ping")["result"] == {}
    assert client.call("no/such")["error"]["code"] == -32601


def test_search_read_and_handoff_round_trip(client, tmp_path):
    client.call("initialize", {"protocolVersion": "2025-06-18"})
    _, found = client.tool("search_history", query="ROCm vulkan")
    hit = found["hits"][0]
    assert hit["agent"] == "claude_code"
    _, ctx = client.tool("read_session", session=hit["session"], around_turn=hit["turn"], window=2)
    assert ctx["turns"]
    _, draft = client.tool("handoff_draft", session=CC_SESSION)
    project = tmp_path / "atlas"
    project.mkdir()
    _, written = client.tool("handoff_write", project_path=str(project), goal=draft["goal"],
                             failed_attempts=draft["failed_attempts_seen"], next_steps=["Замерить скорость"],
                             from_agent="claude_code", to_agent="antigravity")
    assert (project / ".agent-context" / "HANDOFF.md").is_file()
    _, read = client.tool("handoff_read", project_path=str(project))
    assert "Замерить скорость" in read["content"]
    _, status = client.tool("index_status")
    assert set(status["agents"]) == {"claude_code", "codex", "antigravity"}


def test_errors_are_reported_not_fatal(client):
    client.call("initialize", {})
    res, text = client.tool("handoff_write", project_path="relative", goal="x")
    assert res["isError"] and "absolute" in text
    res = client.call("tools/call", {"name": "nope", "arguments": {}})["result"]
    assert res["isError"]
    assert client.call("ping")["result"] == {}  # still alive


def test_official_mcp_client_interop(cfg):
    """Talk to the server with the reference MCP Python SDK, if it is installed."""
    mcp = pytest.importorskip("mcp")
    import anyio
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "agentsmind", "serve"],
                                       env=dict(os.environ))
        async with stdio_client(params) as (read, write):
            async with mcp.ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert "search_history" in {t.name for t in tools.tools}
                result = await session.call_tool("search_history", {"query": "xhttp"})
                assert not getattr(result, "is_error", getattr(result, "isError", False))
                assert json.loads(result.content[0].text)["hits"][0]["agent"] == "codex"

    anyio.run(run)


def test_first_call_indexes_even_right_after_boot(cfg, monkeypatch):
    """time.monotonic() starts near 0 on a freshly booted machine; the first search must still index."""
    from agentsmind import mcp_server
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: 5.0)
    server = mcp_server.Server(cfg)
    assert server.t_search({"query": "xhttp"})["hits"]
