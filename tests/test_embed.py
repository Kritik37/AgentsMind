"""Hybrid search with a fake local embeddings server (OpenAI-compatible)."""

import hashlib
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentsmind.embed import Embedder, is_loopback
from agentsmind.indexer import Indexer
from agentsmind.search import Filters, Searcher, rrf

DIM = 64
# map synonyms to the same dimension so "видеокарта" ~ "GPU"
SYN = {"gpu": "видеокарта", "видеокарте": "видеокарта", "видеокарту": "видеокарта"}


def fake_vec(text):
    v = [0.0] * DIM
    for w in text.lower().replace(",", " ").replace(".", " ").split():
        w = SYN.get(w, w)
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class Handler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):
        Handler.calls += 1
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        data = [{"index": i, "embedding": fake_vec(t)} for i, t in enumerate(body["input"])]
        out = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_port}/v1/embeddings"
    httpd.shutdown()


def test_remote_hosts_are_refused():
    assert is_loopback("http://localhost:8080/v1/embeddings")
    assert is_loopback("http://127.0.0.1:1/x") and is_loopback("http://[::1]:1/x")
    assert not is_loopback("https://api.example.com/v1/embeddings")
    with pytest.raises(ValueError):
        Embedder("https://api.example.com/v1/embeddings")
    Embedder("https://api.example.com/v1/embeddings", allow_remote=True)  # explicit opt-in


def test_hybrid_search(cfg, store, server):
    emb = Embedder(server, "test")
    Indexer(cfg, store, emb).run()
    assert store.con.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] > 0
    s = Searcher(store, emb)
    res = s.search("ROCm видеокарта", Filters(agent="claude_code"))
    assert res["mode"] == "hybrid" and res["hits"]
    lexical = s.search("ROCm", mode="lexical")
    assert lexical["mode"] == "lexical"


def test_embeddings_server_down_keeps_lexical(cfg, store):
    emb = Embedder("http://127.0.0.1:9/v1/embeddings", timeout=0.5)
    Indexer(cfg, store, emb).run()
    res = Searcher(store, emb).search("xhttp")
    assert res["hits"] and res["mode"] == "lexical"


def test_rrf_prefers_agreement():
    fused = rrf([[(1, 9.0), (2, 8.0), (3, 7.0)], [(3, 0.9), (1, 0.8)]])
    assert [d for d, _ in fused][:2] == [1, 3]
