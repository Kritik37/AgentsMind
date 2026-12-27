"""Optional vectors through an OpenAI-compatible /v1/embeddings endpoint.

Off unless AGENTSMIND_EMBED_URL is set. By default only a loopback host is
accepted (llama.cpp, LM Studio, Ollama on this machine), so history text never
leaves the computer by accident.
"""

from __future__ import annotations

import json
import math
import urllib.request
from array import array
from ipaddress import ip_address
from urllib.parse import urlparse

from .store import Store

MAX_CHARS = 2000
BATCH = 32


def is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost",):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class Embedder:
    def __init__(self, url: str, model: str | None = None, allow_remote: bool = False, timeout: float = 60):
        if not allow_remote and not is_loopback(url):
            raise ValueError("embeddings URL must be on this machine (localhost); "
                             "set AGENTSMIND_ALLOW_REMOTE_EMBED=1 to override")
        self.url = url
        self.model = model or "default"
        self.timeout = timeout

    def _request(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
        with opener.open(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read())
        items = sorted(data["data"], key=lambda d: d.get("index", 0))
        return [_normalize(d["embedding"]) for d in items]

    def embed_turns(self, store: Store, ids: list[int], texts: list[str]) -> None:
        for i in range(0, len(ids), BATCH):
            chunk_ids, chunk = ids[i:i + BATCH], [t[:MAX_CHARS] for t in texts[i:i + BATCH]]
            try:
                vecs = self._request(chunk)
            except Exception:  # noqa: BLE001
                return  # the server is down or answers nonsense: lexical search still works
            for tid, vec in zip(chunk_ids, vecs):
                store.con.execute("INSERT OR REPLACE INTO vectors(turn_id, dim, vec) VALUES(?,?,?)",
                                  (tid, len(vec), array("f", vec).tobytes()))

    def search(self, store: Store, query: str, limit: int, min_cosine: float = 0.3) -> list[tuple[int, float]]:
        try:
            q = self._request([query[:MAX_CHARS]])[0]
        except Exception:  # noqa: BLE001 - same as above
            return []
        scored = []
        for tid, dim, blob in store.con.execute("SELECT turn_id, dim, vec FROM vectors"):
            if dim != len(q):
                continue
            v = array("f")
            v.frombytes(blob)
            s = sum(a * b for a, b in zip(q, v))
            if s >= min_cosine:
                scored.append((tid, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:limit]


def _normalize(vec: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / n for x in vec]


def from_config(cfg) -> Embedder | None:
    if not cfg.embed_url:
        return None
    return Embedder(cfg.embed_url, cfg.embed_model, cfg.allow_remote_embed)
