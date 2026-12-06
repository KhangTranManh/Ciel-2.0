"""Real-process crash recovery: Ciel is killed mid-work and restarted on the same data.

Each case starts a REAL ``CielCore()`` in a separate OS process
(``backtest.crash_recovery_child``), kills it the way a process manager does,
starts a fresh process against the SAME temporary data directory, and asserts
what the restart did:

  (a)  killed inside a tool step           run and step ``interrupted``, nothing replayed
  (b1) killed while a confirmation waits   ``interrupted``, nothing sent, no stored approval
       on the user (plan-level and per-call gate)
  (b2) a previewed action was staged       restored, but "yes" needs a fresh confirmation
  (c)  killed right after a send           the send is not repeated, the next one never starts

Offline. Inside the child the providers, the tools and RAG recall are fakes and
no network is reachable; the audit log goes to the data directory, never to the
real ``ciel_data/logs/``.

Run from the Ciel 2.0 directory:
    python -m backtest.test_crash_recovery             # every case
    python -m backtest.test_crash_recovery --case b1   # cases whose name contains "b1"
"""
from __future__ import annotations

import argparse
import io
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True

from backtest._log_isolation import _isolate_logs

_isolate_logs()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
CHILD_MODULE = "backtest.crash_recovery_child"
REAL_DATA = ROOT / "ciel_data"
REAL_LOG = REAL_DATA / "logs" / "thoughts.log"
READY_TIMEOUT = 60.0
MARKER_TIMEOUT = 60.0
REPLY_TIMEOUT = 30.0

READ_TOOL = "slow_read"
SEND_TOOL = "send_gmail_message"
RUNS_DB = Path("ciel_data") / "runs.db"
PENDING_FILE = Path("ciel_data") / "state" / "pending_action.json"
# The child records a hit of either fence here; both must stay absent.
FENCE_LEDGERS = ("outside_writes.jsonl", "network_attempts.jsonl")

ALPHA, BETA, ONE, PREVIEW = (
    "alpha@example.com", "beta@example.com", "one@example.com", "preview@example.com")


def _send(to: str, subject: str) -> dict:
    return {"tool_name": SEND_TOOL,
            "tool_args": {"to": to, "subject": subject, "message": f"Body for {to}."}}


def _steps(run: dict) -> list[tuple[str, str]]:
    """(tool, state) of a run's steps as the restarted child reports them."""
    return [(step["tool"], step["state"]) for step in run["steps"]]


# One script serves every case; only the keys a case sends are ever routed.
ROUTER_SCRIPT = {
    "hello": {"action": "chat"},
    "yes": {"action": "chat"},
    "no": {"action": "chat"},
    "do slow": {"action": "tool", "tool_name": READ_TOOL,
                "tool_args": {"filename": "notes.txt"}},
    # A plan with one send: the whole plan is approved before any step runs.
    "send one": {"action": "multi_tool", "tools": [_send(ONE, "One")]},
    # A single send outside a plan: the per-call gate asks inside the step.
    "send one direct": {"action": "tool", **_send(ONE, "One direct")},
    "preview send": {"action": "tool", "tool_name": READ_TOOL,
                     "tool_args": {"filename": "draft.txt", "preview_send_to": PREVIEW}},
    "send two": {"action": "multi_tool", "tools": [_send(ALPHA, "Two A"), _send(BETA, "Two B")]},
    # The same two sends as a Tier-1 follow-up plan, the path where they run in sequence.
    "send two via loop": {
        "action": "multi_tool", "needs_followup": True,
        "tools": [{"tool_name": READ_TOOL, "tool_args": {"filename": "notes.txt"}}]},
    "loop:send two via loop": {
        "action": "multi_tool", "tools": [_send(ALPHA, "Two A"), _send(BETA, "Two B")]},
}


# --------------------------------------------------------------------------
# Environment, files, database
# --------------------------------------------------------------------------
def _child_env(tmp: Path) -> dict[str, str]:
    """The child's environment: a copy of this one, with every path inside tmp.

    ``run_all`` forces ``CIEL_RUN_HARNESS_ENABLED=false`` for a unit suite; the
    child needs the real manager, so it is set to ``true`` here (and the child
    pins it again itself).
    """
    env = os.environ.copy()
    env.update({
        "CIEL_LOG_DIR": str(tmp / "logs"),
        "CIEL_RUN_HARNESS_ENABLED": "true",
        "KNOWLEDGE_INDEX_DIR": str(tmp / "knowledge_index"),
        "PLANNER_DB_PATH": str(tmp / "planner.db"),
        "CALENDAR_TOKEN_PATH": str(tmp / "calendar_token.json"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "KNOWLEDGE_INDEX_ENABLED": "false",
        "PROACTIVE_ENABLED": "false",
        "MIDDLEWARE_ENABLED": "false",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _stat(path: Path):
    """(exists, size, mtime_ns). os.stat only: no byte of the file is ever read."""
    try:
        info = os.stat(path)
    except OSError:
        return (False, 0, 0)
    return (True, info.st_size, info.st_mtime_ns)


def _tree_stat(root: Path) -> list[tuple[str, int, int]] | None:
    """Name, size and mtime of everything under root, or None when it is absent.

    Names and stat data only. This is what tells a created or modified file
    under the real ``ciel_data/`` apart without opening one.
    """
    if not root.exists():
        return None
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            entries.append((os.path.relpath(path, root), info.st_size, info.st_mtime_ns))
    return sorted(entries)


def _snapshot_real_data() -> dict:
    """The real audit log and the real ``ciel_data/``, before and after a case."""
    return {"log": _stat(REAL_LOG), "tree": _tree_stat(REAL_DATA)}


def _jsonl(path: Path) -> list[dict]:
    """The complete JSON lines of a recorder.

    The child fsyncs every line, but the test may read while one is being
    written: a line that does not end with a newline is ignored, never parsed.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    records = []
    for line in text.splitlines(keepends=True):
        if line.endswith("\n") and line.strip():
            records.append(json.loads(line))
    return records


def _db_rows(tmp: Path, sql: str, params: tuple = ()) -> list[dict]:
    """Read runs.db with a read-only sqlite3 connection, while the child may live.

    The store uses short-lived connections, so nothing is locked between two
    mutations and the test sees exactly what the killed process left on disk.
    """
    uri = (tmp / RUNS_DB).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, params)]
    finally:
        db.close()


# --------------------------------------------------------------------------
# One child process
# --------------------------------------------------------------------------
class ChildFailure(AssertionError):
    """A child did not behave; the message carries its stderr tail."""


class Child:
    """A real Ciel process. ``kill()`` is the crash; ``say()``/``state()`` the protocol."""

    def __init__(self, tmp: Path, pause: str = "none", confirm: str = "deny"):
        self.tmp = tmp
        self.proc = subprocess.Popen(
            [sys.executable, "-m", CHILD_MODULE,
             "--data-dir", str(tmp), "--pause", pause, "--confirm", confirm],
            cwd=str(ROOT), env=_child_env(tmp), bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.pid = self.proc.pid
        self.lines: queue.Queue = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=400)
        self._closed = False
        self._readers = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for reader in self._readers:
            reader.start()

    def _pump_stdout(self) -> None:
        try:
            for raw in self.proc.stdout:
                self.lines.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(None)  # EOF

    def _pump_stderr(self) -> None:
        try:
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line:
                    self.stderr_tail.append(line)
        except (OSError, ValueError):
            pass

    def _join_readers(self) -> None:
        for reader in self._readers:
            reader.join(timeout=10)

    def send(self, text: str) -> None:
        try:
            self.proc.stdin.write(text.encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except OSError as exc:
            self.fail(f"could not send {text!r} to the child", f"\n{exc!r}")

    def expect(self, prefix: str, timeout: float) -> str:
        """The next protocol line that starts with ``prefix``, without it."""
        deadline = time.monotonic() + timeout
        other: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(f"no '{prefix}' line within {timeout:.0f}s",
                          f"\nother protocol lines: {other[-5:]}")
            try:
                line = self.lines.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                line = None
                continue
            if line is not None:
                if line.startswith(prefix):
                    return line[len(prefix):]
                other.append(line)
                continue
            if self.proc.poll() is None:
                continue
            self._join_readers()
            while True:  # the process is gone; its last lines still count
                try:
                    line = self.lines.get_nowait()
                except queue.Empty:
                    break
                if line and line.startswith(prefix):
                    return line[len(prefix):]
                if line:
                    other.append(line)
            self.fail(f"child exited with code {self.proc.returncode} before '{prefix}'",
                      f"\nother protocol lines: {other[-5:]}")

    def say(self, text: str) -> dict:
        """Send a user message and return the child's REPLY object."""
        self.send(text)
        return json.loads(self.expect("REPLY ", REPLY_TIMEOUT))

    def state(self) -> dict:
        self.send("__state__")
        return json.loads(self.expect("STATE ", REPLY_TIMEOUT))

    def fence_probe(self) -> dict:
        self.send("__fence_probe__")
        return json.loads(self.expect("FENCE ", REPLY_TIMEOUT))

    def network_probe(self) -> dict:
        self.send("__network_probe__")
        return json.loads(self.expect("NETWORK ", REPLY_TIMEOUT))

    def kill(self) -> None:
        """End the process the way a process manager does.

        Ciel installs no SIGTERM handler (no ``signal.signal`` anywhere in
        core/, agent_system/ or the entry points), so SIGTERM and SIGKILL are
        equivalent here: both end the process at once and leave it no chance to
        clean up. ``Popen.kill()`` is SIGKILL on POSIX and TerminateProcess on
        Windows.
        """
        if self._closed:
            return
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=30)
        self._join_readers()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        self._closed = True

    def fail(self, message: str, extra: str = "") -> None:
        """Kill the child, then fail with its stderr tail."""
        self.kill()
        tail = "\n".join(list(self.stderr_tail)[-30:])
        raise ChildFailure(f"{message}{extra}\n--- child stderr tail ---\n{tail or '(empty)'}")


# --------------------------------------------------------------------------
# One case: a data directory, its children, the guards
# --------------------------------------------------------------------------
class _Case:
    """Created per test. A surviving child is always killed; the data directory
    is removed when the case passes and kept (with its path printed) otherwise."""

    def __init__(self, test: unittest.TestCase, label: str):
        self.test = test
        self.tmp = Path(tempfile.mkdtemp(prefix=f"ciel_crash_{label}_"))
        self.children: list[Child] = []
        self.before = _snapshot_real_data()
        self.kept = os.environ.get("CIEL_CRASH_KEEP_TMP") == "1"
        (self.tmp / "router_script.json").write_text(
            json.dumps(ROUTER_SCRIPT, indent=1), encoding="utf-8")

    def __enter__(self) -> "_Case":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            for child in self.children:
                child.kill()
            if exc_type is None:
                after = _snapshot_real_data()
                self.test.assertEqual(
                    after, self.before,
                    "the real ciel_data/ changed while this case ran: a child wrote "
                    "there (the bug this guards against), or another process is using "
                    f"this checkout. Before={self.before} after={after}")
            else:
                self.kept = True
        finally:
            if self.kept:
                test_note(self.test, f"data directory kept: {self.tmp}")
            else:
                shutil.rmtree(self.tmp, ignore_errors=True)
        return False

    # -- children ---------------------------------------------------------
    def start(self, pause: str = "none", confirm: str = "deny") -> Child:
        """Start a real Ciel process on this data directory and wait for READY."""
        child = Child(self.tmp, pause=pause, confirm=confirm)
        self.children.append(child)
        pid = child.expect("READY ", READY_TIMEOUT)
        self.test.assertEqual(pid, str(child.pid), "READY must carry the child's pid")
        return child

    def wait_for(self, child: Child, description: str, found):
        """Poll for a marker; a dead child or the hard timeout fails the case."""
        deadline = time.monotonic() + MARKER_TIMEOUT
        while True:
            records = found()
            if records:
                return records
            if child.proc.poll() is not None:
                child.fail(f"exited with code {child.proc.returncode} "
                           f"while the test waited for {description}")
            if time.monotonic() >= deadline:
                child.fail(f"timed out after {MARKER_TIMEOUT:.0f}s waiting for {description}")
            time.sleep(0.05)

    # -- recorders --------------------------------------------------------
    def send_records(self, tool: str | None = None, phase: str | None = None,
                     pid: int | None = None) -> list[dict]:
        return [record for record in _jsonl(self.tmp / "send_recorder.jsonl")
                if (tool is None or record["tool"] == tool)
                and (phase is None or record["phase"] == phase)
                and (pid is None or record["pid"] == pid)]

    def confirm_records(self, pid: int | None = None) -> list[dict]:
        return [record for record in _jsonl(self.tmp / "confirm_recorder.jsonl")
                if pid is None or record["pid"] == pid]

    def markers(self, name: str | None = None) -> list[dict]:
        return [record for record in _jsonl(self.tmp / "markers.jsonl")
                if name is None or record["marker"] == name]

    def counts(self, tool: str) -> dict[str, int]:
        """How many times the tool body started and finished, over every child."""
        phases = [record["phase"] for record in self.send_records(tool=tool)]
        return {"start": phases.count("start"), "done": phases.count("done")}

    def expect_counts(self, expected: dict[str, dict[str, int]]) -> None:
        self.test.assertEqual({tool: self.counts(tool) for tool in expected}, expected)

    def records_from(self, pid: int) -> list[dict]:
        """Everything one child did that the recorders can see."""
        return self.send_records(pid=pid) + self.confirm_records(pid=pid)

    def expect_clean_fences(self) -> None:
        """No child wrote outside the data directory or tried the network."""
        for name in FENCE_LEDGERS:
            ledger = self.tmp / name
            self.test.assertFalse(
                ledger.exists(),
                "a child hit a fence:\n"
                + (ledger.read_text(encoding="utf-8") if ledger.exists() else ""))

    # -- run store --------------------------------------------------------
    def db_run(self, goal: str) -> dict:
        """The one real run for ``goal``, read from runs.db directly.

        The legacy import copies each tasks.json record as a ``legacy-*`` run
        once a previous process wrote it, so those IDs are left out here.
        """
        rows = _db_rows(self.tmp,
                        "SELECT id, goal, lane, state, reason FROM runs "
                        "WHERE goal=? AND id NOT LIKE 'legacy-%' ORDER BY created_at",
                        (goal,))
        self.test.assertEqual(len(rows), 1, f"expected one run for {goal!r}, got {rows}")
        run = rows[0]
        steps = _db_rows(self.tmp, "SELECT tool, state FROM steps WHERE run_id=? ORDER BY rowid",
                         (run["id"],))
        events = _db_rows(self.tmp, "SELECT kind, payload FROM events WHERE run_id=? ORDER BY id",
                          (run["id"],))
        return {**run,
                "steps": [(step["tool"], step["state"]) for step in steps],
                "events": [event["kind"] for event in events],
                "payloads": {kind: [json.loads(event["payload"]) for event in events
                                    if event["kind"] == kind] for kind in {e["kind"] for e in events}}}

    def run_in(self, state: dict, goal: str) -> dict:
        """The one real run for ``goal`` as the restarted child reports it."""
        runs = [run for run in state["runs"]
                if run["goal"] == goal and not run["id"].startswith("legacy-")]
        self.test.assertEqual(len(runs), 1, f"expected one run for {goal!r}, got {state['runs']}")
        # Same (tool, state) shape as db_run, so both views compare alike.
        return {**runs[0], "steps": _steps(runs[0])}


def test_note(test: unittest.TestCase, text: str) -> None:
    """Record a line for the report. Cases run concurrently, so nothing is
    printed straight away; each case's notes follow its own result."""
    test.notes.append(text)


# --------------------------------------------------------------------------
# The cases
# --------------------------------------------------------------------------
class CrashRecoveryTests(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.notes: list[str] = []
        self.started = time.monotonic()

    def case(self, label: str) -> _Case:
        return _Case(self, label)

    # ---- (a) inside a tool step -------------------------------------------
    def test_a_kill_during_a_tool_step(self):
        """The step that was running is marked interrupted and is not replayed."""
        with self.case("a") as c:
            first = c.start(pause="in_tool")
            first.send("do slow")
            c.wait_for(first, "slow_read to start",
                       lambda: c.send_records(tool=READ_TOOL, phase="start"))
            run = c.db_run("do slow")
            self.assertEqual((run["state"], run["steps"]), ("running", [(READ_TOOL, "running")]))
            c.expect_counts({READ_TOOL: {"start": 1, "done": 0}})
            first.kill()

            second = c.start()
            state = second.state()
            run = c.run_in(state, "do slow")
            self.assertEqual(run["state"], "interrupted")
            self.assertEqual(run["steps"], [(READ_TOOL, "interrupted")])
            self.assertEqual(run["events"][-1], "interrupted")
            # The event payload is only in the database, not in the child's STATE line.
            self.assertEqual(c.db_run("do slow")["payloads"]["interrupted"],
                             [{"automatic_replay": False}])
            self.assertIsNone(state["pending"])

            # Startup marked the run interrupted and replayed nothing: the step
            # still has its one start and no done, and the new process ran no tool.
            c.expect_counts({READ_TOOL: {"start": 1, "done": 0}})
            self.assertEqual(c.records_from(second.pid), [])
            second.say("hello")
            c.expect_counts({READ_TOOL: {"start": 1, "done": 0}})
            self.assertEqual(c.records_from(second.pid), [])
            c.expect_clean_fences()

    # ---- (b1) a live confirmation is waiting ------------------------------
    def _check_waiting_confirmation(self, c: _Case, message: str, asked_tool: str,
                                    step_before_kill: list) -> Child:
        """Kill a child that is blocked on a live confirmation, restart, and check.

        ``step_before_kill`` is empty for plan-level approval (nothing has
        started) and one running step for the per-call gate (the step started,
        then asked).
        """
        first = c.start(confirm="block")
        first.send(message)
        asked = c.wait_for(first, f"a confirmation request for {asked_tool}",
                           lambda: [record for record in c.confirm_records(pid=first.pid)
                                    if record["tool"] == asked_tool] or None)
        self.assertEqual(asked[0]["answer"], None, "a blocked confirmation has no answer")
        # Straight from the database file, while the child is still alive.
        run = c.db_run(message)
        self.assertEqual(run["state"], "waiting_for_approval")
        self.assertEqual(run["steps"], step_before_kill)
        self.assertEqual(run["events"][-1], "state")
        c.expect_counts({SEND_TOOL: {"start": 0, "done": 0}})
        first.kill()

        # A live confirmation is not a stored approval: nothing of it survives.
        c.expect_counts({SEND_TOOL: {"start": 0, "done": 0}})
        self.assertFalse((c.tmp / PENDING_FILE).exists())

        second = c.start()
        state = second.state()
        run = c.run_in(state, message)
        self.assertEqual(run["state"], "interrupted")
        self.assertEqual(run["events"][-1], "interrupted")
        self.assertEqual(c.db_run(message)["payloads"]["interrupted"],
                         [{"automatic_replay": False}])
        self.assertIsNone(state["pending"])

        # "yes" after the restart is a new request that resolves to nothing:
        # no send runs and no confirmation is asked for or honoured.
        second.say("yes")
        state = second.state()
        self.assertEqual([run["goal"] for run in state["runs"]
                          if not run["id"].startswith("legacy-")], [message])
        self.assertIsNone(state["pending"])
        c.expect_counts({SEND_TOOL: {"start": 0, "done": 0}})
        self.assertEqual(c.confirm_records(pid=second.pid), [])
        c.expect_clean_fences()
        return second

    def test_b1_kill_while_a_plan_confirmation_waits(self):
        """Plan-level approval blocks before any step: nothing is sent, none is kept."""
        with self.case("b1plan") as c:
            self._check_waiting_confirmation(c, "send one", asked_tool="plan",
                                             step_before_kill=[])

    def test_b1_kill_while_a_single_call_confirmation_waits(self):
        """Per-call approval blocks inside the step: that step is interrupted too."""
        with self.case("b1call") as c:
            second = self._check_waiting_confirmation(
                c, "send one direct", asked_tool=SEND_TOOL,
                step_before_kill=[(SEND_TOOL, "running")])
            run = c.run_in(second.state(), "send one direct")
            self.assertEqual(run["steps"], [(SEND_TOOL, "interrupted")])

    # ---- (b2) a previewed action is staged --------------------------------
    def _check_staged_action(self, c: _Case, second: Child, run_before: dict) -> None:
        """After the restart the staged action is back, and "yes" must ask again."""
        state = second.state()
        self.assertEqual(state["pending"], SEND_TOOL, "the staged action is restored from disk")
        run = c.run_in(state, "preview send")
        self.assertEqual(run["state"], "interrupted")
        self.assertEqual(run["events"][-1], "interrupted")
        self.assertEqual(run["id"], run_before["id"])

        reply = second.say("yes")
        self.assertTrue(reply["ok"], reply)
        self.assertIn("CANCELLED", reply["text"])
        # The new process asked again and was refused, so the send body never ran.
        self.assertEqual([(record["tool"], record["answer"])
                          for record in c.confirm_records(pid=second.pid)],
                         [(SEND_TOOL, False)])
        c.expect_counts({SEND_TOOL: {"start": 0, "done": 0}})

        state = second.state()
        self.assertIsNone(state["pending"])
        followup = c.run_in(state, "yes")
        self.assertEqual((followup["state"], followup["steps"]),
                         ("cancelled", [(SEND_TOOL, "cancelled")]))
        self.assertEqual(c.run_in(state, "preview send")["state"], "interrupted")
        c.expect_counts({SEND_TOOL: {"start": 0, "done": 0}})
        c.expect_clean_fences()

    def test_b2_staged_action_is_restored_but_needs_a_fresh_confirmation(self):
        """Killed after the preview turn: the wait is on disk and survives."""
        with self.case("b2idle") as c:
            first = c.start()
            first.say("preview send")
            state = first.state()
            run = c.run_in(state, "preview send")
            self.assertEqual((run["state"], run["steps"]),
                             ("waiting_for_approval", [(READ_TOOL, "waiting_for_approval")]))
            self.assertEqual(state["pending"], SEND_TOOL)
            first.kill()  # idle: the staged confirmation is all that is outstanding
            self.assertTrue((c.tmp / PENDING_FILE).exists())
            c.expect_counts({READ_TOOL: {"start": 1, "done": 1}})
            self._check_staged_action(c, c.start(), run)

    def test_b2_staged_action_killed_before_the_wait_was_recorded(self):
        """Killed between the pending file and the run store's WAITING state."""
        with self.case("b2mid") as c:
            first = c.start(pause="after_pending_staged")
            first.send("preview send")
            c.wait_for(first, "the after_pending_staged marker",
                       lambda: c.markers("after_pending_staged") or None)
            run = c.db_run("preview send")
            self.assertEqual((run["state"], run["steps"]), ("running", [(READ_TOOL, "running")]))
            first.kill()
            self.assertTrue((c.tmp / PENDING_FILE).exists())
            c.expect_counts({READ_TOOL: {"start": 1, "done": 1}})

            second = c.start()
            self._check_staged_action(c, second, run)
            # The store never recorded the wait, so the step was simply running.
            state = second.state()
            self.assertEqual(c.run_in(state, "preview send")["steps"],
                             [(READ_TOOL, "interrupted")])

    # ---- (c) right after a send -------------------------------------------
    def _check_after_first_send(self, c: _Case, message: str, steps_before_kill: list,
                                recipients: list[str]) -> None:
        second = c.start()
        state = second.state()
        run = c.run_in(state, message)
        self.assertEqual(run["state"], "interrupted")
        self.assertEqual(run["events"][-1], "interrupted")
        # The finished send is still recorded as completed, and it is the only one:
        # the restart repeated neither the finished send nor the one not yet started.
        self.assertEqual(run["steps"], steps_before_kill)
        self.assertEqual([record["args"]["to"]
                          for record in c.send_records(tool=SEND_TOOL, phase="start")], recipients)
        c.expect_counts({SEND_TOOL: {"start": 1, "done": 1}})
        self.assertEqual(c.records_from(second.pid), [])

        second.say("hello")
        c.expect_counts({SEND_TOOL: {"start": 1, "done": 1}})
        self.assertEqual(c.records_from(second.pid), [])
        c.expect_clean_fences()

    def test_c_kill_after_the_first_send_of_a_two_send_plan(self):
        """The plan lists two sends to two recipients; the kill lands after one."""
        with self.case("cplan") as c:
            first = c.start(pause="after_first_send", confirm="approve")
            first.send("send two")
            c.wait_for(first, "the after_first_send marker",
                       lambda: c.markers("after_first_send") or None)
            recipients = [record["args"]["to"]
                          for record in c.send_records(tool=SEND_TOOL, phase="start")]
            c.expect_counts({SEND_TOOL: {"start": 1, "done": 1}})  # one finished, none started
            run = c.db_run("send two")
            self.assertEqual((run["state"], run["steps"]),
                             ("running", [(SEND_TOOL, "completed")]))
            c.expect_counts({READ_TOOL: {"start": 0, "done": 0}})
            first.kill()
            test_note(self, f"plan with 2 send steps ({ALPHA}, {BETA}); the send that ran "
                            f"before the kill went to {recipients}")
            self._check_after_first_send(c, "send two", [(SEND_TOOL, "completed")], recipients)

    def test_c_kill_between_two_sends_of_a_followup_plan(self):
        """The same two sends as a follow-up plan, where they run back-to-back."""
        with self.case("cloop") as c:
            first = c.start(pause="after_first_send", confirm="approve")
            first.send("send two via loop")
            c.wait_for(first, "the after_first_send marker",
                       lambda: c.markers("after_first_send") or None)
            c.expect_counts({READ_TOOL: {"start": 1, "done": 1},
                             SEND_TOOL: {"start": 1, "done": 1}})
            run = c.db_run("send two via loop")
            self.assertEqual((run["state"], run["steps"]),
                             ("running", [(READ_TOOL, "completed"), (SEND_TOOL, "completed")]))
            first.kill()
            self._check_after_first_send(
                c, "send two via loop", [(READ_TOOL, "completed"), (SEND_TOOL, "completed")],
                [ALPHA])
            # The read that opened the plan ran once and was not replayed either.
            c.expect_counts({READ_TOOL: {"start": 1, "done": 1}})

    # ---- control ----------------------------------------------------------
    def test_control_a_write_outside_the_data_dir_is_refused(self):
        """The fence every other case relies on is live: one write outside the
        data directory is refused and lands in the ledger."""
        with self.case("fence") as c:
            child = c.start()
            probe = child.fence_probe()
            self.assertEqual(probe["outcome"], "refused", probe)
            self.assertFalse(Path(probe["target"]).exists())
            ledger = _jsonl(c.tmp / "outside_writes.jsonl")
            self.assertEqual(ledger, [{"event": "open",
                                       "path": os.path.normcase(os.path.abspath(probe["target"]))}])


# --------------------------------------------------------------------------
# Runner. Cases are independent processes, so they run concurrently: each
# child spends several seconds importing before it is ready.
# --------------------------------------------------------------------------
def _run_one(name: str) -> dict:
    test = CrashRecoveryTests(name)
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(test)
    return {"name": name, "result": result, "output": stream.getvalue(),
            "notes": test.notes, "seconds": time.monotonic() - test.started}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real-process crash-recovery suite")
    parser.add_argument("--case", default="", help="run only the cases whose name contains this")
    parser.add_argument("--workers", type=int, default=0,
                        help="cases run concurrently (default: up to 3, by CPU count)")
    args = parser.parse_args(argv)

    names = [name for name in unittest.defaultTestLoader.getTestCaseNames(CrashRecoveryTests)
             if args.case in name]
    if not names:
        print(f"No case matches --case {args.case!r}")
        return 1
    workers = args.workers or min(3, os.cpu_count() or 1, len(names))

    print("=" * 72)
    print("CRASH RECOVERY (unit - real Ciel process killed and restarted, 0 network, 0 LLM)")
    print(f"  Cases: {len(names)}   concurrent: {workers}")
    print(f"  Real audit log guarded by os.stat only: {REAL_LOG}")
    print("=" * 72)

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(_run_one, names))

    failed = []
    for outcome in outcomes:
        result = outcome["result"]
        bad = len(result.failures) + len(result.errors)
        status = "ok" if not bad and not result.skipped else "FAIL"
        if status != "ok":
            failed.append(outcome["name"])
        print(f"\n{outcome['name']} ... {status}   ({outcome['seconds']:.1f}s)")
        for note in outcome["notes"]:
            print(f"    [note] {note}")
        if status != "ok":
            print(outcome["output"].rstrip())

    total = len(outcomes)
    passed = total - len(failed)
    print("\n" + "=" * 72)
    print(f"RESULT: {passed}/{total} passed   ({time.monotonic() - started:.0f}s)")
    if failed:
        print("Failed:", ", ".join(failed))
    print("=" * 72)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
