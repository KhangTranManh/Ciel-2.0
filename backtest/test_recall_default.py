"""The default chat memory path: its flags, the rollback, and an index that cannot start.

Real turn code with only the models replaced. ``CielCore`` is built with ``__new__`` so
no provider, OAuth prompt, or embedding model is constructed, and every store lives in a
temporary directory.
"""
from __future__ import annotations

import asyncio
import builtins
import hashlib
import importlib
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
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

from agent_system import config
from backtest._temp_store import remove_store
from core import action_log, chat_recall, knowledge_index, rag_manager
from core.knowledge_index import CHAT_COLLECTION, KnowledgeIndex
from skills.internal import knowledge_ops

REPLY = "Grounded reply from the Worker."
QUESTION = "máy chủ nội bộ chạy cổng nào"
WARNING = "KnowledgeIndex unavailable"


class flags:
    """Hold both memory flags for a block, as an ``.env`` override would."""

    def __init__(self, index: bool, legacy: bool):
        self._patches = [patch.object(config, "KNOWLEDGE_INDEX_ENABLED", index),
                         patch.object(config, "LEGACY_RAG_ENABLED", legacy)]

    def __enter__(self):
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc_info):
        for item in reversed(self._patches):
            item.stop()


@contextmanager
def fresh_config(**env):
    """Ciel's config as a fresh process would load it, with no ``.env`` file.

    The process's own values of the two memory variables are left out, so the source
    defaults show through unless ``env`` sets one.
    """
    clean = {name: value for name, value in os.environ.items()
             if name not in ("KNOWLEDGE_INDEX_ENABLED", "LEGACY_RAG_ENABLED")}
    clean.update(env)
    try:
        with patch.dict(os.environ, clean, clear=True), \
                patch("dotenv.load_dotenv", lambda *args, **kwargs: None):
            yield importlib.reload(config)
    finally:
        importlib.reload(config)  # back to this process's own environment and .env


def make_core(root: Path):
    """A real CielCore whose models are fakes and whose state lives under ``root``."""
    from core.llm_connector import CielCore
    from core.task_state import TaskStore
    from core.permissions import PermissionPolicy, DeferredStore
    from core.active_subject import ActiveSubject
    from langchain_community.chat_message_histories import ChatMessageHistory

    core = object.__new__(CielCore)
    core.base_dir = root
    core._log_lock = threading.RLock()
    core._ctx = threading.local()
    core._cancel_event = threading.Event()
    core._pending_action = None
    core._pending_state_path = root / "pending.json"
    core._active_lookup = None
    core._sent_this_turn = set()
    core._telegram_delivery_sent_this_turn = False
    core.chat_history = ChatMessageHistory()
    core.chat_memory_file = root / "memory_bank.json"
    core.max_history = 20
    core.ciel_persona = "You are Ciel."
    core.active_subject = ActiveSubject()
    core.tasks = TaskStore(root / "tasks.json")
    core.deferred = DeferredStore(root / "deferred.json")
    core.permissions = PermissionPolicy(core._HIGH_RISK_TOOLS, deny_names=set(), gate_disabled=False)
    core.confirm_callback = lambda *a: True
    core.logs, core.routes = [], []
    core._log_thought = lambda *args: core.logs.append(args)
    core._learn_from_turn = lambda *args: None
    core._profile_block = lambda: ""
    core._recent_entities_note = lambda: ""
    core._open_thread_note = lambda *args: ""
    core.session_compact = SimpleNamespace(render=lambda: "", schedule_refresh=lambda *a: None,
                                           clear=lambda: None)
    core.pending_slot = SimpleNamespace(clear=lambda: None)
    core.middleware = None
    core._middleware_review = lambda request, name, body: body
    core._tool_map, core._tools, core._parallel_safe, core._tool_list_str = {}, [], set(), ""
    core.router = SimpleNamespace(route=lambda *args: core.routes.append(args) or {"action": "chat"})
    core.worker = SimpleNamespace(generate=lambda prompt: REPLY)
    return core


def fill_history(core, pairs: int) -> None:
    """Put ``pairs`` exchanges in the live window, each with a recognizable number."""
    for i in range(pairs):
        core.chat_history.add_user_message(f"Human message number {i}")
        core.chat_history.add_ai_message(f"Assistant message number {i}")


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


class FlagDefaultTests(unittest.TestCase):
    """What a deployment gets when it sets neither variable, independent of any ``.env``."""

    def test_the_source_default_is_the_index_with_the_legacy_store_retired(self):
        with fresh_config() as loaded:
            self.assertTrue(loaded.KNOWLEDGE_INDEX_ENABLED)
            self.assertFalse(loaded.LEGACY_RAG_ENABLED)

    def test_each_flag_keeps_its_override_and_the_rollback_needs_both(self):
        cases = [  # (environment, resulting index flag, legacy flag)
            ({}, True, False),                                                # nothing set: the defaults
            ({"KNOWLEDGE_INDEX_ENABLED": "false"}, False, False),             # one flag: both paths off
            ({"LEGACY_RAG_ENABLED": "true"}, True, True),                     # one flag: both paths on
            # The rollback is both variables together.
            ({"KNOWLEDGE_INDEX_ENABLED": "false", "LEGACY_RAG_ENABLED": "true"}, False, True),
            ({"KNOWLEDGE_INDEX_ENABLED": "1", "LEGACY_RAG_ENABLED": "no"}, True, False),
        ]
        before = (config.KNOWLEDGE_INDEX_ENABLED, config.LEGACY_RAG_ENABLED)
        for env, index_flag, legacy_flag in cases:
            with self.subTest(env=env), fresh_config(**env) as loaded:
                self.assertEqual((loaded.KNOWLEDGE_INDEX_ENABLED, loaded.LEGACY_RAG_ENABLED),
                                 (index_flag, legacy_flag))
        # Nothing above leaks into the config the rest of this process is using.
        self.assertEqual((config.KNOWLEDGE_INDEX_ENABLED, config.LEGACY_RAG_ENABLED), before)


@unittest.skipUnless(HAVE_CHROMA, "chromadb not installed")
class TurnRoutingTests(unittest.TestCase):
    """Which store a real turn recalls from and archives to, for each flag combination."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ciel_recall_default_"))
        self.addCleanup(remove_store, self.root)
        self.core = make_core(self.root)
        self.index = KnowledgeIndex(self.root / "knowledge_index", embedding_fn=BagOfWords())
        self.addCleanup(self.index.close)
        real_archive = chat_recall.archive

        def archive_now(pairs, **kwargs):  # the live path would use a daemon thread
            return real_archive(pairs, background=False, **kwargs)

        self.legacy_recall = self.enterContext(patch(
            "core.llm_connector.rag_manager.search_similar", return_value="[2026-01-01] Human: cũ | Ai: cũ"))
        self.legacy_save = self.enterContext(patch(
            "core.llm_connector.rag_manager.embed_and_save", return_value=True))
        self.index_recall = self.enterContext(patch.object(chat_recall, "recall", wraps=chat_recall.recall))
        self.index_archive = self.enterContext(patch.object(chat_recall, "archive", side_effect=archive_now))
        self.enterContext(patch.object(chat_recall, "_index", return_value=self.index))

    def stored_text(self) -> str:
        data = self.index._collection(CHAT_COLLECTION).get(include=["documents"])
        return "\n".join(data["documents"])

    def test_default_flags_recall_from_the_index_and_never_from_the_legacy_store(self):
        self.index.record_chat("Human: máy chủ nội bộ chạy cổng 8080 | Ai: đã ghi nhận cổng 8080")

        with flags(index=True, legacy=False):  # the source defaults
            reply = self.core.process(QUESTION)

        self.assertEqual(reply, REPLY)
        self.index_recall.assert_called_once_with(QUESTION)
        self.legacy_recall.assert_not_called()
        self.legacy_save.assert_not_called()
        recalled = [entry for entry in self.core.logs if entry[:2] == ("RAG", "recalled")]
        self.assertEqual(len(recalled), 1)
        self.assertIn("8080", recalled[0][2])

    def test_default_flags_archive_overflow_to_the_index_only(self):
        fill_history(self.core, 14)  # 28 messages: 8 more than the live window keeps

        with flags(index=True, legacy=False):
            self.core._save_chat_memory()

        self.assertEqual(len(self.core.chat_history.messages), self.core.max_history)
        self.index_archive.assert_called_once()
        self.legacy_save.assert_not_called()
        stored = self.stored_text()
        self.assertIn("Human message number 0", stored)
        self.assertIn("Assistant message number 3", stored)
        self.assertNotIn("Human message number 4", stored)  # still inside the live window
        self.assertEqual(self.index.count("chat"), 4)

    def test_rollback_flags_restore_the_legacy_store_and_leave_the_index_alone(self):
        fill_history(self.core, 14)

        with flags(index=False, legacy=True):  # KNOWLEDGE_INDEX_ENABLED=false + LEGACY_RAG_ENABLED=true
            reply = self.core.process(QUESTION)

        self.assertEqual(reply, REPLY)
        self.legacy_recall.assert_called_once_with(QUESTION)
        self.index_recall.assert_not_called()
        self.index_archive.assert_not_called()
        # The 10 messages that fell out of the window: five pairs, each archived once.
        archived = [call.args[0] for call in self.legacy_save.call_args_list]
        self.assertEqual(len(archived), 5)
        self.assertEqual(archived[0], "Human: Human message number 0 | Ai: Assistant message number 0")
        self.assertEqual(self.index.count("chat"), 0)

    def test_both_flags_off_recall_and_archive_nothing(self):
        fill_history(self.core, 14)

        with flags(index=False, legacy=False):
            reply = self.core.process(QUESTION)

        self.assertEqual(reply, REPLY)
        for spy in (self.legacy_recall, self.legacy_save, self.index_recall, self.index_archive):
            spy.assert_not_called()
        # The live window is still trimmed to size; it just has nowhere to archive to.
        self.assertEqual(len(self.core.chat_history.messages), self.core.max_history)
        self.assertFalse((self.root / "knowledge_index").exists())

    def test_both_flags_on_keep_the_existing_precedence(self):
        fill_history(self.core, 14)

        with flags(index=True, legacy=True):
            self.core.process(QUESTION)

        self.legacy_recall.assert_called_once_with(QUESTION)
        self.index_recall.assert_not_called()  # the legacy collection answers recall when both are on
        self.index_archive.assert_called_once()
        self.assertEqual(self.legacy_save.call_count, 5)
        self.assertEqual(self.index.count("chat"), 5)

    def test_brain_cleanse_archives_to_the_active_store_only(self):
        telegram = types.ModuleType("skills.external.telegram_ops")
        telegram.send_telegram_message = lambda message: None
        self.core.chat_history.add_user_message("câu hỏi hôm nay")
        self.core.chat_history.add_ai_message("câu trả lời hôm nay")
        transcript = "Human: câu hỏi hôm nay | Ai: câu trả lời hôm nay"

        with flags(index=True, legacy=False), \
                patch.dict(sys.modules, {"skills.external.telegram_ops": telegram}):
            self.core._brain_cleanse("test")

        self.index_archive.assert_called_once_with([transcript])
        self.legacy_save.assert_not_called()
        self.assertIn(transcript, self.stored_text())
        self.assertEqual(self.core.chat_history.messages, [])

        self.core.chat_history.add_user_message("câu hỏi hôm nay")
        self.core.chat_history.add_ai_message("câu trả lời hôm nay")
        self.index_archive.reset_mock()
        with flags(index=False, legacy=True), \
                patch.dict(sys.modules, {"skills.external.telegram_ops": telegram}):
            self.core._brain_cleanse("test")

        self.index_archive.assert_not_called()
        archived = [call.args[0] for call in self.legacy_save.call_args_list]
        self.assertEqual(archived[0], transcript)
        self.assertTrue(archived[1].startswith("Daily Summary ("), "the daily summary was not archived")


@unittest.skipUnless(HAVE_CHROMA, "chromadb not installed")
class FailSoftTests(unittest.TestCase):
    """The optional stack cannot start: one warning, empty recall, the turn goes on."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ciel_index_failsoft_"))
        self.addCleanup(remove_store, self.root)
        self.enterContext(patch.object(config, "KNOWLEDGE_INDEX_DIR", self.root / "knowledge_index"))
        self.enterContext(patch.dict(chat_recall._SHARED, clear=True))
        self.enterContext(patch.object(chat_recall, "_WARMUP_THREAD", None))
        self.enterContext(patch.dict(knowledge_index._UNAVAILABLE, clear=True))
        self.enterContext(patch.dict(knowledge_ops._SHARED, clear=True))
        self.out = io.StringIO()
        self.enterContext(redirect_stdout(self.out))

    def warnings(self) -> list[str]:
        return [line for line in self.out.getvalue().splitlines() if WARNING in line]

    def assert_reported_once(self) -> None:
        self.assertEqual(len(self.warnings()), 1, self.out.getvalue())
        self.assertLess(len(self.warnings()[0]), 280, "the warning is not concise")
        self.assertNotIn("Traceback", self.out.getvalue())

    def index_dir(self) -> Path:
        return self.root / "knowledge_index"

    # ---- import failure -----------------------------------------------------
    def test_a_missing_package_is_reported_once_and_the_turn_goes_on(self):
        real_import = builtins.__import__
        tried = []

        def without_chromadb(name, *args, **kwargs):
            if name == "chromadb" or name.startswith("chromadb."):
                tried.append(name)
                raise ImportError("No module named 'chromadb'")
            return real_import(name, *args, **kwargs)

        core = make_core(self.root)
        fill_history(core, 14)  # the turn will also have overflow to archive
        with flags(index=True, legacy=False), \
                patch("core.llm_connector.rag_manager.search_similar", return_value="") as legacy_recall, \
                patch("core.llm_connector.rag_manager.embed_and_save", return_value=True) as legacy_save, \
                patch("builtins.__import__", side_effect=without_chromadb):
            for _ in range(3):
                self.assertEqual(chat_recall.recall(QUESTION), "")
            with patch.object(chat_recall.threading, "Thread") as thread:
                self.assertFalse(chat_recall.archive(["Human: hỏi | Ai: trả lời"]))
            thread.assert_not_called()  # nothing is scheduled that could only fail
            self.assertFalse(chat_recall.warmup())
            self.assertEqual(core.process(QUESTION), REPLY)

        self.assertEqual(tried, ["chromadb"])  # latched: one attempt, not one per call
        self.assert_reported_once()
        legacy_recall.assert_not_called()
        legacy_save.assert_not_called()  # the overflow was not quietly sent to the legacy store
        self.assertNotIn(("RAG", "recalled"), [entry[:2] for entry in core.logs])
        self.assertFalse(self.index_dir().exists(), "a failed start still created the directory")

    # ---- the stack never takes a turn down with it -----------------------------
    def test_an_index_that_cannot_even_be_built_does_not_break_archiving(self):
        # archive() now looks the index up on the turn's own thread, so this may not raise.
        with patch.object(chat_recall, "_index", side_effect=RuntimeError("config is unreadable")), \
                patch.object(chat_recall.threading, "Thread") as thread:
            self.assertFalse(chat_recall.archive(["Human: hỏi | Ai: trả lời"]))
        thread.assert_not_called()

    # ---- initialization failures ----------------------------------------------
    @unittest.skipUnless(importlib.util.find_spec("sentence_transformers"), "sentence-transformers not installed")
    def test_empty_offline_model_cache_has_only_the_ciel_warning(self):
        cache = str(self.root / "empty_cache")
        env = dict(
            os.environ,
            HF_HOME=cache,
            HF_HUB_CACHE=cache,
            SENTENCE_TRANSFORMERS_HOME=cache,
            TRANSFORMERS_CACHE=cache,
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            PYTHON_DOTENV_DISABLED="1",
            PYTHONIOENCODING="utf-8",
            KNOWLEDGE_INDEX_ENABLED="true",
            KNOWLEDGE_INDEX_DIR=str(self.index_dir()),
        )
        result = subprocess.run(
            [
                sys.executable, "-c",
                "from core import chat_recall; "
                "print('warmup:', chat_recall.warmup()); "
                "print('empty recall:', chat_recall.recall('synthetic query') == '')",
            ],
            cwd=Path(__file__).resolve().parent.parent,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("warmup: False", output)
        self.assertIn("empty recall: True", output)
        self.assertEqual(output.count(WARNING), 1, output)
        self.assertNotIn("No sentence-transformers model found", output)
        self.assertFalse(self.index_dir().exists())

    def test_a_store_that_cannot_open_is_reported_once_and_not_retried(self):
        embedding = self.enterContext(patch(
            "chromadb.utils.embedding_functions.SentenceTransformerEmbeddingFunction",
            side_effect=lambda **kwargs: BagOfWords()))
        client = self.enterContext(patch(
            "chromadb.PersistentClient", side_effect=RuntimeError("unable to open database file")))

        for _ in range(3):
            self.assertEqual(chat_recall.recall(QUESTION), "")
        self.assertFalse(chat_recall.archive(["Human: hỏi | Ai: trả lời"]))

        self.assertEqual((embedding.call_count, client.call_count), (1, 1))
        self.assert_reported_once()

    def test_an_embedding_model_that_cannot_load_leaves_no_directory_and_no_legacy_archive(self):
        broken = ValueError("The sentence_transformers python package is not installed.")
        self.enterContext(patch(
            "chromadb.utils.embedding_functions.SentenceTransformerEmbeddingFunction", side_effect=broken))
        core = make_core(self.root)
        fill_history(core, 14)
        with flags(index=True, legacy=False), \
                patch("core.llm_connector.rag_manager.search_similar", return_value="") as legacy_recall, \
                patch("core.llm_connector.rag_manager.embed_and_save", return_value=True) as legacy_save:
            self.assertEqual(core.process(QUESTION), REPLY)

        self.assert_reported_once()
        self.assertIn("ValueError", self.warnings()[0])
        legacy_recall.assert_not_called()
        legacy_save.assert_not_called()
        self.assertFalse(self.index_dir().exists())

    def test_knowledge_tools_and_the_action_log_fail_soft_under_the_same_warning(self):
        self.enterContext(patch(
            "chromadb.utils.embedding_functions.SentenceTransformerEmbeddingFunction",
            side_effect=OSError("model weights are missing")))

        result = knowledge_ops._search("actions", "họp review", "recall_past_actions", 3)
        logged = action_log.record_tool_success("add_reminder", {"title": "x"}, enabled=True,
                                                background=False)

        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "KNOWLEDGE_INDEX_ERROR")
        self.assertIn("OSError", result["error"]["message"])
        self.assertNotIn("model weights are missing", result["error"]["message"])
        self.assertTrue(logged)  # recording never raises into the turn that did the work
        self.assert_reported_once()

    # ---- a probe that fails after the collection opened -------------------------
    def test_a_failed_warmup_probe_is_latched_for_the_collection_it_already_opened(self):
        payload = (f"could not embed: {self.root / 'models--x'} read 'nội dung riêng' "
                   "for key Zx9QwErTyUiOpAsDfGh")
        attempts = []

        class BrokenAfterOpen(BagOfWords):
            """Opens the chat collection, then cannot embed a single text."""

            def __call__(self, input):
                attempts.append(input)
                raise RuntimeError(payload)

        index = KnowledgeIndex(self.index_dir(), embedding_fn=BrokenAfterOpen())
        self.addCleanup(index.close)
        self.assertFalse(index.warmup())
        self.assert_reported_once()
        self.assertIn("RuntimeError", self.warnings()[0])
        self.assertIn(CHAT_COLLECTION, index._cols, "the probe did not fail after the collection opened")
        self.assertFalse(index.available)

        # Recall from the same instance is empty, and the probe is not repeated.
        with patch.object(chat_recall, "_index", return_value=index), flags(index=True, legacy=False), \
                patch("core.llm_connector.rag_manager.search_similar", return_value="") as legacy_recall:
            self.assertEqual(chat_recall.recall(QUESTION), "")
            self.assertFalse(chat_recall.archive(["Human: hỏi | Ai: trả lời"]))
            self.assertFalse(chat_recall.warmup())
        legacy_recall.assert_not_called()

        # Every later operation on the cached collection, and on a new one, refuses.
        with self.assertRaises(knowledge_index.KnowledgeIndexUnavailable):
            index.search(QUESTION, "chat")
        with self.assertRaises(knowledge_index.KnowledgeIndexUnavailable):
            index.stored_ids("chat", ["lg-x"])
        with self.assertRaises(knowledge_index.KnowledgeIndexUnavailable):
            index.count("chat")
        with self.assertRaises(knowledge_index.KnowledgeIndexUnavailable):
            index.record_chat("Human: hỏi | Ai: trả lời")
        with self.assertRaises(knowledge_index.KnowledgeIndexUnavailable):
            index.count("actions")
        self.assertEqual(len(attempts), 1)  # latched: nothing tried the model again
        self.assert_reported_once()  # one warning for the whole process, not one per call
        self.assertNotIn("nội dung riêng", self.out.getvalue())
        self.assertNotIn("Zx9QwErTyUiOpAsDfGh", self.out.getvalue())
        self.assertNotIn("models--x", self.out.getvalue())
        self.assertNotIn(str(self.root), self.out.getvalue())
        self.assertEqual(knowledge_index._UNAVAILABLE, {str(self.index_dir()): "RuntimeError"})

    def test_callers_that_arrive_together_share_one_failed_startup(self):
        self.enterContext(patch(
            "chromadb.utils.embedding_functions.SentenceTransformerEmbeddingFunction",
            side_effect=lambda **kwargs: BagOfWords()))
        attempts = []

        def slow_failure(*args, **kwargs):
            attempts.append(1)
            threading.Event().wait(0.15)
            raise RuntimeError("unable to open database file")

        self.enterContext(patch("chromadb.PersistentClient", side_effect=slow_failure))
        results = []

        def recall():
            results.append(chat_recall.recall(QUESTION))

        threads = [threading.Thread(target=recall) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual(results, [""] * 6)
        self.assertEqual(attempts, [1])
        self.assert_reported_once()

    def test_a_failed_start_stays_latched_until_the_process_restarts(self):
        missing = patch("chromadb.utils.embedding_functions.SentenceTransformerEmbeddingFunction",
                        side_effect=ImportError("No module named 'chromadb'"))
        with missing:
            self.assertEqual(chat_recall.recall(QUESTION), "")
        self.assertEqual(chat_recall.recall(QUESTION), "")  # fixed on disk, but still latched
        self.assertEqual(len(self.warnings()), 1)

        # A restart: nothing is latched, the stack works, and recall returns.
        knowledge_index._UNAVAILABLE.clear()
        chat_recall._SHARED.clear()
        with patch.object(chat_recall, "_index", return_value=KnowledgeIndex(
                self.index_dir(), embedding_fn=BagOfWords())) as index:
            index.return_value.record_chat("Human: máy chủ nội bộ chạy cổng 8080 | Ai: đã ghi nhận cổng 8080")
            self.assertIn("8080", chat_recall.recall(QUESTION))
            index.return_value.close()
        self.assertEqual(len(self.warnings()), 1)


class WarmupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ciel_warmup_"))
        self.addCleanup(remove_store, self.root)
        self.enterContext(patch.object(config, "KNOWLEDGE_INDEX_DIR", self.root / "knowledge_index"))
        self.enterContext(patch.dict(chat_recall._SHARED, clear=True))
        self.enterContext(patch.object(chat_recall, "_WARMUP_THREAD", None))
        self.enterContext(patch.dict(knowledge_index._UNAVAILABLE, clear=True))

    def test_a_disabled_index_starts_no_thread_and_warms_nothing(self):
        with flags(index=False, legacy=False), patch.object(chat_recall.threading, "Thread") as thread:
            self.assertIsNone(chat_recall.start_background_warmup())
            self.assertFalse(chat_recall.warmup())
        thread.assert_not_called()

    def test_an_enabled_index_warms_on_one_daemon_thread(self):
        ready = SimpleNamespace(warmup=lambda: True)
        with flags(index=True, legacy=False), patch.object(chat_recall, "_index", return_value=ready):
            first = chat_recall.start_background_warmup()
            again = chat_recall.start_background_warmup()
            first.join(5)
        self.assertIs(first, again)
        self.assertTrue(first.daemon)
        self.assertEqual(first.name, "ciel-knowledge-warmup")
        self.assertFalse(first.is_alive())

    def test_a_failed_warmup_ends_quietly(self):
        broken = SimpleNamespace(warmup=lambda: False)
        errors = io.StringIO()
        with flags(index=True, legacy=False), patch.object(chat_recall, "_index", return_value=broken), \
                redirect_stderr(errors):
            chat_recall.start_background_warmup().join(5)
        self.assertNotIn("Traceback", errors.getvalue())

    def test_the_legacy_warmup_stays_off_unless_the_legacy_path_is_opted_in(self):
        with flags(index=True, legacy=False), patch.object(rag_manager.threading, "Thread") as thread:
            self.assertIsNone(rag_manager.start_background_warmup())
            self.assertFalse(rag_manager.warmup())
        thread.assert_not_called()

    def test_both_entry_points_start_both_warmups(self):
        import main
        with patch("core.rag_manager.start_background_warmup") as legacy, \
                patch("core.chat_recall.start_background_warmup") as index:
            main._start_rag_warmup()
        legacy.assert_called_once()
        index.assert_called_once()

        import main_api
        scheduler = SimpleNamespace(cleanse_callback=None, start_background=lambda: None)
        loop = SimpleNamespace(core=SimpleNamespace(_brain_cleanse=lambda *a: None, confirm_callback=None))
        with patch.object(main_api, "CielScheduler", return_value=scheduler), \
                patch.object(main_api, "AgentLoop", return_value=loop), \
                patch.object(main_api, "setup_proactive"), patch.object(main_api, "RUN_TELEGRAM", False), \
                patch.object(main_api, "start_background_warmup") as legacy, \
                patch.object(main_api.chat_recall, "start_background_warmup") as index, \
                redirect_stdout(io.StringIO()):
            asyncio.run(main_api.startup_event())
        legacy.assert_called_once()
        index.assert_called_once()


if __name__ == "__main__":
    unittest.main()
