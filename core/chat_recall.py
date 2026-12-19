"""Archived-chat recall over the multilingual KnowledgeIndex (replaces legacy RAG).

The default memory path: used when ``KNOWLEDGE_INDEX_ENABLED`` is true and
``LEGACY_RAG_ENABLED`` is false. Archiving runs on a daemon thread; recall never raises,
so neither can break a turn. The vector store and embedding model are an optional
stack: when it cannot start, recall is empty and archiving is skipped, reported once by
``core.knowledge_index``. Nothing here reads or writes the legacy collection.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

_LOCK = threading.Lock()
_SHARED: dict = {}
_WARMUP_THREAD = None


@dataclass(frozen=True)
class ArchivedTurn:
    """One exchange to store, plus where it came from.

    ``when`` is when it was originally said (None = now) and ``ident`` a stable identity
    for it. The live path leaves both unset. A migration sets both, so replaying its
    source after a failed or partial run updates the same rows instead of adding copies.
    """
    text: str
    when: float | None = None
    ident: str = ""


def _enabled() -> bool:
    from agent_system import config

    return bool(getattr(config, "KNOWLEDGE_INDEX_ENABLED", False))


def _index(index=None):
    if index is not None:
        return index
    from agent_system import config
    from core.knowledge_index import KnowledgeIndex

    key = str(config.KNOWLEDGE_INDEX_DIR)
    with _LOCK:
        if key not in _SHARED:
            _SHARED[key] = KnowledgeIndex(config.KNOWLEDGE_INDEX_DIR)
        return _SHARED[key]


def archive(
    pairs: list[str | ArchivedTurn],
    *,
    index=None,
    background: bool = True,
    raise_on_error: bool = False,
) -> bool:
    """Store trimmed exchanges, with optional fail-fast writes for synchronous callers."""
    if background and raise_on_error:
        raise ValueError("raise_on_error requires a synchronous archive")
    items = [p for p in (pairs or [])
             if (p.text if isinstance(p, ArchivedTurn) else p or "").strip()]
    if not items:
        return False
    try:
        target = _index(index)
    except Exception:
        if raise_on_error:
            raise
        return False  # this runs on the turn's own thread, so it may not raise either
    if not getattr(target, "available", True):
        return False  # the optional stack failed to start; that was reported once

    def write():
        for item in items:
            try:
                if isinstance(item, ArchivedTurn):
                    target.record_chat(item.text, when=item.when, ident=item.ident or None)
                else:
                    target.record_chat(item)
            except Exception:
                if raise_on_error:
                    raise

    if background:
        threading.Thread(target=write, name="chat-archive", daemon=True).start()
    else:
        write()
    return True


def recall(query: str, *, index=None, top_k: int = 3) -> str:
    """Dated, budgeted recall block for the prompt, or "" when nothing relevant."""
    try:
        from core.knowledge_index import format_for_prompt

        return format_for_prompt(_index(index).search(query or "", "chat", top_k=top_k))
    except Exception:
        return ""


def warmup() -> bool:
    """Start the index's optional stack now instead of inside the first turn.

    Returns False when the index is disabled or the stack is unavailable. A failure is
    latched and was reported once, so no turn repeats it.
    """
    if not _enabled():
        return False
    try:
        return bool(_index().warmup())
    except Exception:
        return False


def start_background_warmup():
    """Start one daemon warmup thread and return it, or None when the index is off."""
    global _WARMUP_THREAD
    if not _enabled():
        return None
    with _LOCK:
        if _WARMUP_THREAD is None:
            _WARMUP_THREAD = threading.Thread(
                target=warmup, daemon=True, name="ciel-knowledge-warmup",
            )
            _WARMUP_THREAD.start()
    return _WARMUP_THREAD
