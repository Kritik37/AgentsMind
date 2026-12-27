"""Search over the index: BM25 (FTS5), optional vectors, fused with RRF.

Answers are layered: search returns short hits; read_session returns the
turns around a hit; session_overview returns the outline of one session.
A project filter that cannot be resolved returns nothing (fail closed).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace

from .config import normalize_project
from .model import truncate
from .store import Store

_TOKEN = re.compile(r"[\w\-./]+", re.UNICODE)
_RU_ENDINGS = sorted("""
иями ями ами ов ев ей ий ый ой ая яя ое ее ые ие ых их ым им ом ем ам ям ах ях ую юю
ого его ому ему ыми ими ться тся ешь ишь ете ите ют ут ат ят ет ит ал ил ел ла ли ло
ть ти а я ы и е у ю о ь
""".split(), key=len, reverse=True)
_EN_ENDINGS = ("ing", "ed", "es", "s", "ly")
RRF_K = 60

# Words that carry no topic: question words, pronouns, prepositions, particles,
# auxiliaries. They are dropped from the query unless nothing else is left.
STOP_WORDS = frozenset("""
а без бы был была были было быть в вам вас ваш ваша ваше ваши во вот все всё вся всего всех
где да для до его ее её ей если есть еще ещё же за зачем и из или им их к как какая какие
каким какими каких каков какой какое каком какую когда кого ко которая которое которые который
которых кто ли либо мне меня мной мои мой моя мы на над нам нас наш наша наше наши не него нее
неё нет ни них но ну о об однако он она они оно от по под почему при про с сам свой со так
также там те тем то того тоже той только том тот ту тут ты у уже чего чем через что чтобы чей
чья это этого этой этом эту эти этот я можно нужно надо мы сколько какого какому вообще
a about after all also am an and any are as at be been being but by can could did do does
doing for from had has have how i if in into is it its just me my of on or our so than that
the their them then there these they this those to was we were what when where which who whom
why will with would you your yours should shall may might must not no yes
""".split())

# Turns that are tool traffic rank below conversation and summaries at equal relevance.
KIND_WEIGHT = {"message": 1.0, "summary": 1.0, "artifact": 0.9, "tool_call": 0.7, "tool_result": 0.6}
SUBAGENT_WEIGHT = 0.8  # helper sessions rank below the chat that started them
LATEST_RELEVANCE = 0.6  # the newest turn on a topic must score at least this share of the best one
LATEST_SHARE = 1 / 3  # and come from a session with this share of the main session's turns on it
RARE_WORD_TURNS = 2000  # a word found in more turns than this is never the rare word of a query

# "The last task about X", "latest X": the question is about time, so these words are not the topic.
_LATEST = re.compile(r"\b(?:последн(?:яя|ий|ее|ие|юю|ей|его|ему|ем|их|им|ими)|недавн(?:яя|ий|ее|ие|юю|ей|его|ем|их|о)|"
                     r"latest|newest|most recent|last)\b", re.IGNORECASE)
_WORK = re.compile(r"\b(?:задач(?:а|у|и|е|ей|ам|ах)?|запрос(?:а|ы|ов|е)?|работ(?:а|у|ы|е|ой|али|ал|ала)|"
                   r"с?дела(?:л|ла|ли)|обсужда(?:л|ла|ли)|tasks?|requests?|worked|work|did|done)\b", re.IGNORECASE)


def latest_topic(query: str) -> str | None:
    """The topic of a "what was the latest ..." query without its time and work words; None for other queries."""
    if not _LATEST.search(query):
        return None
    topic = " ".join(_LATEST.sub(" ", query).split())
    without_work = " ".join(_WORK.sub(" ", topic).split())
    for text in (without_work, topic):
        if any(t.lower() not in STOP_WORDS for t in query_terms(text)):
            return text
    return None


def _stem(tok: str) -> str:
    low = tok.lower()
    if re.search(r"[а-яё]", low):
        for end in _RU_ENDINGS:
            if low.endswith(end) and len(low) - len(end) >= 4:
                return low[: -len(end)]
        return low
    for end in _EN_ENDINGS:
        if low.endswith(end) and len(low) - len(end) >= 4:
            return low[: -len(end)]
    return low


def query_terms(query: str) -> list[str]:
    """Topic words of a query: tokens of 2+ chars without stop-words (all tokens if only stop-words)."""
    toks = []
    for tok in _TOKEN.findall(query):
        tok = tok.strip("-./")
        if len(tok) >= 2:
            toks.append(tok)
    content = [t for t in toks if t.lower() not in STOP_WORDS]
    picked = content or toks
    seen, out = set(), []
    for t in picked:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def _term_expr(tok: str) -> str:
    safe = tok.replace('"', '""')
    stem = _stem(tok)
    if stem != tok.lower() and len(stem) >= 3 and re.fullmatch(r"\w+", stem):
        return f'("{safe}" OR {stem}*)'
    return f'"{safe}"'


def build_match(query: str, op: str = "OR") -> str | None:
    """Turn free text into an FTS5 expression: each topic word matches exactly or by stem prefix."""
    parts = [_term_expr(t) for t in query_terms(query)]
    if not parts:
        return None
    return f" {op} ".join(parts)


def _term_keys(terms: list[str]) -> list[str]:
    """Lowercase stems used to check which query words a text contains."""
    keys = []
    for t in terms:
        stem = _stem(t)
        keys.append(stem if len(stem) >= 3 else t.lower())
    return keys


def _is_name(word: str, query: str) -> bool:
    """Looks like a product, tool or file name: a digit, a capital letter inside the query, or Latin in Russian text."""
    if re.search(r"\d", word) or (word != word.lower() and not query.lstrip().startswith(word)):
        return True
    return bool(re.search(r"[a-z]", word) and re.search(r"[а-яё]", query.lower()))


def coverage(text: str, keys: list[str]) -> float:
    if not keys:
        return 0.0
    low = (text or "").lower()
    return sum(1 for k in keys if k in low) / len(keys)


@dataclass
class Filters:
    agent: str | None = None
    project: str | None = None
    since: str | None = None
    kinds: tuple[str, ...] | None = None


def resolve_project(store: Store, project: str | None) -> tuple[list[str] | None, str | None]:
    """Return (project_keys, error). None keys means 'no filter'. [] means nothing matches."""
    if not project:
        return None, None
    key = normalize_project(project)
    if key is None:
        return [], "empty project"
    rows = store.con.execute("SELECT DISTINCT project_key FROM sessions WHERE project_key IS NOT NULL").fetchall()
    keys = [r[0] for r in rows]
    if "/" in key or ":" in key:
        matched = [k for k in keys if k == key or k.startswith(key.rstrip("/") + "/")]
    else:  # bare folder name
        matched = [k for k in keys if k.rsplit("/", 1)[-1] == key]
    if not matched:
        return [], f"project not found in index: {project}"
    return matched, None


class Searcher:
    def __init__(self, store: Store, embedder=None):
        self.store = store
        self.embedder = embedder

    def _where(self, f: Filters, project_keys: list[str] | None) -> tuple[str, list]:
        clauses, args = [], []
        if f.agent:
            clauses.append("s.agent = ?")
            args.append(f.agent)
        if project_keys is not None:
            clauses.append(f"s.project_key IN ({','.join('?' * len(project_keys))})")
            args.extend(project_keys)
        if f.since:
            clauses.append("COALESCE(t.ts, s.updated_at, s.started_at) >= ?")
            args.append(f.since)
        if f.kinds:
            clauses.append(f"t.kind IN ({','.join('?' * len(f.kinds))})")
            args.extend(f.kinds)
        return (" AND " + " AND ".join(clauses)) if clauses else "", args

    def _fts(self, match: str, f: Filters, keys, limit: int) -> list[tuple[int, float]]:
        where, args = self._where(f, keys)
        if not where:
            sql = ("SELECT rowid, -bm25(turns_fts, 1.0, 2.0, 1.5) AS score FROM turns_fts "
                   "WHERE turns_fts MATCH ? ORDER BY score DESC LIMIT ?")
            return [(r[0], r[1]) for r in self.store.con.execute(sql, [match, limit])]
        sql = ("SELECT t.id, -bm25(turns_fts, 1.0, 2.0, 1.5) AS score FROM turns_fts "
               "JOIN turns t ON t.id = turns_fts.rowid JOIN sessions s ON s.key = t.session_key "
               f"WHERE turns_fts MATCH ?{where} ORDER BY score DESC LIMIT ?")
        return [(r[0], r[1]) for r in self.store.con.execute(sql, [match, *args, limit])]

    def _bm25(self, query: str, f: Filters, keys, limit: int) -> list[tuple[int, float]]:
        """Candidates: every topic word together (AND) first, then any of them (OR)."""
        terms = query_terms(query)
        if not terms:
            return []
        if self.store.has_fts:
            try:
                found: dict[int, float] = {}
                if len(terms) > 1:
                    for i, s in self._fts(build_match(query, "AND"), f, keys, limit):
                        found[i] = s
                if len(found) < min(limit, 50):  # enough turns hold every word: OR adds only weaker ones
                    for i, s in self._fts(build_match(query, "OR"), f, keys, limit):
                        found.setdefault(i, s)
                return sorted(found.items(), key=lambda x: x[1], reverse=True)
            except sqlite3.OperationalError:
                pass
        # Fallback without FTS5: LIKE on each word, score = number of words found
        where, args = self._where(f, keys)
        words = _term_keys(terms)[:8]
        score_sql = " + ".join("(instr(lower(t.text), ?) > 0)" for _ in words)
        sql = (f"SELECT t.id, ({score_sql}) AS score FROM turns t JOIN sessions s ON s.key = t.session_key "
               f"WHERE ({score_sql}) > 0{where} ORDER BY score DESC LIMIT ?")
        return [(r[0], float(r[1])) for r in self.store.con.execute(sql, [*words, *words, *args, limit])]

    def _title_matches(self, keys: list[str], f: Filters, project_keys) -> dict[str, float]:
        """session_key -> share of query words found in the session title."""
        if not keys:
            return {}
        clauses, args = ["title IS NOT NULL"], []
        if f.agent:
            clauses.append("agent = ?")
            args.append(f.agent)
        if project_keys is not None:
            clauses.append(f"project_key IN ({','.join('?' * len(project_keys))})")
            args.extend(project_keys)
        out = {}
        for r in self.store.con.execute(f"SELECT key, title FROM sessions WHERE {' AND '.join(clauses)}", args):
            c = coverage(r[1], keys)
            if c > 0:
                out[r[0]] = c
        return out

    def _rerank(self, query: str, lexical: list[tuple[int, float]], f: Filters, project_keys,
                min_relative: float) -> list[tuple[int, float]]:
        """Score = share of query words in the turn + its session title, then BM25 and kind."""
        terms = query_terms(query)
        keys = _term_keys(terms)
        titles = self._title_matches(keys, f, project_keys)
        if not lexical and not titles:
            return []
        best = max((s for _, s in lexical), default=0.0)
        rows = {}
        ids = [i for i, _ in lexical]
        for chunk in range(0, len(ids), 500):
            part = ids[chunk:chunk + 500]
            for r in self.store.con.execute(
                    f"SELECT id, session_key, kind, text, tool, files FROM turns WHERE id IN ({','.join('?' * len(part))})", part):
                rows[r[0]] = r
        scored: list[tuple[int, float]] = []
        seen_sessions = set()
        helpers = {r[0] for r in self.store.con.execute("SELECT key FROM sessions WHERE subagent=1")}
        for i, s in lexical:
            r = rows.get(i)
            if r is None:
                continue
            seen_sessions.add(r[1])
            rel = (s / best) if best > 0 else 0.0
            cov = coverage(" ".join(x for x in (r[3], r[4], r[5]) if x), keys)
            title = titles.get(r[1], 0.0)
            score = (cov + 0.5 * rel) * KIND_WEIGHT.get(r[2], 0.8) + 0.5 * title
            scored.append((i, score * SUBAGENT_WEIGHT if r[1] in helpers else score))
        # Sessions whose title matches but no turn was found: offer their first user message.
        for skey, c in titles.items():
            if skey in seen_sessions or c < 0.5:
                continue
            first = self.store.con.execute(
                "SELECT id FROM turns WHERE session_key=? AND role='user' AND kind='message' ORDER BY seq LIMIT 1",
                (skey,)).fetchone()
            if first:
                scored.append((first[0], c))
        if not scored:
            return []
        scored.sort(key=lambda x: x[1], reverse=True)
        top = scored[0][1]
        return [(i, s) for i, s in scored if top <= 0 or s >= top * min_relative]

    def _rare_name(self, query: str, f: Filters, project_keys) -> tuple[str, str] | None:
        """(word, session that uses it most) when the rarest word of the query is a name."""
        terms = query_terms(query)
        if len(terms) < 2 or not self.store.has_fts or not any(_is_name(t, query) for t in terms):
            return None
        where, args = self._where(f, project_keys)
        join = "JOIN sessions s ON s.key = t.session_key " if where else ""
        sql = ("SELECT session_key, COUNT(*) FROM (SELECT t.session_key FROM turns_fts "
               f"JOIN turns t ON t.id = turns_fts.rowid {join}WHERE turns_fts MATCH ?{where} LIMIT ?) "
               "GROUP BY session_key ORDER BY 2 DESC, 1")
        spread = []
        for term in terms:
            try:
                rows = self.store.con.execute(sql, [_term_expr(term), *args, RARE_WORD_TURNS + 1]).fetchall()
            except sqlite3.OperationalError:
                return None
            if rows:
                common = sum(r[1] for r in rows) > RARE_WORD_TURNS
                spread.append((float("inf") if common else len(rows), term, rows[0][0]))
        spread.sort(key=lambda x: x[0])
        if len(spread) < 2 or spread[0][0] >= spread[1][0] or not _is_name(spread[0][1], query):
            return None
        return spread[0][1], spread[0][2]

    def _add_rare_name_hit(self, query: str, f: Filters, project_keys, hits: list[dict], ids: list[int],
                           limit: int) -> None:
        """Everyday words can push out every turn about the one rare name in a query (a product, a tool).
        When no hit shows that name in the session that uses it most, the last place goes to its best turn."""
        if limit < 2 or not hits:
            return
        found = self._rare_name(query, f, project_keys)
        if found is None:
            return
        word, session = found
        key = _term_keys([word])
        for r in self.store.con.execute(
                f"SELECT session_key, text, tool, files FROM turns WHERE id IN ({','.join('?' * len(ids))})", ids):
            if r[0] == session and coverage(" ".join(x for x in r[1:] if x), key):
                return
        for turn_id, score in self._rerank(word, self._bm25(word, f, project_keys, 200), f, project_keys, 0.0):
            hit = self._hit(turn_id, score, word)
            if hit and hit["session"] == session:
                del hits[limit - 1:]
                hit["score"] = min(hit["score"], hits[-1]["score"])  # keep scores in list order
                hits.append(hit)
                return

    def _latest_turn(self, topic: str, f: Filters, project_keys) -> int | None:
        """Newest message that is really about the topic: it holds every topic word and scores close to
        the best one. Sessions that only mention the topic hold far fewer such messages and are skipped."""
        if f.kinds or not self.store.has_fts:
            return None
        found = self._bm25(topic, replace(f, kinds=("message", "summary")), project_keys, 400)
        best = max((s for _, s in found), default=0.0)
        ids = [i for i, s in found if s >= best * LATEST_RELEVANCE]
        keys = _term_keys(query_terms(topic))
        by_session: dict[str, list[tuple[str, int]]] = {}
        for r in self.store.con.execute(
                "SELECT t.id, t.session_key, t.ts, t.text FROM turns t JOIN sessions s ON s.key = t.session_key "
                f"WHERE t.ts IS NOT NULL AND s.subagent = 0 AND t.id IN ({','.join('?' * len(ids))})", ids):
            if coverage(r[3], keys) == 1:
                by_session.setdefault(r[1], []).append((r[2], r[0]))
        if not by_session:
            return None
        most = max(len(v) for v in by_session.values())
        return max(x for v in by_session.values() if len(v) >= most * LATEST_SHARE for x in v)[1]

    def _hit(self, turn_id: int, score: float, query: str) -> dict | None:
        row = self.store.con.execute(
            "SELECT t.*, s.agent, s.session_id, s.project, s.title, s.subagent FROM turns t "
            "JOIN sessions s ON s.key=t.session_key WHERE t.id=?", (turn_id,)).fetchone()
        if row is None:
            return None
        hit = {
            "session": row["session_key"], "agent": row["agent"], "project": row["project"],
            "title": truncate(row["title"] or "", 80) or None, "turn": row["seq"],
            "role": row["role"], "kind": row["kind"], "ts": row["ts"],
            "snippet": _snippet(row["text"], query), "score": round(score, 4),
        }
        if row["subagent"]:
            hit["subagent"] = True
        return hit

    def search(self, query: str, f: Filters | None = None, limit: int = 8, per_session: int = 2,
               min_relative: float = 0.35, mode: str = "auto") -> dict:
        f = f or Filters()
        keys, err = resolve_project(self.store, f.project)
        if keys == []:
            return {"query": query, "hits": [], "note": err}
        pool = max(limit * 25, 200)
        topic = latest_topic(query)
        words = topic or query
        lexical = self._rerank(words, self._bm25(words, f, keys, pool), f, keys, min_relative)
        ranked: list[tuple[int, float]] = lexical
        used = "lexical"
        if mode in ("auto", "hybrid") and self.embedder is not None and self.store.con.execute(
                "SELECT 1 FROM vectors LIMIT 1").fetchone():
            where, args = self._where(f, keys)
            allowed = {r[0] for r in self.store.con.execute(
                f"SELECT t.id FROM turns t JOIN sessions s ON s.key=t.session_key WHERE 1=1{where}", args)}
            dense = [(i, s) for i, s in self.embedder.search(self.store, query, pool) if i in allowed]
            if dense:
                ranked = rrf([lexical, dense])
                used = "hybrid"
        latest = self._latest_turn(topic, f, keys) if topic else None
        if latest is not None:  # the newest turn on the topic goes first, the rest keep their order
            ranked = [(latest, ranked[0][1] if ranked else 1.0), *(x for x in ranked if x[0] != latest)]
        hits, ids, per = [], [], {}
        for turn_id, score in ranked:
            hit = self._hit(turn_id, score, words)
            if hit is None:
                continue
            n = per.get(hit["session"], 0)
            if n >= per_session:
                continue
            per[hit["session"]] = n + 1
            hits.append(hit)
            ids.append(turn_id)
            if len(hits) >= limit:
                break
        self._add_rare_name_hit(words, f, keys, hits, ids, limit)
        out = {"query": query, "mode": used, "hits": hits}
        if not hits:
            out["note"] = "no results above the relevance threshold"
        return out

    def read_session(self, ref: str, around: int | None = None, window: int = 6,
                     max_chars: int = 1500) -> dict:
        row = self.store.resolve_session(ref)
        if row is None:
            return {"error": f"session not found: {ref}"}
        if around is None:
            start, end = 0, window * 2
        else:
            start, end = max(0, around - window), around + window
        turns = [{"turn": t["seq"], "role": t["role"], "kind": t["kind"], "ts": t["ts"],
                  "tool": t["tool"], "is_error": bool(t["is_error"]),
                  "text": truncate(t["text"], max_chars)}
                 for t in self.store.turns(row["key"], start, end)]
        return {"session": row["key"], "agent": row["agent"], "project": row["project"],
                "title": row["title"], "turn_count": row["turn_count"], "turns": turns}

    def list_sessions(self, f: Filters | None = None, limit: int = 20) -> dict:
        f = f or Filters()
        keys, err = resolve_project(self.store, f.project)
        if keys == []:
            return {"sessions": [], "note": err}
        clauses, args = [], []
        if f.agent:
            clauses.append("agent=?")
            args.append(f.agent)
        if keys is not None:
            clauses.append(f"project_key IN ({','.join('?' * len(keys))})")
            args.extend(keys)
        if f.since:
            clauses.append("COALESCE(updated_at, started_at) >= ?")
            args.append(f.since)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.store.con.execute(
            f"SELECT * FROM sessions {where} ORDER BY COALESCE(updated_at, started_at) DESC LIMIT ?",
            [*args, limit]).fetchall()
        sessions = []
        for r in rows:
            first = self.store.con.execute(
                "SELECT text FROM turns WHERE session_key=? AND role='user' AND kind='message' ORDER BY seq LIMIT 1",
                (r["key"],)).fetchone()
            sessions.append({"session": r["key"], "agent": r["agent"], "project": r["project"],
                             "title": r["title"] or (truncate(first[0], 100) if first else None),
                             "started_at": r["started_at"], "updated_at": r["updated_at"],
                             "turns": r["turn_count"]})
            if r["subagent"]:
                sessions[-1]["subagent"] = True
        return {"sessions": sessions}


def rrf(lists: list[list[tuple[int, float]]], k: int = RRF_K) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for lst in lists:
        for rank, (doc, _) in enumerate(lst):
            scores[doc] = scores.get(doc, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


def _snippet(text: str, query: str, width: int = 240) -> str:
    low = text.lower()
    pos = -1
    for tok in query_terms(query) or _TOKEN.findall(query):
        stem = _stem(tok)
        pos = low.find(stem[: max(3, len(stem))])
        if pos >= 0:
            break
    if pos < 0:
        return truncate(" ".join(text.split()), width)
    start = max(0, pos - width // 3)
    chunk = " ".join(text[start: start + width].split())
    return ("…" if start > 0 else "") + chunk + ("…" if start + width < len(text) else "")
