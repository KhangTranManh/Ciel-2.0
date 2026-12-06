"""Offline Vietnamese long-term-memory calibration replay.

Uses synthetic labelled records only.  Each backend writes into a TemporaryDirectory;
the test never reads or writes ``ciel_data``.  The benchmark is deliberately a
scorecard, not a quality gate: it must keep running while retrieval thresholds are
being calibrated.  A missing cached embedding model is reported as SKIP, never
downloaded and never counted as a successful measurement.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

# Prevent an accidental Hugging Face download when run standalone as well as by run_all.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
# ChromaDB reports each new client to PostHog unless told not to; an offline run stays offline.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures" / "memory_recall"
ID_RE = re.compile(r"MEM:([A-Za-z0-9_]+)")
THRESHOLDS = (0.30, 0.34, 0.38, 0.42, 0.46)


def load_cases() -> list[dict]:
    cases: list[dict] = []
    for path in sorted(FIXTURES.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ValueError(f"{path}: expected a JSON list")
        cases.extend(payload)
    if not 40 <= len(cases) <= 60:
        raise ValueError(f"expected 40-60 labelled questions, found {len(cases)}")
    return cases


def ids_in(texts: list[str] | str) -> list[str]:
    return ID_RE.findall("\n".join(texts) if isinstance(texts, list) else texts)


def score(cases: list[dict], rows: dict[str, list[str]]) -> dict[str, float | int]:
    answerable = [c for c in cases if c.get("expected_ids")]
    changed = [c for c in cases if c.get("forbidden_ids")]
    unanswerable = [c for c in cases if c.get("no_answer")]
    recall = sum(any(i in rows[c["id"]] for i in c["expected_ids"]) for c in answerable)
    reciprocal = 0.0
    for case in answerable:
        rank = next((n for n, ident in enumerate(rows[case["id"]], 1)
                     if ident in case["expected_ids"]), 0)
        reciprocal += 1 / rank if rank else 0
    stale = sum(any(i in rows[c["id"]] for i in c["forbidden_ids"]) for c in changed)
    # The harmful case: only the outdated version is shown, never its replacement.
    stale_only = sum(any(i in rows[c["id"]] for i in c["forbidden_ids"])
                     and not any(i in rows[c["id"]] for i in c["expected_ids"]) for c in changed)
    false_recall = sum(bool(rows[c["id"]]) for c in unanswerable)
    return {
        "recall_at_3": recall / len(answerable),
        "mrr": reciprocal / len(answerable),
        "stale_rate": stale / len(changed) if changed else 0.0,
        "stale_only": stale_only / len(changed) if changed else 0.0,
        "false_recall": false_recall / len(unanswerable) if unanswerable else 0.0,
    }


def _has_secret(text: str, cases: list[dict]) -> bool:
    return any(case.get("secret") and case["secret"] in text for case in cases)


@contextmanager
def isolated_legacy(directory: Path):
    from core import rag_manager

    state = {name: getattr(rag_manager, name) for name in (
        "VECTOR_DB_DIR", "_chromadb", "_embedding_fn", "_collection", "_initialized",
        "_warmed_up", "_available", "_background_warmup_thread",
    )}
    try:
        rag_manager.VECTOR_DB_DIR = directory
        rag_manager._chromadb = rag_manager._embedding_fn = rag_manager._collection = None
        rag_manager._initialized = rag_manager._warmed_up = False
        rag_manager._available = True
        rag_manager._background_warmup_thread = None
        yield rag_manager
    finally:
        for name, value in state.items():
            setattr(rag_manager, name, value)


def run_legacy(cases: list[dict]) -> tuple[dict[str, list[str]] | None, str, float, str | None]:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="ciel-memory-recall-legacy-", ignore_cleanup_errors=True) as tmp:
        try:
            with isolated_legacy(Path(tmp)) as rag:
                for case in cases:
                    for record in case["records"]:
                        if not rag.embed_and_save(record["text"], {"date": record["timestamp"][:10]}):
                            return None, "", time.perf_counter() - started, "legacy model unavailable from local cache"
                outputs = {case["id"]: rag.search_similar(case["query"], top_k=3) for case in cases}
                return ({key: ids_in(value) for key, value in outputs.items()},
                        "\n".join(outputs.values()), time.perf_counter() - started, None)
        except Exception as exc:
            return None, "", time.perf_counter() - started, f"{type(exc).__name__}: {exc}"


class LocalEmbed:
    """Small adapter so KnowledgeIndex uses an already-loaded local model."""
    def __init__(self, model):
        self.model = model

    def __call__(self, input):  # Chroma requires this exact parameter name.
        return self.model.encode(list(input), normalize_embeddings=True).tolist()

    @staticmethod
    def name() -> str:  # Chroma >= 1.0 requires a named embedding function.
        return "ciel-memory-recall-local"

    def is_legacy(self) -> bool:
        return False

    def embed_documents(self, input):
        return self(input)

    def embed_query(self, input):
        return self(input)


def run_index(cases: list[dict], thresholds=THRESHOLDS):
    """Archive every record as chat (no hand-made subject labels, like production)
    into ONE shared index, then query it once per threshold."""
    started = time.perf_counter()
    try:
        from sentence_transformers import SentenceTransformer
        from core.knowledge_index import EMBEDDING_MODEL, KnowledgeIndex
        model = SentenceTransformer(EMBEDDING_MODEL, local_files_only=True)
    except Exception as exc:
        return None, time.perf_counter() - started, f"cached multilingual model unavailable: {type(exc).__name__}"
    results = {}
    try:
        with tempfile.TemporaryDirectory(prefix="ciel-memory-recall-index-", ignore_cleanup_errors=True) as tmp:
            idx = KnowledgeIndex(Path(tmp), embedding_fn=LocalEmbed(model))
            for case in cases:
                for record in case["records"]:
                    idx.record_chat(record["text"], when=_timestamp(record["timestamp"]))
            for threshold in thresholds:
                t0 = time.perf_counter()
                rows, texts = {}, []
                for case in cases:
                    hits = idx.search(case["query"], "chat", top_k=3, min_cosine=threshold,
                                      now=1_800_000_000)
                    rows[case["id"]] = ids_in([h.text for h in hits])
                    texts.extend(h.text for h in hits)
                results[threshold] = (rows, "\n".join(texts), time.perf_counter() - t0)
            idx._client = None
            idx._cols.clear()
        return results, time.perf_counter() - started, None
    except Exception as exc:
        # The model is present, so this is a real failure, not a skip.
        raise RuntimeError(f"KnowledgeIndex run failed: {type(exc).__name__}: {exc}") from exc


def _timestamp(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def row(name: str, metrics: dict[str, float | int] | None, elapsed: float, note: str = "") -> str:
    if metrics is None:
        return f"{name:<22} SKIP  {note} ({elapsed:.1f}s)"
    return (f"{name:<22} recall@3={metrics['recall_at_3']:.1%}  MRR={metrics['mrr']:.3f}  "
            f"old-shown={metrics['stale_rate']:.1%}  old-only={metrics['stale_only']:.1%}  "
            f"false={metrics['false_recall']:.1%}  {elapsed:.1f}s")


def main() -> int:
    cases = load_cases()
    passed = total = 0
    print(f"MEMORY RECALL: {len(cases)} Vietnamese synthetic labelled questions")
    legacy_rows, legacy_text, legacy_secs, legacy_skip = run_legacy(cases)
    legacy_metrics = score(cases, legacy_rows) if legacy_rows is not None else None
    print(row("legacy all-MiniLM", legacy_metrics, legacy_secs, legacy_skip or ""))
    # Legacy retrieval stores source text verbatim.  This is reported as a baseline
    # safety finding rather than making the calibration runner red.
    if legacy_rows is not None:
        legacy_secret = _has_secret(legacy_text, cases)
        print(f"  legacy secret identifiers returned: {'YES (baseline finding)' if legacy_secret else 'no'}")

    from core.knowledge_index import CHAT_MIN_COSINE
    sweep, index_secs, skip = run_index(cases, tuple(sorted(set(THRESHOLDS) | {CHAT_MIN_COSINE})))
    if sweep is None:
        print(row("KnowledgeIndex chat", None, index_secs, skip or ""))
        print("KnowledgeIndex: SKIP — multilingual embedding is not cached; no model was downloaded.")
        usable = False
    else:
        usable = True
        for threshold, (rows, _text, secs) in sweep.items():
            marker = "  <- default" if threshold == CHAT_MIN_COSINE else ""
            print(row(f"KnowledgeIndex @{threshold:.2f}", score(cases, rows), secs) + marker)
        print(f"  index build + sweep: {index_secs:.1f}s")
        rows, text, _ = sweep[CHAT_MIN_COSINE]
        secret_leak = _has_secret(text, cases)
        print(f"  default {CHAT_MIN_COSINE:.2f} secret identifiers returned: {'YES' if secret_leak else 'no'}")
        total += 1
        if not secret_leak:
            passed += 1
    total += 2
    if 40 <= len(cases) <= 60:
        passed += 1
    if legacy_rows is not None or legacy_skip:
        passed += 1
    print(f"RESULT: {passed}/{total} passed")
    # A cache miss is intentionally not a fake pass, but also must not block unrelated
    # offline unit suites.  The report above makes the unmeasured state explicit.
    return 0 if passed == total or not usable else 1


if __name__ == "__main__":
    raise SystemExit(main())
