"""Copy the legacy chat archive into the KnowledgeIndex. One-off migration.

Chat recall moved to the KnowledgeIndex, so exchanges already stored in the legacy
collection (``ciel_data/vector_memory/``) are no longer found: nothing reads that
collection any more. This moves its paired user/assistant exchanges into the index's
chat collection.

Safe by default:
  - Dry run unless ``--apply`` is given: it reports counts and writes nothing.
  - The legacy directory is never opened in place. It is copied to a temporary directory
    and read from there, so no lock file, journal, or schema migration can touch it.
  - Every source pair keeps a stable identity, so a rerun adds nothing and a run that
    stopped part-way resumes without duplicates or gaps.
  - Only rows with those identities are written. Existing index data and the legacy
    collection are never modified or deleted.
  - It reports counts only: no archived text and no secrets.

Usage, from the project root. A dry run may run while Ciel is up; ``--apply`` needs Ciel
stopped, because one process at a time may write an index directory.

    python scripts/backfill_knowledge_index.py                   # dry run
    python scripts/backfill_knowledge_index.py --dry-run          # the same, explicit
    python scripts/backfill_knowledge_index.py --apply            # write
    python scripts/backfill_knowledge_index.py --legacy-dir DIR --index-dir DIR --apply

Both directories default to the ones Ciel itself uses, including the
``KNOWLEDGE_INDEX_DIR`` override from ``.env``.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

if sys.platform == "win32":
    # Store paths and error messages can carry characters a cp1252 console cannot encode.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import chat_recall, rag_manager
from core.chat_recall import ArchivedTurn
from core.knowledge_index import CHAT_COLLECTION, KnowledgeIndex, stored_ids
from core.redact import redact_secrets

BATCH_SIZE = 64
REMOVE_ATTEMPTS = 6  # 0.1 + 0.2 + ... + 0.5 seconds of patience with a file still held open
IDENT_PREFIX = "lg-"  # live rows are bare hex, so a migrated row can never collide with one
WARNING = "[backfill_knowledge_index]"

# The legacy writer (CielCore._archive_to_rag) stores one exchange per record as
# "Human: <message> | Ai: <reply>". The reply starts at the FIRST " | Ai: ", because a
# message can itself contain " | " (a markdown table).
_PAIR_RE = re.compile(r"\AHuman: .+? \| Ai: .+", re.DOTALL)
_MESSAGE_RE = re.compile(r"\A(?:Human|Ai): ", re.DOTALL)
_ID_TIME_RE = re.compile(r"\Amem_(\d{8}_\d{6}_\d{6})\Z")  # the writer's archive time


@dataclass(frozen=True)
class LegacyPair:
    source_id: str        # the legacy record's id
    ident: str            # the same pair's identity in the index
    text: str             # as the legacy writer stored it
    when: float | None    # when it was archived; None when the record carries no time


@dataclass
class Counts:
    records: int = 0    # every record in the legacy collection
    paired: int = 0     # ...that is a user/assistant exchange: the ones that migrate
    unpaired: int = 0   # ...that is a lone user or assistant message (excluded)
    unrelated: int = 0  # ...that is anything else, such as a daily summary (excluded)
    undated: int = 0    # paired records with no readable time; stored as of now
    already: int = 0    # paired records already present in the index
    archived: int = 0   # written this run and read back
    remaining: int = 0  # paired records not confirmed in the index when the run ended
    error: str = ""     # what stopped the run, if something did


def pair_ident(source_id: str, text: str) -> str:
    """A source pair's stable identity, taken from its legacy record alone.

    It is hashed before any redaction, so a secret known in one environment and not
    another cannot turn the same pair into two rows across runs.
    """
    digest = hashlib.sha1(f"{source_id}|{text}".encode("utf-8", "replace")).hexdigest()[:20]
    return f"{IDENT_PREFIX}{digest}"


def _archived_at(source_id: str, meta: dict | None) -> float | None:
    """When the record was archived: its timestamp, else the time encoded in its id."""
    try:
        return datetime.fromisoformat(str((meta or {}).get("timestamp") or "")).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    found = _ID_TIME_RE.match(source_id or "")
    if found:
        try:
            return datetime.strptime(found.group(1), "%Y%m%d_%H%M%S_%f").timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


@contextmanager
def _read_only(db_dir: Path):
    """Open a throwaway copy of ``db_dir``; the directory itself is only ever read.

    ChromaDB opens a store read-write, which can leave a lock file behind or migrate an
    older schema. On a copy none of that can reach the original, and because nothing is
    embedded here, no embedding model is loaded.
    """
    work = Path(tempfile.mkdtemp(prefix="ciel_backfill_"))
    client = None
    try:
        shutil.copytree(db_dir, work / "store")
        import chromadb

        client = chromadb.PersistentClient(path=str(work / "store"))
        yield client
    finally:
        if client is not None:
            try:
                getattr(client, "close", lambda: None)()  # releases the files, on Windows too
            except Exception:
                pass
        client = None
        gc.collect()  # nothing of ours may still hold the files open
        _remove_copy(work)


def _remove_copy(work: Path) -> None:
    """Remove a temporary copy, waiting out a file that is still being let go of.

    Windows can keep a just-closed database file locked for a moment. The copy holds the
    user's archived conversations, so leaving it behind has to be the last resort.
    """
    for attempt in range(REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(work)
            return
        except OSError:
            time.sleep(0.1 * (attempt + 1))
    print(f"{WARNING} could not remove its temporary copy: {work}")


def _collection_names(client) -> set[str]:
    return {getattr(item, "name", item) for item in client.list_collections()}


def _open_collection(client, name: str):
    """A collection with no embedding function: it is only read, never embedded."""
    return client.get_collection(name, embedding_function=None)


def _overlaps(a: Path, b: Path) -> bool:
    """True when one directory is the other or lies inside it."""
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def read_legacy_pairs(legacy_dir: Path) -> tuple[list[LegacyPair], int, int]:
    """The legacy collection's paired exchanges, oldest first, plus what was excluded.

    Each record keeps its archive time as its date in the index. Recall shows that date,
    and a newer version of a fact has to outrank an older one, which it could not if
    every migrated exchange looked as if it was said today.
    """
    unpaired = unrelated = 0
    with _read_only(legacy_dir) as client:
        if rag_manager.COLLECTION_NAME not in _collection_names(client):
            return [], 0, 0
        data = _open_collection(client, rag_manager.COLLECTION_NAME).get(
            include=["documents", "metadatas"]
        )
    pairs = []
    metas = data["metadatas"] or [None] * len(data["ids"])
    for source_id, text, meta in zip(data["ids"], data["documents"], metas):
        text = text or ""
        if _PAIR_RE.match(text):
            pairs.append(LegacyPair(source_id, pair_ident(source_id, text), text,
                                    _archived_at(source_id, meta)))
        elif _MESSAGE_RE.match(text):
            unpaired += 1
        else:
            unrelated += 1
    # ChromaDB returns records in no guaranteed order; the id breaks ties between equal
    # times because it carries the microseconds.
    pairs.sort(key=lambda p: (p.when is None, p.when or 0.0, p.source_id))
    return pairs, unpaired, unrelated


def _already_present(index_dir: Path, idents: list[str]) -> set[str]:
    """Which pairs the index already holds, read without opening it in place."""
    if not idents or not index_dir.exists():
        return set()
    with _read_only(index_dir) as client:
        if CHAT_COLLECTION not in _collection_names(client):
            return set()
        return stored_ids(_open_collection(client, CHAT_COLLECTION), idents)


def _archive(target, pairs: list[LegacyPair], counts: Counts) -> None:
    """Write in batches and confirm each one by reading it back.

    ``chat_recall.archive`` swallows a failed record so that a live turn never notices.
    Here that would silently lose a pair, so the index, not the return value, decides
    what counts as archived. An exception ends the run: whatever is left is reported as
    ``remaining``, and the next run resumes from the index's own contents.
    """
    for start in range(0, len(pairs), BATCH_SIZE):
        batch = pairs[start:start + BATCH_SIZE]
        chat_recall.archive(
            [ArchivedTurn(text=redact_secrets(p.text), when=p.when, ident=p.ident) for p in batch],
            index=target, background=False,
        )
        counts.archived += len(target.stored_ids("chat", [p.ident for p in batch]))


def _describe(exc: BaseException) -> str:
    """An error's type and a bounded message: enough to act on, never archived text."""
    return redact_secrets(" ".join(f"{type(exc).__name__}: {exc}".split())[:240])


def backfill(*, legacy_dir: Path, index_dir: Path, apply: bool = False, index=None) -> Counts:
    """Count what would migrate and, with ``apply``, write it. Never raises.

    ``index`` replaces the KnowledgeIndex at ``index_dir``, for tests.
    """
    counts = Counts()
    legacy_dir, index_dir = Path(legacy_dir), Path(index_dir)
    try:
        if _overlaps(legacy_dir, index_dir):
            raise ValueError("the index directory and the legacy store must be separate")
        pairs, counts.unpaired, counts.unrelated = read_legacy_pairs(legacy_dir)
        counts.paired = len(pairs)
        counts.records = len(pairs) + counts.unpaired + counts.unrelated
        counts.undated = sum(p.when is None for p in pairs)
        idents = [p.ident for p in pairs]
        if apply:
            target = index if index is not None else KnowledgeIndex(index_dir)
            present = target.stored_ids("chat", idents)
        else:
            present = _already_present(index_dir, idents)
        counts.already = len(present)
        if apply:
            _archive(target, [p for p in pairs if p.ident not in present], counts)
    except KeyboardInterrupt:
        counts.error = "Interrupted"
    except Exception as exc:
        counts.error = _describe(exc)
    counts.remaining = counts.paired - counts.already - counts.archived
    return counts


def report(counts: Counts, *, apply: bool) -> None:
    """Print the counts. Nothing here can contain archived text."""
    print(f"Legacy chat records:  {counts.records}")
    print(f"  paired exchanges:   {counts.paired}")
    print(f"  unpaired messages:  {counts.unpaired}  (excluded)")
    print(f"  unrelated entries:  {counts.unrelated}  (excluded)")
    if counts.undated:
        print(f"  without a date:     {counts.undated}  (stored as of today)")
    print(f"Already in the index: {counts.already}")
    if apply:
        print(f"Archived:             {counts.archived}")
        print(f"Not archived:         {counts.remaining}")
    else:
        print(f"Would archive:        {counts.remaining}")
    if counts.error:
        print(f"Stopped by:           {counts.error}")


def default_dirs() -> tuple[Path, Path]:
    """The two stores Ciel itself uses.

    Importing the config loads ``.env`` as well. ``redact_secrets`` masks the values of
    secret-named variables, so it has to see the same environment the runtime has.
    """
    from agent_system import config

    return Path(rag_manager.VECTOR_DB_DIR), Path(config.KNOWLEDGE_INDEX_DIR)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Copy the legacy chat archive into the KnowledgeIndex. Reports counts "
                    "only and writes nothing unless --apply is given."
    )
    parser.add_argument("--legacy-dir", type=Path,
                        help="Legacy ChromaDB directory (default: Ciel's ciel_data/vector_memory)")
    parser.add_argument("--index-dir", type=Path,
                        help="KnowledgeIndex directory (default: KNOWLEDGE_INDEX_DIR, else "
                             "Ciel's ciel_data/knowledge_index)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write to the index.")
    mode.add_argument("--dry-run", action="store_true",
                      help="Only report counts. This is the default.")
    args = parser.parse_args(argv)

    default_legacy, default_index = default_dirs()
    legacy_dir = args.legacy_dir or default_legacy
    index_dir = args.index_dir or default_index
    print(f"Legacy store:  {legacy_dir}")
    print(f"Index:         {index_dir}")
    counts = backfill(legacy_dir=legacy_dir, index_dir=index_dir, apply=args.apply)
    report(counts, apply=args.apply)
    if not args.apply and not counts.error:
        print("DRY RUN: nothing was written." +
              (" Rerun with --apply to archive them." if counts.remaining else ""))
    elif args.apply and counts.remaining and not counts.error:
        print("Rerun to retry what was not archived. Already archived pairs are left alone.")
    return 1 if counts.error or (args.apply and counts.remaining) else 0


if __name__ == "__main__":
    sys.exit(main())
