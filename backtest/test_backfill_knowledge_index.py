"""Legacy → KnowledgeIndex backfill: dry run, apply, rerun, pairing, redaction, resume.

Synthetic stores only. The legacy fixture is written by Ciel's real legacy writer
(``rag_manager.embed_and_save``) into a temporary directory, so its ids and metadata
have the shape production has, and the target is a real KnowledgeIndex on a
bag-of-words embedding, so no model is downloaded.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# ChromaDB reports each new client to PostHog unless told not to. These tests create
# many, and a unit run must stay offline.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

try:
    import chromadb  # noqa: F401
    from chromadb import Documents, EmbeddingFunction, Embeddings
    HAVE_CHROMA = True
except Exception:  # pragma: no cover
    HAVE_CHROMA = False

from backtest._temp_store import remove_store
from core import rag_manager
from core.knowledge_index import (
    ACTIONS_COLLECTION, CHAT_COLLECTION, DOCS_COLLECTION, KnowledgeIndex, _utc_iso,
)
from scripts import backfill_knowledge_index as backfill

T0 = datetime(2026, 3, 1, 9, 0, 0)
MINUTE = timedelta(minutes=1)
COLLECTIONS = (ACTIONS_COLLECTION, CHAT_COLLECTION, DOCS_COLLECTION)


def files_under(root: Path) -> dict[str, str]:
    """Every file under ``root`` with its bytes: proof that a store was not touched."""
    return {
        str(path.relative_to(root)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def temp_copies() -> set[str]:
    return {str(path) for path in Path(tempfile.gettempdir()).glob("ciel_backfill_*")}


def collection_rows(index: KnowledgeIndex, name: str) -> dict:
    """Everything a collection persists, vectors included (as plain floats, to compare)."""
    data = index._collection(name).get(include=["documents", "metadatas", "embeddings"])
    return {i: (d, m, [float(x) for x in e]) for i, d, m, e in
            zip(data["ids"], data["documents"], data["metadatas"], data["embeddings"])}


if HAVE_CHROMA:
    class BagOfWords(EmbeddingFunction):
        """Deterministic hashing so tests need no model."""
        def __init__(self):
            pass

        def __call__(self, input: Documents) -> Embeddings:
            out = []
            for text in input:
                vector = [0.0] * 128
                for word in re.findall(r"\w+", str(text).lower()):
                    vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 128] += 1.0
                out.append(vector)
            return out

        @staticmethod
        def name() -> str:
            return "bag-of-words"

        def get_config(self):
            return {}

        @staticmethod
        def build_from_config(config):
            return BagOfWords()


@unittest.skipUnless(HAVE_CHROMA, "chromadb not installed")
class BackfillTests(unittest.TestCase):
    def setUp(self):
        # Deliberately unlike the script's own prefix, which the cleanup checks for.
        self.root = Path(tempfile.mkdtemp(prefix="ciel_kbackfill_case_"))
        self.legacy_path = self.root / "vector_memory"
        self.legacy = LegacyStore(self.legacy_path)
        self.index_dir = self.root / "knowledge_index"
        self.index = None
        self.copies = temp_copies()
        self.addCleanup(self._release)

    def _release(self):
        if self.index is not None:
            self.index.close()
        self.legacy.close()
        remove_store(self.root)
        self.assertEqual(temp_copies(), self.copies, "the backfill left a temporary copy behind")

    def target(self) -> "SpyIndex":
        if self.index is None:
            self.index = SpyIndex(self.index_dir)
        return self.index

    def run_backfill(self, apply: bool = False, **kwargs) -> backfill.Counts:
        return backfill.backfill(legacy_dir=self.legacy_path, index_dir=self.index_dir,
                                 apply=apply, **kwargs)

    # ---- dry run and apply ------------------------------------------------
    def test_dry_run_is_the_default_and_writes_nothing(self):
        self.legacy.add("Human: máy chủ nội bộ chạy cổng 8080 | Ai: đã ghi nhận cổng 8080", T0)
        self.legacy.add("Daily Summary (2026-03-01):\nHôm nay bàn về máy chủ.", T0 + MINUTE)
        self.legacy.add("Human: lặp lại y hệt | Ai: cùng một câu trả lời", T0 + 2 * MINUTE)
        self.legacy.add("Human: chưa có câu trả lời", T0 + 3 * MINUTE)
        before = files_under(self.legacy_path)

        counts = self.run_backfill()

        self.assertEqual((counts.records, counts.paired, counts.unpaired, counts.unrelated), (4, 2, 1, 1))
        self.assertEqual((counts.already, counts.archived, counts.remaining, counts.error), (0, 0, 2, ""))
        self.assertFalse(self.index_dir.exists(), "a dry run created the index directory")
        self.assertEqual(files_under(self.legacy_path), before, "a dry run changed the legacy store")

    def test_apply_moves_only_paired_exchanges_oldest_first_and_keeps_their_dates(self):
        # Written out of order, as a clock adjustment between two turns leaves them.
        late = self.legacy.add("Human: lặp lại y hệt | Ai: cùng một câu trả lời", T0 + 40 * timedelta(days=1))
        self.legacy.add("Daily Summary (2026-03-01):\nTóm tắt ngày.", T0 + 41 * timedelta(days=1))
        self.legacy.add("Ai: câu trả lời mồ côi", T0 + 3 * MINUTE)
        first = self.legacy.add("Human: máy chủ nội bộ chạy cổng 8080 | Ai: đã ghi nhận cổng 8080", T0)
        self.legacy.add("Human: chưa có câu trả lời", T0 + 4 * MINUTE)
        second = self.legacy.add("Human: họp review thứ Tư | Ai: đã ghi lịch", T0 + 2 * MINUTE)
        before = files_under(self.legacy_path)
        target = self.target()
        expected = [
            (first, "Human: máy chủ nội bộ chạy cổng 8080 | Ai: đã ghi nhận cổng 8080", T0),
            (second, "Human: họp review thứ Tư | Ai: đã ghi lịch", T0 + 2 * MINUTE),
            (late, "Human: lặp lại y hệt | Ai: cùng một câu trả lời", T0 + 40 * timedelta(days=1)),
        ]

        counts = self.run_backfill(apply=True, index=target)

        self.assertEqual((counts.records, counts.paired, counts.unpaired, counts.unrelated), (6, 3, 2, 1))
        self.assertEqual((counts.archived, counts.remaining, counts.error), (3, 0, ""))
        # Archived oldest first, so a newer version of a fact is stored after an older one.
        self.assertEqual(target.stored, [backfill.pair_ident(i, t) for i, t, _ in expected])
        rows = target.rows()
        self.assertEqual(set(rows), set(target.stored))
        for source_id, text, at in expected:
            self.assertEqual(rows[backfill.pair_ident(source_id, text)], (text, _utc_iso(at.timestamp())))
        archived = "\n".join(text for text, _ in rows.values())
        self.assertNotIn("Daily Summary", archived)
        self.assertNotIn("chưa có câu trả lời", archived)
        self.assertNotIn("mồ côi", archived)
        self.assertEqual(files_under(self.legacy_path), before, "an apply changed the legacy store")

    # ---- rerun and identical turns ------------------------------------------
    def test_identical_turns_stay_separate_and_a_rerun_adds_nothing(self):
        text = "Human: lặp lại y hệt | Ai: cùng một câu trả lời"
        first = self.legacy.add(text, T0)
        second = self.legacy.add(text, T0 + timedelta(days=1))
        target = self.target()

        self.assertEqual(self.run_backfill(apply=True, index=target).archived, 2)
        rows = target.rows()
        self.assertEqual(set(rows), {backfill.pair_ident(first, text), backfill.pair_ident(second, text)})
        self.assertEqual({stamp for _, stamp in rows.values()},
                         {_utc_iso(T0.timestamp()), _utc_iso((T0 + timedelta(days=1)).timestamp())})

        again = self.run_backfill(apply=True, index=target)
        self.assertEqual((again.already, again.archived, again.remaining, again.error), (2, 0, 0, ""))
        self.assertEqual(len(target.stored), 2, "the rerun wrote the pairs again")
        self.assertEqual(len(target.rows()), 2)
        preview = self.run_backfill()
        self.assertEqual((preview.already, preview.remaining), (2, 0))

    # ---- redaction and counts-only reporting ---------------------------------
    def test_secrets_are_redacted_and_only_counts_are_reported(self):
        env_secret = "Zx9QwErTyUiOpAsDfGh"  # only core/redact.py masks this: a secret-named env value
        bot_token = "123456789:AAHjqwERTYUIOPasdfghJKLzxcvbNMqwerTYU"
        marker = "NỘI DUNG RIÊNG CỦA MASTER"
        text = (f"Human: dùng khóa {env_secret} và bot {bot_token}, gửi cho a@b.com trang "
                f"https://example.invalid/x | Ai: {marker}")
        ident = self.legacy.add(text, T0)
        target = self.target()
        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]

        with patch.dict(os.environ, {"BACKFILL_TEST_API_KEY": env_secret}), \
                patch.object(backfill, "KnowledgeIndex", lambda path: target), \
                redirect_stdout(StringIO()) as out:
            code = backfill.main(args + ["--apply"])

        self.assertEqual(code, 0)
        stored = target.rows()[backfill.pair_ident(ident, text)][0]
        for secret in (env_secret, bot_token, "a@b.com", "https://example.invalid"):
            self.assertNotIn(secret, stored)
        self.assertIn(marker, stored)  # ordinary wording survives; only the sensitive parts go
        for shown in (env_secret, bot_token, "a@b.com", marker, "Human:"):
            self.assertNotIn(shown, out.getvalue())
        self.assertIn("Archived:             1", out.getvalue())

        # The identity comes from the source record, not from the redacted text, so a
        # rerun under a different environment finds the same row instead of a second one.
        rerun = self.run_backfill(apply=True, index=target)
        self.assertEqual((rerun.already, rerun.archived, rerun.remaining), (1, 0, 0))
        self.assertEqual(len(target.rows()), 1)

    # ---- resumption ----------------------------------------------------------
    def test_resumes_after_a_partial_write_without_duplicates_or_loss(self):
        pairs = [(self.legacy.add(f"Human: câu hỏi số {i} | Ai: câu trả lời số {i}", T0 + i * MINUTE),
                  f"Human: câu hỏi số {i} | Ai: câu trả lời số {i}") for i in range(5)]
        idents = [backfill.pair_ident(i, t) for i, t in pairs]
        target = self.target()
        real = target.record_chat

        def stop_after_two(text, *, when=None, ident=None):
            if len(target.stored) >= 2:
                raise OSError("disk full")
            return real(text, when=when, ident=ident)

        with patch.object(target, "record_chat", side_effect=stop_after_two), \
                patch.object(backfill, "BATCH_SIZE", 3):
            stopped = self.run_backfill(apply=True, index=target)
        self.assertEqual((stopped.archived, stopped.remaining), (2, 3))
        self.assertEqual((stopped.error, stopped.error_type), (backfill.WRITE_FAILED, "OSError"))

        resumed = self.run_backfill(apply=True, index=target)

        self.assertEqual((resumed.already, resumed.archived, resumed.remaining), (2, 3, 0))
        self.assertEqual(sorted(target.stored), sorted(idents), "a pair was written twice or lost")
        self.assertEqual(len(target.rows()), 5)

    def test_a_run_that_dies_between_batches_reports_what_it_did_and_resumes(self):
        for i in range(5):
            self.legacy.add(f"Human: câu hỏi số {i} | Ai: câu trả lời số {i}", T0 + i * MINUTE)
        target = self.target()
        real = backfill.chat_recall.archive
        calls = []

        def die_on_the_second_batch(items, **kwargs):
            calls.append(len(items))
            if len(calls) == 2:
                raise RuntimeError("connection lost")
            return real(items, **kwargs)

        with patch.object(backfill.chat_recall, "archive", side_effect=die_on_the_second_batch), \
                patch.object(backfill, "BATCH_SIZE", 2):
            died = self.run_backfill(apply=True, index=target)
        self.assertEqual((died.archived, died.remaining), (2, 3))
        self.assertEqual((died.error, died.error_type),
                         (backfill.WRITE_FAILED, "RuntimeError"))
        self.assertEqual(calls, [2, 2])

        resumed = self.run_backfill(apply=True, index=target)
        self.assertEqual((resumed.already, resumed.archived, resumed.remaining, resumed.error), (2, 3, 0, ""))
        self.assertEqual(len(target.rows()), 5)

    # ---- diagnostics carry no path, source text, or exception payload ----------
    def test_a_failure_reports_a_fixed_status_and_never_a_path_text_or_payload(self):
        path_canary = str(self.root / "models--paraphrase")
        text_canary = "NỘI DUNG GỐC KHÔNG ĐƯỢC IN RA"
        payload = f"OSError 13 at {path_canary}: {text_canary} key=Zx9QwErTyUiOpAsDfGh"
        self.legacy.add(f"Human: hỏi | Ai: {text_canary}", T0)
        target = self.target()

        def refuse(kind, idents):
            raise RuntimeError(payload)

        with patch.object(target, "stored_ids", side_effect=refuse), \
                patch.object(backfill, "KnowledgeIndex", lambda path: target), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = backfill.main(["--legacy-dir", str(self.legacy_path),
                                  "--index-dir", str(self.index_dir), "--apply"])

        shown = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1)
        self.assertIn(backfill.WRITE_FAILED, out.getvalue())
        self.assertIn("RuntimeError", out.getvalue())
        for leak in (path_canary, str(self.root), "models--paraphrase", text_canary,
                     "NỘI DUNG GỐC", "Zx9QwErTyUiOpAsDfGh", "OSError 13", "Traceback"):
            self.assertNotIn(leak, shown, shown)

    def test_an_interrupted_apply_exits_nonzero_and_resumes(self):
        for i in range(5):
            self.legacy.add(f"Human: câu hỏi số {i} | Ai: câu trả lời số {i}", T0 + i * MINUTE)
        target = self.target()
        real = backfill.chat_recall.archive
        calls = []

        def interrupted_on_the_second_batch(items, **kwargs):
            calls.append(len(items))
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(items, **kwargs)

        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir), "--apply"]
        with patch.object(backfill.chat_recall, "archive", side_effect=interrupted_on_the_second_batch), \
                patch.object(backfill, "KnowledgeIndex", lambda path: target), \
                patch.object(backfill, "BATCH_SIZE", 2), redirect_stdout(StringIO()) as out:
            code = backfill.main(args)

        self.assertEqual(code, 1)
        self.assertIn(backfill.INTERRUPTED, out.getvalue())
        self.assertIn("Archived:             2", out.getvalue())
        self.assertNotIn("Status:               OK", out.getvalue())
        self.assertEqual(len(target.rows()), 2)

        with patch.object(backfill, "KnowledgeIndex", lambda path: target), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(backfill.main(args), 0)
        self.assertEqual(len(target.rows()), 5)
        self.assertIn("Status:               OK", out.getvalue())

    # ---- nothing to migrate opens nothing -------------------------------------
    def test_an_apply_with_no_paired_exchange_opens_no_target_and_makes_no_directory(self):
        self.legacy.add("Ai: câu trả lời mồ côi", T0)  # a record, but nothing that migrates
        refused = patch.object(backfill, "KnowledgeIndex",
                               side_effect=AssertionError("the destination model was loaded"))
        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]

        with refused as opened, redirect_stdout(StringIO()) as out:
            self.assertEqual(backfill.main(args + ["--apply"]), 0)

        opened.assert_not_called()
        self.assertFalse(self.index_dir.exists(), "an apply with nothing to migrate made a target")
        self.assertIn("Status:               OK", out.getvalue())
        self.assertIn("Archived:             0", out.getvalue())

    # ---- a target the script opened itself is always closed -------------------
    def test_an_owned_target_is_closed_after_success_and_after_failure(self):
        self.legacy.add("Human: câu hỏi | Ai: câu trả lời", T0)
        opened = []

        def build(path):
            opened.append(SpyIndex(path))
            return opened[-1]

        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir), "--apply"]
        with patch.object(backfill, "KnowledgeIndex", build), redirect_stdout(StringIO()):
            self.assertEqual(backfill.main(args), 0)
            # The failure is raised where the script reads the index back on its own thread.
            with patch.object(SpyIndex, "stored_ids", side_effect=OSError(28, "disk full")):
                self.assertEqual(backfill.main(args), 1)
        self.addCleanup(lambda: [index.close() for index in opened])

        self.assertEqual(len(opened), 2)
        self.assertEqual([index._client for index in opened], [None, None],
                         "an index the script opened was left holding the directory")

    def test_cli_reports_record_write_and_close_failures_with_confirmed_counts(self):
        self.legacy.add("Human: hỏi một | Ai: trả lời một", T0)
        self.legacy.add("Human: hỏi hai | Ai: trả lời hai", T0 + MINUTE)
        for fail_write, fail_close, expected_error in (
            (False, True, f"{backfill.CLOSE_FAILED}; OSError"),
            (True, False, f"{backfill.WRITE_FAILED}; RuntimeError"),
            (True, True, f"{backfill.WRITE_FAILED}; {backfill.CLOSE_FAILED}; RuntimeError"),
        ):
            with self.subTest(fail_write=fail_write, fail_close=fail_close):
                index_dir = self.root / f"index_{fail_write}_{fail_close}"
                target = SpyIndex(index_dir)
                close = target.close
                record_chat = target.record_chat
                self.addCleanup(close)

                def close_index():
                    close()
                    if fail_close:
                        raise OSError("PRIVATE_CLOSE_PAYLOAD")

                def write_record(text, **kwargs):
                    if fail_write and target.stored:
                        raise RuntimeError("PRIVATE_WRITE_PAYLOAD")
                    return record_chat(text, **kwargs)

                args = ["--legacy-dir", str(self.legacy_path),
                        "--index-dir", str(index_dir), "--apply"]
                with patch.object(backfill, "KnowledgeIndex", return_value=target), \
                        patch.object(target, "record_chat", side_effect=write_record), \
                        patch.object(target, "close", side_effect=close_index), \
                        redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(backfill.main(args), 1)

                self.assertIn(f"Archived:             {1 if fail_write else 2}", out.getvalue())
                self.assertIn(f"Not archived:         {1 if fail_write else 0}", out.getvalue())
                self.assertIn(f"Status:               FAILED  ({expected_error})", out.getvalue())
                self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
                self.assertIsNone(target._client)

    # ---- the legacy store is only read ---------------------------------------
    def test_the_legacy_store_is_only_ever_opened_as_a_temporary_copy(self):
        self.legacy.add("Human: câu hỏi | Ai: câu trả lời", T0)
        target = self.target()
        target.count("chat")  # the index opens lazily; open it before the recorder starts
        before = files_under(self.legacy_path)
        opened = []
        real_client = chromadb.PersistentClient

        def recording_client(*args, **kwargs):
            opened.append(Path(kwargs.get("path") or args[0]).resolve())
            return real_client(*args, **kwargs)

        with patch("chromadb.PersistentClient", side_effect=recording_client):
            self.run_backfill()
            self.run_backfill(apply=True, index=target)
            self.run_backfill()  # the index now exists and is read for "already present"

        self.assertGreaterEqual(len(opened), 3)
        temp = Path(tempfile.gettempdir()).resolve()
        for path in opened:
            self.assertIn(temp, path.parents, f"a store was opened outside the temp dir: {path}")
            self.assertNotEqual(path, self.legacy_path.resolve())
            self.assertNotIn(self.legacy_path.resolve(), path.parents)
        self.assertEqual([str(path) for path in opened if path.exists()], [],
                         "a temporary copy was left behind")
        self.assertEqual(files_under(self.legacy_path), before)

    # ---- temporary copies are removed -------------------------------------------
    def test_the_copy_is_removed_even_when_a_collection_cannot_be_opened(self):
        self.legacy.add("Human: câu hỏi | Ai: trả lời", T0)
        self.target()
        self.run_backfill(apply=True, index=self.index)  # the index now exists to be copied
        for refusal in (RuntimeError("collection schema is unreadable"), KeyboardInterrupt):
            with self.subTest(refusal=type(refusal).__name__), \
                    patch.object(backfill, "_open_collection", side_effect=refusal), \
                    patch.object(backfill.time, "sleep", lambda seconds: None), \
                    redirect_stdout(StringIO()):
                self.run_backfill()  # the legacy copy
                self.run_backfill()  # and the index copy, for "already present"
        self.assertEqual(temp_copies(), self.copies)

    def test_the_copy_is_removed_even_when_the_temporary_client_cannot_start(self):
        self.legacy.add("Human: câu hỏi | Ai: trả lời", T0)
        with patch("chromadb.PersistentClient", side_effect=RuntimeError("cannot start")), \
                patch.object(backfill.time, "sleep", lambda seconds: None), \
                redirect_stdout(StringIO()):
            counts = self.run_backfill()
        backfill._retry_stranded()

        self.assertEqual((counts.error, counts.error_type), (backfill.READ_FAILED, "RuntimeError"))
        self.assertEqual(temp_copies(), self.copies)

    def test_a_copy_whose_file_is_briefly_still_held_is_removed_anyway(self):
        # Windows can keep a just-closed database file locked for a moment.
        self.legacy.add("Human: câu hỏi | Ai: trả lời", T0)
        real_rmtree, attempts = shutil.rmtree, []

        def held_for_a_moment(path, *args, **kwargs):
            attempts.append(path)
            if len(attempts) <= 2:
                raise PermissionError(13, "The process cannot access the file")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(backfill.shutil, "rmtree", side_effect=held_for_a_moment), \
                patch.object(backfill.time, "sleep", lambda seconds: None), \
                redirect_stdout(StringIO()) as out:
            counts = self.run_backfill()

        self.assertEqual((counts.records, counts.error), (1, ""))
        self.assertEqual(len(attempts), 3)
        self.assertNotIn("could not remove", out.getvalue())
        self.assertEqual(temp_copies(), self.copies)

    def test_a_copy_that_cannot_be_removed_fails_the_run_without_naming_its_location(self):
        self.legacy.add("Human: câu hỏi | Ai: trả lời", T0)
        real_rmtree = shutil.rmtree
        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]
        with patch.object(backfill.shutil, "rmtree", side_effect=PermissionError(13, "locked")), \
                patch.object(backfill.time, "sleep", lambda seconds: None), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            counts = backfill.backfill(legacy_dir=self.legacy_path, index_dir=self.index_dir)
            code = backfill.main(args)
        leftovers = [Path(path) for path in temp_copies() - self.copies]
        for leftover in leftovers:
            real_rmtree(leftover)
        backfill._STRANDED.clear()

        # The counts are still reported, but the run is a failure: the copy holds the
        # archive and nobody has removed it.
        self.assertEqual((counts.records, counts.paired, counts.remaining, counts.cleanup_failures),
                         (1, 1, 1, 1))
        self.assertEqual(counts.error, backfill.CLEANUP_FAILED)
        self.assertEqual(len(leftovers), 2)  # one per call
        self.assertEqual(code, 1)
        self.assertIn(backfill.CLEANUP_FAILED, out.getvalue())
        self.assertIn("1", out.getvalue().split("Temporary copies left behind:")[1].split("\n")[0])
        self.assertNotIn(str(leftovers[0]), out.getvalue() + err.getvalue())
        self.assertNotIn(str(self.root), out.getvalue() + err.getvalue())

    # ---- existing data -------------------------------------------------------
    def test_existing_index_rows_and_the_legacy_store_are_left_alone(self):
        target = self.target()
        live_text = "Human: lặp lại y hệt | Ai: cùng một câu trả lời"
        live = target.record_chat(live_text, when=T0.timestamp() - 86400)
        target.record_action("Đã đặt nhắc: họp", action="reminder_add")
        note = self.root / "note.txt"
        note.write_text("Ghi chú hôm nay\nDòng thứ hai", encoding="utf-8")
        target.sync_document(note)
        before = {name: collection_rows(target, name) for name in COLLECTIONS}
        self.legacy.add(live_text, T0)
        self.legacy.add("Human: khác hẳn | Ai: câu trả lời khác", T0 + MINUTE)
        legacy_before = files_under(self.legacy_path)

        counts = self.run_backfill(apply=True, index=target)

        self.assertEqual((counts.archived, counts.remaining), (2, 0))
        after = {name: collection_rows(target, name) for name in COLLECTIONS}
        for name in (ACTIONS_COLLECTION, DOCS_COLLECTION):
            self.assertEqual(after[name], before[name], f"{name} was changed")
        added = set(after[CHAT_COLLECTION]) - set(before[CHAT_COLLECTION])
        self.assertEqual(len(added), 2)
        self.assertTrue(all(ident.startswith("lg-") for ident in added), added)
        for ident, row in before[CHAT_COLLECTION].items():
            self.assertEqual(after[CHAT_COLLECTION][ident], row, "an existing chat row was changed")
        self.assertIn(live, after[CHAT_COLLECTION])  # identical text is still its own live row
        self.assertEqual(len(target.rows()), 3)
        self.assertEqual(files_under(self.legacy_path), legacy_before)

    # ---- dates ---------------------------------------------------------------
    def test_a_record_without_a_timestamp_takes_its_date_from_its_id(self):
        dated = "Human: hỏi một | Ai: trả lời một"
        undated = "Human: hỏi hai | Ai: trả lời hai"
        self.legacy.add_raw("mem_20260102_030405_000001", dated, {"date": "2026-01-02"})
        self.legacy.add_raw("custom-id", undated, {"date": "2026-01-03"})
        target = self.target()
        started = time.time()

        counts = self.run_backfill(apply=True, index=target)
        finished = time.time()

        self.assertEqual((counts.undated, counts.archived, counts.remaining), (1, 2, 0))
        rows = target.rows()
        self.assertEqual(rows[backfill.pair_ident("mem_20260102_030405_000001", dated)][1],
                         _utc_iso(datetime(2026, 1, 2, 3, 4, 5).timestamp()))
        stored_at = datetime.fromisoformat(rows[backfill.pair_ident("custom-id", undated)][1]).timestamp()
        # Stamps are cut to whole seconds, so the lower bound gives one back.
        self.assertTrue(started - 1 <= stored_at <= finished, "an undated record was not stamped now")
        # What has a date goes first; what has none is appended as of today.
        self.assertEqual(target.stored, [backfill.pair_ident("mem_20260102_030405_000001", dated),
                                         backfill.pair_ident("custom-id", undated)])

    # ---- command line --------------------------------------------------------
    def test_the_command_line_writes_only_with_apply(self):
        self.legacy.add("Human: câu hỏi | Ai: câu trả lời", T0)
        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]

        with redirect_stdout(StringIO()) as out:
            self.assertEqual(backfill.main(args), 0)
        self.assertIn("DRY RUN: nothing was written.", out.getvalue())
        self.assertFalse(self.index_dir.exists())
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(backfill.main(args + ["--dry-run"]), 0)
        self.assertFalse(self.index_dir.exists())
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit) as refused:
            backfill.main(args + ["--apply", "--dry-run"])
        self.assertEqual(refused.exception.code, 2)
        self.assertFalse(self.index_dir.exists())

    def test_a_missing_or_shared_source_directory_is_an_error_not_a_silent_zero(self):
        missing = backfill.backfill(legacy_dir=self.root / "elsewhere", index_dir=self.index_dir)
        self.assertEqual((missing.error, missing.error_type), (backfill.READ_FAILED, "FileNotFoundError"))
        self.assertEqual((missing.records, missing.archived, missing.remaining), (0, 0, 0))

        shared = backfill.backfill(legacy_dir=self.legacy_path,
                                   index_dir=self.legacy_path / "knowledge_index", apply=True)
        self.assertEqual((shared.error, shared.error_type), (backfill.SETUP_FAILED, "ValueError"))
        self.assertFalse((self.legacy_path / "knowledge_index").exists())

    def test_the_command_line_prints_counts_and_statuses_but_neither_directory(self):
        self.legacy.add("Human: câu hỏi | Ai: câu trả lời", T0)
        args = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]

        with redirect_stdout(StringIO()) as out:
            self.assertEqual(backfill.main(args), 0)
        shown = out.getvalue()
        self.assertIn("Status:               OK", shown)
        self.assertNotIn(str(self.root), shown)
        self.assertNotIn("vector_memory", shown)
        self.assertNotIn("knowledge_index", shown)
        self.assertTrue(all(line.isprintable() for line in shown.splitlines()), shown)

    def test_config_failure_is_sanitized_with_default_or_explicit_paths(self):
        payload = f"SYNTHETIC_CFG_MARKER at {self.root}"
        explicit = ["--legacy-dir", str(self.legacy_path), "--index-dir", str(self.index_dir)]
        for paths in ([], explicit):
            with self.subTest(explicit_paths=bool(paths)), \
                    patch.object(backfill, "default_dirs", side_effect=ValueError(payload)), \
                    patch.object(backfill, "backfill") as migrate, \
                    redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(backfill.main(paths), 1)
                migrate.assert_not_called()
                self.assertIn("Legacy chat records:  0", out.getvalue())
                self.assertIn("Status:               FAILED  (setup failed; ValueError)", out.getvalue())
                self.assertNotIn("SYNTHETIC_CFG_MARKER", out.getvalue() + err.getvalue())
                self.assertNotIn(str(self.root), out.getvalue() + err.getvalue())
                self.assertNotIn("Traceback", out.getvalue() + err.getvalue())


if HAVE_CHROMA:
    class LegacyStore:
        """A legacy store written by Ciel's real legacy writer, at times the test chooses."""

        def __init__(self, path: Path):
            self.client = chromadb.PersistentClient(path=str(path))
            self.collection = self.client.get_or_create_collection(
                rag_manager.COLLECTION_NAME, embedding_function=BagOfWords(),
                metadata={"hnsw:space": "cosine"},
            )

        def add(self, text: str, at: datetime) -> str:
            """Archive ``text`` exactly as a live turn would have, stamped ``at``."""
            frozen = SimpleNamespace(datetime=SimpleNamespace(now=lambda tz=None: at))
            with patch.object(rag_manager, "_initialized", True), \
                    patch.object(rag_manager, "_available", True), \
                    patch.object(rag_manager, "_collection", self.collection), \
                    patch.object(rag_manager, "datetime", frozen):
                if not rag_manager.embed_and_save(text):
                    raise AssertionError("the legacy writer refused a fixture record")
            return f"mem_{at:%Y%m%d_%H%M%S_%f}"

        def add_raw(self, ident: str, text: str, metadata: dict) -> None:
            """The collection's format, with caller-supplied id and metadata."""
            self.collection.add(ids=[ident], documents=[text], metadatas=[metadata])

        def close(self) -> None:
            self.client.close()


    class SpyIndex(KnowledgeIndex):
        """A real index that also remembers the order it was asked to store things."""

        def __init__(self, path: Path):
            super().__init__(path, embedding_fn=BagOfWords())
            self.stored: list[str] = []

        def record_chat(self, text, *, when=None, ident=None):
            self.stored.append(ident)
            return super().record_chat(text, when=when, ident=ident)

        def rows(self) -> dict[str, tuple[str, str]]:
            data = self._collection(CHAT_COLLECTION).get(include=["documents", "metadatas"])
            return {i: (d, m["recorded_at"])
                    for i, d, m in zip(data["ids"], data["documents"], data["metadatas"])}


if __name__ == "__main__":
    unittest.main()
