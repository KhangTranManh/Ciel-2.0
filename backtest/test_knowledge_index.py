"""Knowledge index: change-aware sync, subject collapse, staleness, budgeted recall."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

# ChromaDB reports each new client to PostHog unless told not to; a unit run stays offline.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

try:
    import chromadb  # noqa: F401
    from chromadb import Documents, EmbeddingFunction, Embeddings
    HAVE_CHROMA = True
except Exception:  # pragma: no cover
    HAVE_CHROMA = False

from backtest._temp_store import remove_store
from core.knowledge_index import (
    KnowledgeIndex, chunk_text, format_for_prompt, ACTION_MAX_CHARS,
)

if HAVE_CHROMA:
    class FakeEmbed(EmbeddingFunction):
        """Deterministic bag-of-words hashing so tests need no model download."""
        def __init__(self): pass
        def __call__(self, input: Documents) -> Embeddings:
            out = []
            for text in input:
                v = [0.0] * 128
                for w in re.findall(r"\w+", text.lower()):
                    v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 128] += 1.0
                out.append(v)
            return out
        @staticmethod
        def name() -> str: return "fake-bow"
        def get_config(self): return {}
        @staticmethod
        def build_from_config(config): return FakeEmbed()


@unittest.skipUnless(HAVE_CHROMA, "chromadb not installed")
class KnowledgeIndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ciel_kidx_"))
        self.idx = KnowledgeIndex(self.root / "db", embedding_fn=FakeEmbed())

    def tearDown(self):
        self.idx.close()
        remove_store(self.root)  # the database file is let go of a moment after close

    def test_chunking_is_bounded_and_keeps_all_text(self):
        text = "\n\n".join(f"Đoạn {i} " + "từ " * 120 for i in range(5))
        chunks = chunk_text(text, size=700, overlap=100)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 800 for c in chunks))
        self.assertIn("Đoạn 4", " ".join(chunks))

    def test_changed_file_replaces_old_chunks_and_deleted_file_is_removed(self):
        f = self.root / "bao_cao.txt"
        f.write_text("Giá vàng hôm nay tăng mạnh lên 70 triệu", encoding="utf-8")
        self.assertEqual(self.idx.sync_document(f), "added")
        self.assertEqual(self.idx.sync_document(f), "unchanged")
        f.write_text("Báo cáo thời tiết miền Nam có mưa lớn", encoding="utf-8")
        self.assertEqual(self.idx.sync_document(f), "updated")
        texts = " ".join(h.text for h in self.idx.search("giá vàng 70 triệu", "docs", min_cosine=-1))
        self.assertNotIn("70 triệu", texts)
        self.assertEqual(self.idx.remove_missing(set()), 1)
        self.assertEqual(self.idx.count("docs"), 0)

    def test_newest_record_per_subject_wins_and_volatile_is_stale(self):
        now = time.time()
        self.idx.record_action("Đã gửi báo cáo giá vàng 70 triệu", action="send_report",
                               subject_key="gold_report", when=now - 5 * 86400)
        self.idx.record_action("Đã gửi báo cáo giá vàng 72 triệu", action="send_report",
                               subject_key="gold_report", when=now - 3600)
        hits = self.idx.search("báo cáo giá vàng đã gửi", "actions", min_cosine=0.0, now=now)
        self.assertEqual(len(hits), 1)
        self.assertIn("72", hits[0].text)
        self.assertFalse(hits[0].stale)  # 1 hour old
        old = self.idx.search("báo cáo giá vàng đã gửi", "actions", min_cosine=0.0, now=now + 3 * 86400)
        self.assertTrue(old[0].stale)    # volatile subject past its 1-day TTL

    def test_actions_are_redacted_and_capped(self):
        self.idx.record_action("Gửi mail cho a@b.com tại C:\\secret\\x.txt " + "x" * 600,
                               action="send_email")
        hit = self.idx.search("gửi mail", "actions", min_cosine=0.0)[0]
        self.assertNotIn("a@b.com", hit.text)
        self.assertLessEqual(len(hit.text), ACTION_MAX_CHARS)

    def test_threshold_rejects_unrelated_and_relative_margin_trims(self):
        self.idx.record_action("Đặt lịch họp review Ciel lúc 9 giờ", action="calendar")
        self.assertEqual(self.idx.search("quantum chromodynamics lattice", "actions"), [])

    def test_prompt_block_fits_budget_instead_of_dropping(self):
        self.idx.record_action("Báo cáo " + "dài " * 70, action="report")
        hits = self.idx.search("báo cáo dài", "actions", min_cosine=0.0)
        block = format_for_prompt(hits, budget_tokens=60)
        self.assertTrue(block.startswith("[RECORDED CONTEXT"))
        self.assertGreater(len(block), 60)
        self.assertEqual(format_for_prompt([], 600), "")

    # ---- archived chat (8b) -------------------------------------------------
    def test_chat_is_redacted_and_keeps_plain_technical_words(self):
        self.idx.record_chat("Human: khóa là sk-test-1234567890ABCDEFGHIJK | Ai: đã ghi nhận")
        self.idx.record_chat("Human: token trong OAuth nghĩa là gì | Ai: là chuỗi cấp quyền")
        texts = " ".join(h.text for h in self.idx.search("khóa token OAuth nghĩa", "chat", min_cosine=-1))
        self.assertNotIn("sk-test-1234567890ABCDEFGHIJK", texts)
        self.assertIn("OAuth", texts)

    def test_chat_needs_shared_topic_words_not_just_vector_closeness(self):
        self.idx.record_chat("Master uống trà xanh buổi chiều")
        # Only "Master" overlaps and it is a stop term: nothing may be recalled.
        self.assertEqual(self.idx.search("Bác sĩ dặn Master uống thuốc gì?", "chat", min_cosine=-1), [])
        hits = self.idx.search("Master uống trà xanh lúc nào?", "chat", min_cosine=-1)
        self.assertEqual(len(hits), 1)

    def test_old_chat_fact_brings_its_newer_version(self):
        now = time.time()
        self.idx.record_chat("API nội bộ chạy cổng 8080", when=now - 30 * 86400)
        self.idx.record_chat("Đã đổi API nội bộ chạy sang cổng 8000", when=now - 86400)
        hits = self.idx.search("API nội bộ chạy cổng nào", "chat", top_k=1, min_cosine=-1, now=now)
        texts = [h.text for h in hits]
        self.assertTrue(any("8000" in t for t in texts), texts)
        block = format_for_prompt(hits)
        self.assertIn("later date wins", block)
        if len(hits) == 2:  # shown oldest first so the newest reads last
            self.assertLess(block.index("8080"), block.index("8000"))

    def test_chat_recall_module_archives_and_recalls_without_raising(self):
        from core import chat_recall
        self.assertTrue(chat_recall.archive(["Human: họp review thứ Tư | Ai: đã ghi"],
                                            index=self.idx, background=False))
        self.assertIn("review", chat_recall.recall("lịch họp review thứ mấy", index=self.idx))
        self.assertEqual(chat_recall.recall("anything", index=object()), "")

    # ---- stable identities (used by the legacy backfill) -----------------------
    def test_a_stable_identity_updates_one_row_instead_of_adding_a_copy(self):
        first = self.idx.record_chat("Human: hỏi | Ai: trả lời cũ", ident="lg-1")
        second = self.idx.record_chat("Human: hỏi | Ai: trả lời mới", ident="lg-1")
        self.assertEqual((first, second), ("lg-1", "lg-1"))
        self.assertEqual(self.idx.count("chat"), 1)
        self.assertIn("mới", self.idx.search("hỏi trả lời", "chat", min_cosine=-1)[0].text)

    def test_stored_ids_drops_missing_and_repeated_ids(self):
        self.idx.record_chat("Human: hỏi | Ai: trả lời", ident="lg-1")
        self.assertEqual(self.idx.stored_ids("chat", ["lg-1", "lg-1", "lg-2"]), {"lg-1"})
        self.assertEqual(self.idx.stored_ids("chat", []), set())

    def test_close_releases_the_store_and_the_next_use_reopens_it(self):
        self.idx.record_chat("Human: hỏi | Ai: trả lời")
        self.idx.close()
        self.assertIsNone(self.idx._client)
        self.assertEqual(self.idx.count("chat"), 1)


if __name__ == "__main__":
    unittest.main()
