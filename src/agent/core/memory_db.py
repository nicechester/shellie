from __future__ import annotations

import array
import heapq
import itertools
import logging
import math
import operator
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from src.agent.config import MEMORY_DB_FILE, settings

_LOGGER = logging.getLogger("shellie.memory")

# Dated memory files: memory/YYYY-MM-DD.md (core MEMORY.md never matches).
_DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_BULLET_RE = re.compile(r"^-\s+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)

# Candidates taken from each ranker before reciprocal rank fusion.
_CANDIDATES = 50
# Standard RRF damping constant.
_RRF_K = 60
# Timeout for one call to the embeddings API (seconds).
_LOCAL_TIMEOUT_SEC = 30

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS entries("
    " id INTEGER PRIMARY KEY, day TEXT NOT NULL, text TEXT NOT NULL,"
    " created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'tool',"
    " embedding BLOB, embedding_model TEXT,"
    " UNIQUE(day, text))",
    "CREATE INDEX IF NOT EXISTS entries_day ON entries(day)",
)

_FTS_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5("
    " text, content='entries', content_rowid='id', tokenize='unicode61 remove_diacritics 2')",
    "CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN"
    " INSERT INTO entries_fts(rowid, text) VALUES (new.id, new.text);"
    " END",
    "CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN"
    " INSERT INTO entries_fts(entries_fts, rowid, text) VALUES ('delete', old.id, old.text);"
    " END",
    "CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE OF text ON entries BEGIN"
    " INSERT INTO entries_fts(entries_fts, rowid, text) VALUES ('delete', old.id, old.text);"
    " INSERT INTO entries_fts(rowid, text) VALUES (new.id, new.text);"
    " END",
)

# Cached probe result: a property of the Python build, not a user setting.
_FTS5: Optional[bool] = None
# Only one backfill loop at a time (startup thread and rollover may overlap).
_backfill_lock = threading.Lock()


def fts5_available() -> bool:
    """True when this sqlite3 build has the FTS5 extension. Probed once."""
    global _FTS5
    if _FTS5 is None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
            _FTS5 = True
        except sqlite3.Error:
            _FTS5 = False
        finally:
            conn.close()
    return _FTS5


def _connect() -> sqlite3.Connection:
    """Open the memory database (per call, caller closes) and ensure the schema.
    Schema statements are idempotent, so this is cheap to repeat."""
    existed = os.path.exists(MEMORY_DB_FILE)
    conn = sqlite3.connect(MEMORY_DB_FILE, timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        for stmt in _SCHEMA:
            conn.execute(stmt)
        if fts5_available():
            for stmt in _FTS_SCHEMA:
                conn.execute(stmt)
        conn.commit()
    except Exception:
        conn.close()
        raise
    if not existed:
        try:
            os.chmod(MEMORY_DB_FILE, 0o600)
        except OSError:
            pass
    return conn


def _strip_bullet(line: str) -> str:
    return " ".join(_BULLET_RE.sub("", line.strip(), count=1).split())


def _terms(query: str) -> List[str]:
    seen: List[str] = []
    for word in _WORD_RE.findall(query.lower()):
        if word not in seen:
            seen.append(word)
    return seen


def _insert(conn: sqlite3.Connection, day: str, text: str, source: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO entries(day, text, created_at, source) VALUES (?, ?, ?, ?)",
        (day, text, time.strftime("%Y-%m-%dT%H:%M:%S"), source),
    )


def add_entry(day: str, text: str, source: str = "tool") -> bool:
    """Store one dated entry. Identical (day, text) pairs are ignored.
    The embedding is left NULL here; backfill_all() fills it later, so a
    failed embedding call never affects the write."""
    normalized = " ".join(text.split())
    if not normalized:
        return False
    conn = _connect()
    try:
        _insert(conn, day, normalized, source)
        conn.commit()
        return True
    finally:
        conn.close()


def insert_auto_entry(conn: sqlite3.Connection, day: str, text: str) -> Optional[int]:
    """Insert one fact-extraction event on the caller's connection (no commit).
    Returns the new row id, or None when (day, text) already exists."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO entries(day, text, created_at, source) VALUES (?, ?, ?, ?)",
        (day, text, time.strftime("%Y-%m-%dT%H:%M:%S"), "auto"),
    )
    return cur.lastrowid if cur.rowcount else None


def update_entry(conn: sqlite3.Connection, rid: int, text: str) -> None:
    """Replace one entry's text on the caller's connection (no commit). The
    embedding is cleared so backfill_all() re-embeds the new text; the
    entries_au trigger keeps the FTS index in step."""
    conn.execute(
        "UPDATE entries SET text = ?, embedding = NULL, embedding_model = NULL WHERE id = ?",
        (text, rid),
    )


def delete_entry(conn: sqlite3.Connection, rid: int) -> None:
    """Delete one entry on the caller's connection (no commit)."""
    conn.execute("DELETE FROM entries WHERE id = ?", (rid,))


def list_entries(conn: sqlite3.Connection, source: str) -> List[Tuple[int, str, str]]:
    """(id, day, text) rows with the given source, newest first."""
    return conn.execute(
        "SELECT id, day, text FROM entries WHERE source = ? ORDER BY day DESC, id DESC",
        (source,),
    ).fetchall()


def _archive_path(memory_dir: str, day: str) -> str:
    archive_dir = os.path.join(memory_dir, "archive")
    os.makedirs(archive_dir, exist_ok=True)
    candidate = os.path.join(archive_dir, "{}.md".format(day))
    n = 2
    while os.path.exists(candidate):  # never overwrite an existing archive
        candidate = os.path.join(archive_dir, "{}-{}.md".format(day, n))
        n += 1
    return candidate


def ingest_day_file(memory_dir: str, day: str) -> int:
    """Import memory/<day>.md into the database in one transaction, then move
    the file to memory/archive/. Re-running after a crash is safe because
    (day, text) is unique. Nothing is deleted. Returns entries imported."""
    path = os.path.join(memory_dir, "{}.md".format(day))
    if not os.path.isfile(path):
        return 0
    with open(path, "r", encoding="utf-8") as f:
        texts = [t for t in (_strip_bullet(line) for line in f) if t]
    conn = _connect()
    try:
        for text in texts:
            _insert(conn, day, text, "import")
        conn.commit()
    finally:
        conn.close()
    os.replace(path, _archive_path(memory_dir, day))
    return len(texts)


def import_legacy(memory_dir: str, today: str) -> int:
    """Ingest every finished dated file (all memory/YYYY-MM-DD.md except today's).
    This is both the one-time migration and the day-rollover step."""
    if not os.path.isdir(memory_dir):
        return 0
    total = 0
    for name in sorted(os.listdir(memory_dir)):
        match = _DAY_FILE_RE.match(name)
        if match and match.group(1) != today:
            total += ingest_day_file(memory_dir, match.group(1))
    return total


def _fts_query(query: str) -> str:
    # Quoted tokens joined with OR: user text can never be an FTS syntax error.
    return " OR ".join('"{}"'.format(t) for t in _WORD_RE.findall(query))


def _fts_hits(conn: sqlite3.Connection, query: str) -> List[Tuple[int, str, str]]:
    match = _fts_query(query)
    if not match:
        return []
    rows = conn.execute(
        "SELECT e.id, e.day, e.text FROM entries_fts "
        "JOIN entries e ON e.id = entries_fts.rowid "
        "WHERE entries_fts MATCH ? ORDER BY bm25(entries_fts) LIMIT ?",
        (match, _CANDIDATES),
    ).fetchall()
    return [(rid, day, text) for rid, day, text in rows]


def pack_vec(vec: List[float]) -> bytes:
    return array.array("f", vec).tobytes()


def unpack_vec(blob: bytes) -> array.array:
    vec = array.array("f")
    vec.frombytes(blob)
    return vec


def cosine(a: Any, b: Any) -> float:
    """Cosine similarity in pure Python (no numpy)."""
    dot = sum(map(operator.mul, a, b))
    norm = math.sqrt(sum(map(operator.mul, a, a)) * sum(map(operator.mul, b, b)))
    return dot / norm if norm else 0.0


def _vector_hits(conn: sqlite3.Connection, qvec: List[float], model: str) -> List[int]:
    """Top candidates by cosine over rows embedded with the current model.
    Rows are streamed from the cursor, so memory stays flat with large stores."""
    cur = conn.execute(
        "SELECT id, embedding FROM entries WHERE embedding_model = ? AND embedding IS NOT NULL",
        (model,),
    )
    scored = ((cosine(qvec, unpack_vec(blob)), rid) for rid, blob in cur)
    return [rid for _score, rid in heapq.nlargest(_CANDIDATES, scored)]


def rrf(rank_lists: List[List[int]], k: int = _RRF_K) -> List[Tuple[int, float]]:
    """Reciprocal rank fusion over several ranked id lists, best first."""
    scores: Dict[int, float] = {}
    for ranking in rank_lists:
        for rank, rid in enumerate(ranking):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def search(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Ranked search over the database: FTS5/bm25, fused with vector similarity
    when MEMORY_EMBEDDINGS is on and the query embeds successfully."""
    if not query.strip():
        return []
    rankings: List[List[int]] = []
    rows: Dict[int, Tuple[str, str]] = {}
    conn = _connect()
    try:
        if fts5_available():
            fts = _fts_hits(conn, query)
            rankings.append([rid for rid, _day, _text in fts])
            rows.update({rid: (day, text) for rid, day, text in fts})
        tag = embedding_tag() if settings.get("MEMORY_EMBEDDINGS") else None
        if tag is not None:
            qvec = embed_text(query, "RETRIEVAL_QUERY")
            if qvec is not None:
                rankings.append(_vector_hits(conn, qvec, tag))
        fused = rrf(rankings)[:limit]
        results: List[Dict[str, Any]] = []
        for rid, score in fused:
            if rid not in rows:
                row = conn.execute("SELECT day, text FROM entries WHERE id = ?", (rid,)).fetchone()
                if row is None:
                    continue
                rows[rid] = (row[0], row[1])
            day, text = rows[rid]
            results.append({"day": day, "text": text, "score": score})
        return results
    finally:
        conn.close()


def _file_hits(path: str, day: str, terms: List[str]) -> List[Dict[str, Any]]:
    """Lexical matches in one Markdown file, most matching terms first."""
    if not terms or not os.path.isfile(path):
        return []
    hits: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            text = _strip_bullet(line)
            if not text:
                continue
            lowered = text.lower()
            count = sum(1 for t in terms if t in lowered)
            if count:
                hits.append({"day": day, "text": text, "score": float(count)})
    hits.sort(key=lambda h: -h["score"])
    return hits


def grep_fallback(query: str, limit: int, memory_dir: str) -> List[Dict[str, Any]]:
    """Keyword scan over archived files and dated files in memory_dir (today included).
    Used when FTS5 is unavailable or the database query fails."""
    terms = _terms(query)
    if not terms:
        return []
    files: List[Tuple[str, str]] = []
    for base in (os.path.join(memory_dir, "archive"), memory_dir):
        if not os.path.isdir(base):
            continue
        for name in os.listdir(base):
            match = _DAY_FILE_RE.match(name)
            if match:
                files.append((match.group(1), os.path.join(base, name)))
    hits: List[Dict[str, Any]] = []
    for day, path in files:
        hits.extend(_file_hits(path, day, terms))
    hits.sort(key=lambda h: h["day"], reverse=True)  # newest first on ties
    hits.sort(key=lambda h: -h["score"])
    return _dedupe(hits, limit)


def _dedupe(hits: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for hit in hits:
        if hit["text"] in seen:
            continue
        seen.add(hit["text"])
        out.append(hit)
        if len(out) >= limit:
            break
    return out


def recall(query: str, limit: int, memory_dir: str, today: str) -> List[Dict[str, Any]]:
    """Ranked recall for the recall_memory tool. Today's file is scanned by
    keyword (it is not in the database until rollover) and placed first."""
    if not fts5_available():
        return grep_fallback(query, limit, memory_dir)
    try:
        db_hits = search(query, limit)
    except sqlite3.Error:
        _LOGGER.warning("Memory database search failed, falling back to grep", exc_info=True)
        return grep_fallback(query, limit, memory_dir)
    today_hits = _file_hits(os.path.join(memory_dir, "{}.md".format(today)), today, _terms(query))
    return _dedupe(today_hits + db_hits, limit)


def export_markdown(dest_dir: str) -> int:
    """Write every database entry back to dest_dir/YYYY-MM-DD.md, one file per day.
    Streams rows grouped by day. Returns the number of entries written."""
    os.makedirs(dest_dir, exist_ok=True)
    count = 0
    conn = _connect()
    try:
        cur = conn.execute("SELECT day, text FROM entries ORDER BY day, id")
        for day, rows in itertools.groupby(cur, key=lambda r: r[0]):
            with open(os.path.join(dest_dir, "{}.md".format(day)), "w", encoding="utf-8") as f:
                for _day, text in rows:
                    f.write("- {}\n".format(text))
                    count += 1
    finally:
        conn.close()
    return count


def embedding_tag() -> str:
    """Identifies the provider and model that produced a vector: 'gemini:<model>'
    or 'openai:<model>', both using MEMORY_EMBEDDING_MODEL. Stored per row, so a
    change of either setting marks older vectors for re-embedding."""
    provider = settings.get("MEMORY_EMBEDDING_PROVIDER")
    if provider not in ("gemini", "openai"):
        provider = "gemini"
    return "{}:{}".format(provider, settings.get("MEMORY_EMBEDDING_MODEL"))


def _embed_openai(text: str) -> Optional[List[float]]:
    """Call an OpenAI-compatible POST {url}/embeddings with the memory text only.
    The optional API key goes in the Authorization header and is never logged.
    One attempt per call. Returns None on any failure, logged without text or key."""
    from src.agent.utils.http import http_post_h  # same helper as the chat client
    from src.agent.version import __version__

    base = settings.get("MEMORY_EMBEDDING_URL")
    key = settings.get("MEMORY_EMBEDDING_API_KEY")
    model = settings.get("MEMORY_EMBEDDING_MODEL")
    headers = {"User-Agent": "Shellie/" + __version__}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        res, status, _hdrs = http_post_h(
            base + "/embeddings", {"input": text, "model": model},
            headers=headers, timeout=_LOCAL_TIMEOUT_SEC,
        )
    except Exception as exc:
        _LOGGER.warning("Embedding API call failed (%s), will retry later", exc.__class__.__name__)
        return None
    if status != 200:
        _LOGGER.warning("Embedding API unavailable (status=%s), will retry later", status)
        return None
    try:
        return [float(v) for v in res["data"][0]["embedding"]]
    except (KeyError, IndexError, TypeError, ValueError):
        _LOGGER.warning("Embedding API response malformed")
        return None


def embed_text(text: str, task: str) -> Optional[List[float]]:
    """Embed text with the provider selected by MEMORY_EMBEDDING_PROVIDER. Returns
    None on any failure (logged without the text or the key). Gemini retries
    follow core/gemini.py; the openai provider gets one attempt per call."""
    if settings.get("MEMORY_EMBEDDING_PROVIDER") == "openai":
        return _embed_openai(text)
    from src.agent.core import gemini  # lazy: gemini imports this package's memory module

    model = settings.get("MEMORY_EMBEDDING_MODEL")
    key = settings.get("GEMINI_API_KEY")
    timeout = settings.get("GEMINI_TIMEOUT_SEC")
    delay = settings.get("GEMINI_FALLBACK_DELAY_SEC")
    payload = {"model": "models/{}".format(model), "content": {"parts": [{"text": text}]}, "taskType": task}
    try:
        attempt = gemini.attempt_embed(model, payload, key, timeout, delay)
    except Exception as exc:
        _LOGGER.warning("Memory embedding failed (%s)", exc.__class__.__name__)
        return None
    if not attempt.ok:
        _LOGGER.warning("Memory embedding unavailable (model=%s), will retry later", model)
        return None
    try:
        return [float(v) for v in attempt.response["embedding"]["values"]]
    except (KeyError, TypeError, ValueError):
        _LOGGER.warning("Memory embedding response malformed (model=%s)", model)
        return None


def backfill_embeddings(max_rows: int, tag: str) -> int:
    """Embed up to max_rows entries that have no vector for this provider/model tag.
    Stops at the first failed call, so a rate limit ends the batch early.
    Returns the number of rows embedded."""
    conn = _connect()
    try:
        pending = conn.execute(
            "SELECT id, text FROM entries WHERE embedding IS NULL OR embedding_model IS NOT ? LIMIT ?",
            (tag, max_rows),
        ).fetchall()
        done = 0
        for rid, text in pending:
            vec = embed_text(text, "RETRIEVAL_DOCUMENT")
            if vec is None:
                break
            conn.execute(
                "UPDATE entries SET embedding = ?, embedding_model = ? WHERE id = ?",
                (pack_vec(vec), tag, rid),
            )
            conn.commit()
            done += 1
        return done
    finally:
        conn.close()


def backfill_all(batch: int = 50) -> int:
    """Run backfill batches until nothing is left or a call fails. No-op when
    MEMORY_EMBEDDINGS is off. Safe to call from a daemon thread."""
    if not settings.get("MEMORY_EMBEDDINGS"):
        return 0
    if not _backfill_lock.acquire(blocking=False):
        return 0
    total = 0
    try:
        tag = embedding_tag()
        while True:
            done = backfill_embeddings(batch, tag)
            total += done
            if done < batch:
                break
    finally:
        _backfill_lock.release()
    return total
