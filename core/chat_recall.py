"""Archived-chat recall over the multilingual KnowledgeIndex (replaces legacy RAG).

Used only when ``KNOWLEDGE_INDEX_ENABLED`` is true and ``LEGACY_RAG_ENABLED`` is false.
Archiving runs on a daemon thread; recall never raises, so neither can break a turn.
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_SHARED: dict = {}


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


def archive(pairs: list[str], *, index=None, background: bool = True) -> bool:
    """Store trimmed exchanges. Returns True when a write was scheduled/performed."""
    pairs = [p for p in (pairs or []) if p and p.strip()]
    if not pairs:
        return False

    def write():
        target = _index(index)
        for text in pairs:
            try:
                target.record_chat(text)
            except Exception:
                pass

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
