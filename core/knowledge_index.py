"""knowledge_index.py — retrieval over the Master's documents and Ciel's own actions.

This is deliberately NOT conversation memory. Recent turns, the session compact,
`facts.json`, `user_model.json`, and `planner.db` already cover those needs. The old
``rag_manager`` collection (raw Human/AI pairs) is left untouched and read-only.

Two separate collections, one multilingual embedding model:

* ``docs``    — chunks of files the Master or Ciel produced (reports, notes, text).
* ``actions`` — short structured records of what Ciel did (email sent, report built,
                event scheduled), each with a timestamp and an optional ``subject_key``.

Information changes continuously, so every result carries *when it was recorded* and a
``stale`` flag; nothing here is ever evidence of current state (see the "Memory never
upgrades old evidence" rule in instructionAI/data_pipeline.md).

* Documents are re-synced by content hash. A changed file replaces ALL its old chunks, so
  stale text cannot survive an edit; a deleted file is removed by ``remove_missing``.
* Actions are append-only history. Records sharing a ``subject_key`` (for example a
  recurring gold-price report) are collapsed to the newest one at query time, so an old
  value cannot outrank a newer one.
* Volatile subjects (market, weather, ...) get a short TTL; older hits are still
  returned but flagged ``stale`` so the caller can say "as of <date>".

Scores are RAW COSINE SIMILARITY in [-1, 1]. The legacy ``1 - distance/2`` transform
mapped cosine 0.30 to 0.65 and made the old threshold far looser than it looked.
The thresholds below are PROVISIONAL until calibrated on a labelled Vietnamese set.

The vector store and embedding model are an optional stack. Its first use starts it
once per process; when it cannot be imported or initialized, every index on that
directory raises ``KnowledgeIndexUnavailable`` until the process restarts, and one
concise warning is printed. Callers already treat recall as best-effort, so a missing
stack costs memory, never the turn, and nothing falls back to the legacy collection.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from core.redact import redact_secrets

EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_DB_DIR = Path(__file__).resolve().parent.parent / "ciel_data" / "knowledge_index"
DOCS_COLLECTION = "ciel_docs_v1"
ACTIONS_COLLECTION = "ciel_actions_v1"
CHAT_COLLECTION = "ciel_chat_v1"

# Provisional retrieval parameters (calibrate before trusting).
MIN_COSINE = 0.38          # raw-cosine floor; smoke set: related 0.42-0.60, unrelated <=0.27
RELATIVE_MARGIN = 0.08     # keep hits within this of the best hit
FETCH_K = 12               # candidates pulled from the vector store
TOP_K = 3                  # hits returned
CHUNK_CHARS = 700
CHUNK_OVERLAP = 100
ACTION_MAX_CHARS = 300
RECALL_BUDGET_TOKENS = 600

# Archived chat (turns trimmed out of the live window). Calibrated on the synthetic
# Vietnamese set in backtest/fixtures/memory_recall (56 questions, 2026-11-19; recall
# 78%, false recall 7%, outdated-only 11%):
# cosine alone cannot separate "never said" from paraphrases (both peak near 0.5), so a
# hit must also share >= CHAT_MIN_SHARED content terms with the query unless its cosine
# is very high. An older hit pulls in its newer near-duplicate, so a changed fact is
# usually shown together with its replacement.
CHAT_MIN_COSINE = 0.30
CHAT_STRONG_COSINE = 0.60
CHAT_MIN_SHARED = 2
CHAT_NEWER_COSINE = 0.50
CHAT_MAX_NEWER = 2
CHAT_MAX_CHARS = 600
CHAT_FETCH_K = 24

# Function words that say nothing about the topic (Vietnamese syllables + a little English).
_STOP_TERMS = frozenset(
    """master ciel là gì của và có không được cho ở đâu nào bao nhiêu thế như vậy hiện bây giờ
    đang đã sẽ thì mà với về trong khi này kia đó các những một cái người ai sao rồi còn dùng
    cần lúc ạ nhé hả bị theo từ ra vào lên xuống tại human the an is are was of to for
    what which who how in on do does""".split()
)
_WORD_RE = re.compile(r"\w+")

# After this many days a record is flagged stale. Volatile subjects age fast.
STALE_DAYS_DEFAULT = 30.0
STALE_DAYS_VOLATILE = 1.0
VOLATILE_PREFIXES = ("market", "price", "gold", "crypto", "stock", "weather", "news")

_SPACE_RE = re.compile(r"[ \t]+")
_PARA_RE = re.compile(r"\n\s*\n")

# One startup per process, however many callers arrive together. Three services share a
# directory, and the embedding function keeps its loaded model in a plain class-level
# dict that is not safe against two first loads at once.
_INIT_LOCK = threading.RLock()
# db dir -> reason. A failed start is latched for the life of the process instead of
# being retried on every turn: each retry is another failed model load inside a live
# request. A restart tries again.
_UNAVAILABLE: dict[str, str] = {}
_ID_BATCH = 512


def _keep_embedding_log(record: logging.LogRecord) -> bool:
    # The model loader announces its fallback before it knows whether it can load
    # anything. Ciel reports startup failure itself with a single warning.
    message = record.getMessage()
    return not any(
        message == f"No sentence-transformers model found with name {name}. Creating a new one with mean pooling."
        for name in (EMBEDDING_MODEL, f"sentence-transformers/{EMBEDDING_MODEL}")
    )


class KnowledgeIndexUnavailable(RuntimeError):
    """The optional vector/embedding stack could not be imported or initialized."""


def _report_unavailable(key: str, exc: Exception) -> KnowledgeIndexUnavailable:
    """Latch a failed startup and print it once. Recall stays empty until restart.

    Only the exception's type is kept. Its message can carry a model-cache path, a URL
    with a token, or store details, and it reaches tool results and the log otherwise.
    """
    first = key not in _UNAVAILABLE
    reason = type(exc).__name__
    _UNAVAILABLE[key] = reason
    if first:
        print(redact_secrets(
            "[Ciel Warning] KnowledgeIndex unavailable — chat recall and action history "
            f"are off until restart ({reason})"
        ))
    return KnowledgeIndexUnavailable(reason)


def stored_ids(collection, idents: list[str]) -> set[str]:
    """Which of ``idents`` the collection already holds."""
    # ChromaDB rejects a lookup that repeats an id, and a caller's list may.
    unique = list(dict.fromkeys(idents))
    found: set[str] = set()
    for start in range(0, len(unique), _ID_BATCH):
        found.update(collection.get(ids=unique[start:start + _ID_BATCH], include=[])["ids"] or [])
    return found


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _age_days(iso: str, now: float | None = None) -> float:
    try:
        then = datetime.fromisoformat(iso).timestamp()
    except Exception:
        return float("inf")
    return max(0.0, ((now if now is not None else time.time()) - then) / 86400.0)


def _is_volatile(subject_key: str) -> bool:
    key = (subject_key or "").strip().lower()
    return bool(key) and key.startswith(VOLATILE_PREFIXES)


def _redact(text: str) -> str:
    """Strip secrets, emails, URLs, and paths before text is embedded or stored."""
    from core.session_compact import SessionCompact

    return SessionCompact._redact(text)


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split on paragraphs, packing up to ``size`` chars; hard-split oversize paragraphs."""
    paragraphs = [_SPACE_RE.sub(" ", p).strip() for p in _PARA_RE.split(text or "")]
    chunks: list[str] = []
    current = ""
    for para in (p for p in paragraphs if p):
        while len(para) > size:
            cut = para.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if current:
                chunks.append(current)
                current = ""
            chunks.append(para[:cut].strip())
            para = para[max(cut - overlap, 1):].strip()
        if current and len(current) + len(para) + 2 > size:
            chunks.append(current)
            tail = current[-overlap:] if overlap else ""
            current = (tail + "\n" + para).strip() if tail else para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current)
    return chunks


@dataclass
class Hit:
    kind: str
    text: str
    cosine: float
    recorded_at: str
    age_days: float
    stale: bool
    source: str = ""
    subject_key: str = ""
    meta: dict = field(default_factory=dict)


class KnowledgeIndex:
    """Lazy ChromaDB wrapper. ``embedding_fn`` can be injected (tests use a fake)."""

    def __init__(self, db_dir: Path | str | None = None, embedding_fn=None):
        self.db_dir = Path(db_dir) if db_dir else DEFAULT_DB_DIR
        self._embedding_fn = embedding_fn
        self._client = None
        self._cols: dict[str, object] = {}

    # ---- setup -------------------------------------------------------------
    @property
    def available(self) -> bool:
        """False once the optional stack failed to start for this directory."""
        return str(self.db_dir) not in _UNAVAILABLE

    def _open(self, name: str):
        """Import and initialize the optional stack for ``name``.

        The embedding function is built first and loads its model in its constructor, so
        a missing package or an uncached model fails here, before any directory is made.
        """
        import chromadb

        if self._embedding_fn is None:
            from chromadb.utils import embedding_functions

            logger = logging.getLogger("sentence_transformers.SentenceTransformer")
            logger.addFilter(_keep_embedding_log)
            try:
                self._embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=EMBEDDING_MODEL
                )
            finally:
                logger.removeFilter(_keep_embedding_log)
        if self._client is None:
            self.db_dir.mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(path=str(self.db_dir))
        return self._client.get_or_create_collection(
            name=name,
            embedding_function=self._embedding_fn,
            metadata={"hnsw:space": "cosine", "embedding_model": EMBEDDING_MODEL},
        )

    def _collection(self, name: str):
        # The latch outranks an already open collection: a warmup probe can fail after
        # the chat collection was cached, and a collection whose model could not embed
        # must not keep answering.
        if str(self.db_dir) in _UNAVAILABLE:
            raise KnowledgeIndexUnavailable(_UNAVAILABLE[str(self.db_dir)])
        if name in self._cols:
            return self._cols[name]
        key = str(self.db_dir)
        with _INIT_LOCK:
            if name not in self._cols:
                if key in _UNAVAILABLE:
                    raise KnowledgeIndexUnavailable(_UNAVAILABLE[key])
                try:
                    self._cols[name] = self._open(name)
                except Exception as exc:
                    raise _report_unavailable(key, exc) from exc
        return self._cols[name]

    def warmup(self) -> bool:
        """Start the stack now and run one embedding. False when it is unavailable."""
        key = str(self.db_dir)
        with _INIT_LOCK:
            if key in _UNAVAILABLE:
                return False
            try:
                self._collection(CHAT_COLLECTION)
                self._embedding_fn(["warmup"])
                return True
            except KnowledgeIndexUnavailable:
                return False
            except Exception as exc:
                _report_unavailable(key, exc)
                return False

    def close(self) -> None:
        """Release the vector store and its file handles; the next use reopens it."""
        client, self._client = self._client, None
        self._cols.clear()
        if client is not None:
            getattr(client, "close", lambda: None)()

    def stored_ids(self, kind: str, idents: list[str]) -> set[str]:
        """Which of ``idents`` are already stored in ``kind``."""
        return stored_ids(self._collection(_collection_name(kind)), idents)

    def count(self, kind: str) -> int:
        return self._collection(_collection_name(kind)).count()

    # ---- documents -----------------------------------------------------------
    def sync_document(self, path: Path | str, *, text: str | None = None) -> str:
        """Index one file. Returns "added", "updated", "unchanged", or "empty".

        A changed file drops every old chunk first, so stale text cannot survive.
        """
        path = Path(path)
        raw = text if text is not None else path.read_text(encoding="utf-8", errors="replace")
        clean = raw  # redacted per chunk below so paragraph structure survives
        digest = hashlib.sha256(clean.encode("utf-8", "replace")).hexdigest()
        col = self._collection(DOCS_COLLECTION)
        key = str(path)
        existing = col.get(where={"path": key}, include=["metadatas"])
        old_hashes = {m.get("content_hash") for m in (existing.get("metadatas") or [])}
        if old_hashes == {digest}:
            return "unchanged"
        if existing["ids"]:
            col.delete(ids=existing["ids"])
        pieces = [c for c in (_redact_keep_lines(p) for p in chunk_text(clean)) if c]
        if not pieces:
            return "empty"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = time.time()
        stamp = _utc_iso(mtime)
        base = hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:16]
        col.add(
            ids=[f"{base}-{i}" for i in range(len(pieces))],
            documents=pieces,
            metadatas=[
                {
                    "path": key,
                    "name": path.name,
                    "chunk": i,
                    "content_hash": digest,
                    "recorded_at": stamp,
                    "indexed_at": _utc_iso(),
                }
                for i in range(len(pieces))
            ],
        )
        return "updated" if existing["ids"] else "added"

    def remove_missing(self, live_paths: set[str]) -> int:
        """Delete chunks whose file is no longer in ``live_paths``. Returns chunks removed."""
        col = self._collection(DOCS_COLLECTION)
        data = col.get(include=["metadatas"])
        stale_ids = [
            i for i, m in zip(data["ids"], data["metadatas"]) if m.get("path") not in live_paths
        ]
        if stale_ids:
            col.delete(ids=stale_ids)
        return len(stale_ids)

    # ---- actions -------------------------------------------------------------
    def record_action(
        self,
        summary: str,
        *,
        action: str,
        subject_key: str = "",
        target: str = "",
        status: str = "ok",
        when: float | None = None,
    ) -> str:
        """Append one action record. ``summary`` is redacted and capped at 300 chars."""
        body = _redact(summary)[:ACTION_MAX_CHARS].strip()
        if not body:
            raise ValueError("action summary is empty")
        stamp = _utc_iso(when)
        ident = hashlib.sha1(f"{stamp}|{action}|{subject_key}|{body}".encode("utf-8", "replace")).hexdigest()[:20]
        self._collection(ACTIONS_COLLECTION).upsert(
            ids=[ident],
            documents=[body],
            metadatas=[
                {
                    "action": action,
                    "subject_key": (subject_key or "").strip().lower(),
                    "target": _redact(target)[:120],
                    "status": status,
                    "recorded_at": stamp,
                }
            ],
        )
        return ident

    # ---- archived chat ---------------------------------------------------------
    def record_chat(self, text: str, *, when: float | None = None, ident: str | None = None) -> str:
        """Append one archived exchange (redacted, capped). Returns its id.

        ``ident`` gives the exchange a stable identity chosen by the caller, so a
        migration that replays its source updates the same row instead of adding a copy.
        """
        body = _redact_keep_lines(text or "")[:CHAT_MAX_CHARS].strip()
        if not body:
            raise ValueError("chat text is empty after redaction")
        stamp = _utc_iso(when)
        ident = ident or hashlib.sha1(f"{stamp}|{body}".encode("utf-8", "replace")).hexdigest()[:20]
        self._collection(CHAT_COLLECTION).upsert(
            ids=[ident], documents=[body], metadatas=[{"recorded_at": stamp, "source": "chat"}]
        )
        return ident

    def _search_chat(self, query: str, top_k: int, min_cosine: float, now: float | None) -> list[Hit]:
        col = self._collection(CHAT_COLLECTION)
        size = col.count()
        if size == 0:
            return []
        res = col.query(
            query_texts=[query], n_results=min(CHAT_FETCH_K, size),
            include=["documents", "distances", "metadatas", "embeddings"],
        )
        query_cos = {i: 1.0 - float(d) for i, d in zip(res["ids"][0], res["distances"][0])}
        q_terms = _content_terms(query)
        kept: list[tuple[Hit, object]] = []
        for ident, doc, dist, meta, emb in zip(
            res["ids"][0], res["documents"][0], res["distances"][0],
            res["metadatas"][0], res["embeddings"][0],
        ):
            cosine = 1.0 - float(dist)
            if cosine < min_cosine:
                break  # results come sorted by distance
            if cosine < CHAT_STRONG_COSINE and len(q_terms & _content_terms(doc)) < CHAT_MIN_SHARED:
                continue
            kept.append((_chat_hit(ident, doc, cosine, meta, now), emb))
            if len(kept) >= top_k:
                break
        hits = [h for h, _ in kept]
        seen = {h.meta["id"] for h in hits}
        for hit, emb in kept:
            if len(hits) - len(kept) >= CHAT_MAX_NEWER:
                break
            newer = self._newer_version(col, hit, emb, query_cos, min_cosine, seen, now)
            if newer is not None:
                hits.append(newer)
                seen.add(newer.meta["id"])
        return hits

    def _newer_version(self, col, hit: Hit, emb, query_cos, min_cosine, seen, now) -> Hit | None:
        """Newest record that is a near-duplicate of ``hit`` and recorded after it.

        Nothing is dropped: the older hit stays, and the caller shows both with dates.
        """
        res = col.query(
            query_embeddings=[list(emb)], n_results=min(6, col.count()),
            include=["documents", "distances", "metadatas"],
        )
        best = None
        for ident, doc, dist, meta in zip(
            res["ids"][0], res["documents"][0], res["distances"][0], res["metadatas"][0]
        ):
            stamp = str(meta.get("recorded_at", ""))
            if ident in seen or 1.0 - float(dist) < CHAT_NEWER_COSINE or stamp <= hit.recorded_at:
                continue
            # It must still be loosely about the question, not just about the old hit.
            if query_cos.get(ident, 0.0) < min_cosine - 0.10:
                continue
            if best is None or stamp > str(best[2].get("recorded_at", "")):
                best = (ident, doc, meta)
        if best is None:
            return None
        ident, doc, meta = best
        newer = _chat_hit(ident, doc, query_cos.get(ident, 0.0), meta, now)
        newer.meta["newer_version_of"] = hit.meta["id"]
        return newer

    # ---- search ----------------------------------------------------------------
    def search(
        self,
        query: str,
        kind: str,
        *,
        top_k: int = TOP_K,
        min_cosine: float = MIN_COSINE,
        margin: float = RELATIVE_MARGIN,
        now: float | None = None,
    ) -> list[Hit]:
        name = _collection_name(kind)
        query = (query or "").strip()
        if kind == "chat":
            if not query:
                return []
            floor = CHAT_MIN_COSINE if min_cosine == MIN_COSINE else min_cosine
            return self._search_chat(query, max(1, int(top_k)), floor, now)
        col = self._collection(name)
        size = col.count()
        if not query or size == 0:
            return []
        res = col.query(
            query_texts=[query],
            n_results=min(FETCH_K, size),
            include=["documents", "distances", "metadatas"],
        )
        hits: list[Hit] = []
        for doc, dist, meta in zip(res["documents"][0], res["distances"][0], res["metadatas"][0]):
            cosine = 1.0 - float(dist)  # chroma cosine distance = 1 - cos
            if cosine < min_cosine:
                continue
            recorded = str(meta.get("recorded_at", ""))
            age = _age_days(recorded, now)
            subject = str(meta.get("subject_key", ""))
            limit = STALE_DAYS_VOLATILE if _is_volatile(subject) else STALE_DAYS_DEFAULT
            hits.append(
                Hit(
                    kind=kind,
                    text=doc,
                    cosine=round(cosine, 4),
                    recorded_at=recorded,
                    age_days=round(age, 2),
                    stale=age > limit,
                    source=str(meta.get("name") or meta.get("action") or ""),
                    subject_key=subject,
                    meta=dict(meta),
                )
            )
        if not hits:
            return []
        if kind == "actions":
            hits = _newest_per_subject(hits)
        hits.sort(key=lambda h: (-h.cosine, h.age_days))
        best = hits[0].cosine
        hits = [h for h in hits if h.cosine >= best - margin]
        return hits[: max(1, int(top_k))]


def _collection_name(kind: str) -> str:
    names = {"docs": DOCS_COLLECTION, "actions": ACTIONS_COLLECTION, "chat": CHAT_COLLECTION}
    if kind not in names:
        raise ValueError("kind must be 'docs', 'actions' or 'chat'")
    return names[kind]


def _content_terms(text: str) -> set[str]:
    """Topic-bearing words plus adjacent-word pairs (Vietnamese meaning lives in pairs)."""
    import unicodedata

    words = _WORD_RE.findall(unicodedata.normalize("NFC", (text or "").lower()))
    terms = {w for w in words if w not in _STOP_TERMS and len(w) > 1}
    terms |= {
        f"{a} {b}" for a, b in zip(words, words[1:]) if a not in _STOP_TERMS and b not in _STOP_TERMS
    }
    return terms


def _chat_hit(ident, doc, cosine, meta, now) -> Hit:
    recorded = str(meta.get("recorded_at", ""))
    age = _age_days(recorded, now)
    return Hit(
        kind="chat", text=doc, cosine=round(float(cosine), 4), recorded_at=recorded,
        age_days=round(age, 2), stale=age > STALE_DAYS_DEFAULT, source="chat",
        meta={**dict(meta), "id": ident},
    )


def _redact_keep_lines(text: str) -> str:
    """Redact per line so paragraph structure survives; drop fully-sensitive lines."""
    out = []
    for line in text.splitlines():
        cleaned = _redact(line)
        if cleaned and cleaned != "[sensitive content omitted]":
            out.append(cleaned)
    return "\n".join(out).strip()


def _newest_per_subject(hits: list[Hit]) -> list[Hit]:
    """Collapse hits sharing a subject_key to the newest, so an old value never outranks it."""
    newest: dict[str, Hit] = {}
    rest: list[Hit] = []
    for h in hits:
        if not h.subject_key:
            rest.append(h)
        elif h.subject_key not in newest or h.recorded_at > newest[h.subject_key].recorded_at:
            newest[h.subject_key] = h
    return rest + list(newest.values())


def format_for_prompt(hits: list[Hit], budget_tokens: int = RECALL_BUDGET_TOKENS) -> str:
    """Render hits as one labelled block that FITS the budget (truncate, never drop all).

    Each line states when it was recorded, and flags stale items, because none of this
    is current evidence.
    """
    from core.user_model import estimate_tokens

    if not hits:
        return ""
    header = "[RECORDED CONTEXT — historical, not current evidence; later date wins]"
    hits = sorted(hits, key=lambda h: h.recorded_at)
    lines = [header]
    used = estimate_tokens(header)
    for h in hits:
        day = h.recorded_at[:10] or "unknown date"
        tag = " (stale)" if h.stale else ""
        src = f" {h.source}" if h.source else ""
        prefix = f"- [{h.kind}{src} · {day}{tag}] "
        room = budget_tokens - used - estimate_tokens(prefix)
        if room <= 20:
            break
        body = h.text.strip()
        while body and estimate_tokens(body) > room:
            body = body[: int(len(body) * 0.8)].rstrip()
        if not body:
            break
        line = prefix + body
        lines.append(line)
        used += estimate_tokens(line)
    return "\n".join(lines) if len(lines) > 1 else ""
