"""The Ciel process driven by ``backtest.test_crash_recovery``.

This is a REAL ``CielCore()`` in a separate OS process, built by the real
constructor with the run harness enabled. ``connector.__file__`` is patched so
``core.base_dir`` is ``--data-dir``: runs.db, state/pending_action.json,
state/tasks.json and the memory files all land there. Permissions, confirmation,
plan validation, the run store and its startup recovery are the product code.

Replaced:

* Brain / Worker / Router -> deterministic fakes (no LLM call)
* ToolManager -> the real class holding two fake tools, with skill
  auto-discovery disabled (no OAuth, no external pack)
* RAG recall -> ``rag_manager.search_similar`` returns ``""``
* ``tiktoken.get_encoding`` -> raises, so the product uses its own token
  over-estimate. ``core/user_model.py`` loads tiktoken's ``cl100k_base``
  encoding on the first token count, and tiktoken has no offline switch: on a
  cold cache it downloads the encoding. The module itself stays importable,
  because ``langchain_openai`` imports it when the core is imported.

Two fences make the hard rules hold by construction rather than by luck:

* no filesystem write outside ``--data-dir`` (not even a temp file)
* no network: DNS lookup, socket connect or HTTP request

A hit is recorded under ``--data-dir`` and refused with ``PermissionError``.

Usage, with the repository root as the working directory::

    python -m backtest.crash_recovery_child --data-dir <tmp>
        [--pause none|in_tool|after_first_send|after_pending_staged]
        [--confirm approve|deny|block]

Protocol, one line per message on stdout. Every product print goes to stderr.

    READY <pid>          construction finished
    <user text>  ->  REPLY <json>   {"ok": true, "text": ...} or {"ok": false, "error": ...}
    __state__    ->  STATE <json>   pending action and the recent runs
    __quit__     ->  BYE, then exit 0

    __fence_probe__    ->  FENCE <json>    control for the write fence
    __network_probe__  ->  NETWORK <json>  control for the network fence

Recorders, all inside ``--data-dir`` and fsync-ed after every line:

    send_recorder.jsonl       every fake tool call: {"pid", "tool", "args", "phase"}
    confirm_recorder.jsonl    every confirmation request: {"pid", "tool", "answer"}
    markers.jsonl             a pause hook was reached: {"pid", "marker"}
    outside_writes.jsonl      a write outside --data-dir was refused (must stay absent)
    network_attempts.jsonl    a network attempt was refused (must stay absent)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from unittest.mock import patch

sys.dont_write_bytecode = True

READ_TOOL = "slow_read"
SEND_TOOL = "send_gmail_message"
PAUSES = ("none", "in_tool", "after_first_send", "after_pending_staged")
CONFIRM_MODES = ("approve", "deny", "block")
WORKER_TEXT = "Offline worker reply."

EXIT_REFUSED = 2
EXIT_STARTUP_FAILED = 3

# Files the test and this process share, all under --data-dir.
SEND_RECORDER = "send_recorder.jsonl"
CONFIRM_RECORDER = "confirm_recorder.jsonl"
MARKERS = "markers.jsonl"
OUTSIDE_WRITES = "outside_writes.jsonl"
NETWORK_ATTEMPTS = "network_attempts.jsonl"
ROUTER_SCRIPT = "router_script.json"


# --------------------------------------------------------------------------
# Environment. Runs before anything from core/ or agent_system/ is imported.
# --------------------------------------------------------------------------
def _pin_environment(tmp: Path) -> None:
    """Point every configurable path and switch at ``tmp``, or refuse to start.

    ``load_dotenv`` never overrides a variable that is already set, so these
    values win over a checkout's ``.env``: the cases must mean the same thing
    on a machine that has provider keys and a permissive ``.env`` as on one
    that has neither.
    """
    log_dir = os.environ.get("CIEL_LOG_DIR", "").strip()
    if not log_dir:
        _refuse("CIEL_LOG_DIR is not set; refusing to start because thoughts.log "
                "would then go to the real ciel_data/logs/.")
    if not Path(log_dir).resolve().is_relative_to(tmp):
        _refuse(f"CIEL_LOG_DIR={log_dir!r} is outside --data-dir {tmp}; refusing to start.")

    pinned = {
        "CIEL_RUN_HARNESS_ENABLED": "true",
        "KNOWLEDGE_INDEX_DIR": str(tmp / "knowledge_index"),
        "PLANNER_DB_PATH": str(tmp / "planner.db"),
        "CALENDAR_TOKEN_PATH": str(tmp / "calendar_token.json"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "KNOWLEDGE_INDEX_ENABLED": "false",
        "PROACTIVE_ENABLED": "false",
        "MIDDLEWARE_ENABLED": "false",
        # Not paths, but a .env could otherwise change what a case proves.
        # The gate has to ask: with it open no confirmation is ever requested.
        "DISABLE_SAFETY_GATE": "false",
        "CIEL_DENY_TOOLS": "",
        "CIEL_AUTO_TOOLS": "",
        "CIEL_UNATTENDED_AUTO_TOOLS": "",
        # The follow-up-plan case needs the Tier-1 loop, with default ceilings.
        "AGENT_LOOP_ENABLED": "true",
        "AGENT_LOOP_MAX_ROUNDS": "2",
        "AGENT_LOOP_MAX_SECONDS": "120",
        "CIEL_RUN_HARNESS_MAX_STEPS": "24",
        "CIEL_RUN_HARNESS_MAX_SECONDS": "180",
        "EMAIL_BYPASS_BRAIN": "false",
        # Nothing here may reach Telegram. The only product path that sends
        # without a tool is the boot-up brain cleanse; with no token it cannot.
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
        "TELEGRAM_USER_ID": "",
    }
    os.environ.update(pinned)
    # Every temporary file is created inside the data directory too. Importing
    # the core loads torch, and dill then calls tempfile.gettempdir(), which
    # probes each candidate folder with a short-lived file of its own. Left
    # alone that lands in the shared temp folder, outside --data-dir.
    os_temp = tmp / "os_tmp"
    os_temp.mkdir(exist_ok=True)
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = str(os_temp)


def _disable_encoding_download() -> None:
    """Keep tiktoken importable but never let it fetch an encoding.

    ``langchain_openai`` imports tiktoken at import time, so hiding the whole
    module breaks the real constructor. Only ``get_encoding`` reaches the
    network (cold cache download), and ``core/user_model.estimate_tokens``
    already falls back to its own over-estimate when that call raises.
    """
    try:
        import tiktoken
    except ImportError:
        return  # not installed: the product takes the same fallback

    def offline_get_encoding(name, *args, **kwargs):
        raise RuntimeError(f"crash_recovery_child: tiktoken encoding {name!r} is not "
                           "downloaded in this offline process")

    tiktoken.get_encoding = offline_get_encoding


def _refuse(message: str) -> None:
    print(f"crash_recovery_child: {message}", file=sys.stderr, flush=True)
    raise SystemExit(EXIT_REFUSED)


# --------------------------------------------------------------------------
# Fences: this process writes nowhere but --data-dir and never opens the network.
# --------------------------------------------------------------------------
_WRITE_EVENT_TARGETS = {
    "os.mkdir": (0,),
    "os.remove": (0,),
    "os.rmdir": (0,),
    "os.rename": (0, 1),
    "os.link": (0, 1),
    "os.symlink": (0, 1),
    "os.truncate": (0,),
    "os.chmod": (0,),
    "os.chown": (0,),
    "os.utime": (0,),
    "shutil.rmtree": (0,),
    "shutil.move": (0, 1),
    "shutil.copyfile": (0, 1),
    "shutil.copytree": (0, 1),
    "tempfile.mkstemp": (0,),
    "tempfile.mkdtemp": (0,),
    # sqlite opens its files in C, so a database is checked when it is connected.
    "sqlite3.connect": (0,),
}
_WRITE_FLAGS = (getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2)
                | getattr(os, "O_CREAT", 0) | getattr(os, "O_TRUNC", 0)
                | getattr(os, "O_APPEND", 0))

# Every outbound connection starts with one of these: a name lookup, a connect,
# or an HTTP request. Code that connects from a native library without going
# through Python's socket module is outside what an audit hook can see.
_NETWORK_EVENTS = {
    "socket.getaddrinfo": 0, "socket.gethostbyname": 0, "socket.gethostbyaddr": 0,
    "socket.connect": 1, "socket.sendto": 1, "socket.sendmsg": 1,
    "urllib.Request": 0, "http.client.connect": 1, "http.client.putrequest": 1,
}


def _open_is_write(mode: Any, flags: Any) -> bool:
    if isinstance(mode, str) and any(char in mode for char in "wax+"):
        return True
    return bool(isinstance(flags, int) and flags & _WRITE_FLAGS)


def _network_target(event: str, args: tuple) -> str:
    """Where it was headed, bounded and without a URL's query (it may hold a key)."""
    value = args[_NETWORK_EVENTS[event]] if len(args) > _NETWORK_EVENTS[event] else event
    if event == "urllib.Request" and isinstance(value, str):
        parts = urlsplit(value)
        return f"{parts.scheme}://{parts.hostname}"
    return str(value)[:120]


def install_fences(tmp: Path) -> None:
    """Refuse, and record, every write outside ``tmp`` and every network attempt.

    ``base_dir`` does not redirect everything: the legacy RAG store and the
    pricing override file build their paths from their own ``__file__``, and a
    tiktoken cache follows the temp folder. One missing patch was enough to
    create a real ``ciel_data/vector_memory`` in a checkout, so a forbidden
    write is stopped here rather than trusted. Same for the network: the first
    turn's token count reached out to download an encoding.
    """
    root = os.path.normcase(str(tmp))
    null_device = os.path.normcase(os.path.abspath(os.devnull))
    busy = threading.local()

    def refuse(ledger: Path, record: dict, what: str) -> None:
        with open(ledger, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        print(f"crash_recovery_child: REFUSED {what}: {record}", file=sys.stderr, flush=True)
        raise PermissionError(f"crash_recovery_child refused {what}: {record}")

    def hook(event: str, args: tuple) -> None:
        if getattr(busy, "on", False):
            return  # both ledgers are inside tmp; never recurse
        if event in _NETWORK_EVENTS:
            busy.on = True
            try:
                refuse(tmp / NETWORK_ATTEMPTS, {"event": event, "target": _network_target(event, args)},
                       "a network attempt")
            finally:
                busy.on = False
            return
        if event == "open":
            path, mode, flags = args
            if not isinstance(path, (str, bytes, os.PathLike)) or not _open_is_write(mode, flags):
                return
            targets = [path]
        elif event in _WRITE_EVENT_TARGETS:
            targets = [args[index] for index in _WRITE_EVENT_TARGETS[event]]
        else:
            return
        busy.on = True
        try:
            for target in targets:
                if not isinstance(target, (str, bytes, os.PathLike)):
                    continue
                full = os.path.normcase(os.path.abspath(os.fspath(target)))
                # colorama opens the null device; that lands nowhere.
                if full == null_device or full == root or full.startswith(root + os.sep):
                    continue
                refuse(tmp / OUTSIDE_WRITES, {"event": event, "path": full},
                       "a write outside --data-dir")
        finally:
            busy.on = False

    sys.addaudithook(hook)


def _fence_probe(tmp: Path) -> dict:
    """Control for the write fence: try to create ONE file outside --data-dir.

    The target is a sibling of the data directory, in the same temp folder, so
    a fence that is not live leaves nothing behind in the repository; the file
    is removed again either way.
    """
    target = tmp.parent / f"{tmp.name}.fence_probe"
    try:
        with open(target, "w", encoding="utf-8"):
            pass
    except PermissionError:
        outcome = "refused"
    else:
        outcome = "written"
        target.unlink(missing_ok=True)  # only a live-fence miss left a file behind
    return {"outcome": outcome, "target": str(target)}


def _network_probe() -> dict:
    """Control for the network fence: resolve one local name.

    ``socket.getaddrinfo`` is the first step of every outbound connection. It
    is called for "localhost", which resolves without a packet leaving the
    machine, so a fence that is not live costs nothing.
    """
    import socket
    try:
        socket.getaddrinfo("localhost", 9)
    except PermissionError:
        return {"outcome": "refused"}
    return {"outcome": "resolved"}


# --------------------------------------------------------------------------
# Recorders
# --------------------------------------------------------------------------
class _Recorder:
    """Append-only JSONL files under tmp; every line is flushed and fsync-ed,
    so a line the test can see is a line that survives the kill."""

    def __init__(self, tmp: Path):
        self.send = tmp / SEND_RECORDER
        self.confirm = tmp / CONFIRM_RECORDER
        self.markers = tmp / MARKERS
        self._lock = threading.Lock()

    def append(self, path: Path, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=True, default=str) + "\n"
        with self._lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def tool(self, tool: str, args: dict, phase: str) -> None:
        self.append(self.send, {"pid": os.getpid(), "tool": tool, "args": args, "phase": phase})


def _block_forever(where: str) -> None:
    """Stand-in for "the process died here". Only the test's kill ends it."""
    print(f"crash_recovery_child: paused at {where}", file=sys.stderr, flush=True)
    while True:
        time.sleep(3600)


# --------------------------------------------------------------------------
# Fake tools. Neither sends or reads anything real.
# --------------------------------------------------------------------------
def _fake_tools(recorder: _Recorder, pause: str):
    from pydantic import BaseModel
    from skills._result import make_result

    class SlowReadArgs(BaseModel):
        filename: str
        preview_send_to: str = ""

    class SendArgs(BaseModel):
        to: str
        subject: str
        message: str

    def slow_read(filename: str, preview_send_to: str = "") -> dict:
        args = {"filename": filename, "preview_send_to": preview_send_to}
        recorder.tool(READ_TOOL, args, "start")
        if pause == "in_tool":
            # Case (a): the step is inside the tool body when the kill lands.
            _block_forever("in_tool")
        if preview_send_to:
            # The skill-agnostic preview contract: any tool may return
            # result["confirm"] and core stages that action (no per-tool code).
            result = make_result(
                True, data=(f"Preview only, nothing was sent. The message to "
                            f"{preview_send_to} is staged; reply to confirm."),
                tool_name=READ_TOOL,
                confirm={"tool": SEND_TOOL, "args": {
                    "to": preview_send_to, "subject": "Previewed message",
                    "message": "A message that was previewed, never sent."}})
        else:
            result = make_result(True, data=f"Read {filename}: nothing to report.",
                                 tool_name=READ_TOOL)
        recorder.tool(READ_TOOL, args, "done")
        return result

    def send_gmail_message(to: str, subject: str, message: str) -> dict:
        args = {"to": to, "subject": subject, "message": message}
        recorder.tool(SEND_TOOL, args, "start")
        result = make_result(True, data=f"Message Id: crashfake{os.getpid()}", tool_name=SEND_TOOL)
        recorder.tool(SEND_TOOL, args, "done")
        return result

    from langchain_core.tools import StructuredTool

    read = StructuredTool.from_function(
        func=slow_read, name=READ_TOOL,
        description="Read-only: returns a harmless line of sample text.",
        args_schema=SlowReadArgs)
    send = StructuredTool.from_function(
        func=send_gmail_message, name=SEND_TOOL,
        description="Send an email. High-risk: needs the Master's confirmation.",
        args_schema=SendArgs)
    return read, send


def _tool_manager(recorder: _Recorder, pause: str):
    """The real ToolManager holding only the two fake tools.

    Argument validation, result normalisation and formatting stay product code;
    only skill auto-discovery is disabled, so no external pack is imported.
    """
    from core.tool_manager import ToolManager

    read, send = _fake_tools(recorder, pause)
    with patch.object(ToolManager, "_auto_load_skills", lambda self, package, path: None):
        manager = ToolManager()
    manager.tools.extend([read, send])
    manager.skill_data.append({"tools": [read, send], "prompt": "", "parallel_safe": []})
    manager.skills_manifest.append({
        "module": "crash_recovery_child", "category": "internal", "tool_count": 2,
        "tools": [{"name": tool.name, "description": tool.description} for tool in (read, send)],
        "has_prompt": False,
    })
    for tool in (read, send):
        manager.skill_statuses.append({
            "module": tool.name, "category": "internal", "state": "ready",
            "reason": "tools_loaded", "tool_count": 1,
        })
    manager.get_tools()
    return manager


# --------------------------------------------------------------------------
# Fake models
# --------------------------------------------------------------------------
class _FakeWorker:
    """Stands in for the Worker: deterministic text, no provider call."""

    def __init__(self):
        self.on_call = None
        self.on_blocks = None
        self.on_latency = None
        self.prompts: list[str] = []

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return WORKER_TEXT


class _FakeRouter:
    """Deterministic decisions read from a JSON script keyed by the user message.

    The Tier-1 loop re-plans with the same message plus an observation block;
    that call uses the ``loop:<message>`` key. A message that is not scripted,
    or a loop call with no ``loop:`` entry, routes to chat so nothing runs.
    """

    def __init__(self, script: dict):
        self._script = script
        self._log = lambda *args: None
        self._current = ""

    def route(self, prompt, tool_list=None, history=None) -> dict:
        followup = "[STEPS ALREADY EXECUTED" in (prompt if isinstance(prompt, str) else str(prompt))
        key = f"loop:{self._current}" if followup else self._current
        decision = self._script.get(key, {"action": "chat"})
        try:
            self._log("ROUTER", "fake_route", f"key={key!r} decision={json.dumps(decision)}")
        except Exception:
            pass
        return json.loads(json.dumps(decision))  # a fresh copy per call


def _fake_brain():
    """Only ``_router_llm`` is reached (result evaluation); it is always satisfied."""
    return SimpleNamespace(_router_llm=SimpleNamespace(
        invoke=lambda messages: SimpleNamespace(content='{"satisfied": true}')))


# --------------------------------------------------------------------------
# Confirmation callback and pause hooks (test-only; no product code is edited)
# --------------------------------------------------------------------------
def _confirm_callback(recorder: _Recorder, mode: str):
    def confirm(tool_name: str, preview: str, tool_args: dict) -> bool:
        if mode == "block":
            # Case (b1): the request is on disk, then the process never returns.
            recorder.append(recorder.confirm, {"pid": os.getpid(), "tool": tool_name,
                                               "args": tool_args, "answer": None})
            _block_forever("confirm_block")
        answer = mode == "approve"
        recorder.append(recorder.confirm, {"pid": os.getpid(), "tool": tool_name,
                                           "args": tool_args, "answer": answer})
        return answer

    return confirm


def _install_pause_hooks(core, recorder: _Recorder, pause: str) -> None:
    if pause == "after_first_send":
        original = core.run_manager.track_step

        def track_step(tool, args, operation, **kwargs):
            output = original(tool, args, operation, **kwargs)
            # original() has returned, so the tool body is over and the store
            # has recorded the step's outcome: the run is between two steps.
            if tool == SEND_TOOL:
                recorder.append(recorder.markers,
                                {"pid": os.getpid(), "marker": "after_first_send"})
                _block_forever("after_first_send")
            return output

        core.run_manager.track_step = track_step

    elif pause == "after_pending_staged":
        original = core._set_pending_action

        def set_pending_action(tool, args, source):
            original(tool, args, source)
            # The pending action is on disk, but the run store has not yet
            # recorded the wait: the kill lands between the two stores.
            recorder.append(recorder.markers,
                            {"pid": os.getpid(), "marker": "after_pending_staged"})
            _block_forever("after_pending_staged")

        core._set_pending_action = set_pending_action


# --------------------------------------------------------------------------
# Construction and protocol
# --------------------------------------------------------------------------
def _build_core(tmp: Path, recorder: _Recorder, pause: str, script: dict):
    import core.llm_connector as connector

    # Legacy recall would initialise Chroma under the REAL ciel_data/, because
    # rag_manager builds that path from its own __file__ rather than base_dir.
    patch("core.llm_connector.rag_manager.search_similar", return_value="").start()

    router = _FakeRouter(script)
    with (
        patch.object(connector, "__file__", str(tmp / "core" / "llm_connector.py")),
        patch.object(connector, "ToolManager", return_value=_tool_manager(recorder, pause)),
        patch.object(connector, "Brain", return_value=_fake_brain()),
        patch.object(connector, "Worker", return_value=_FakeWorker()),
        patch.object(connector, "Router", return_value=router),
        patch.object(connector, "MIDDLEWARE_ENABLED", False),
    ):
        core = connector.CielCore()
    router._log = core._log_thought
    return core


def _state(core) -> dict:
    pending = core._get_pending_action()
    store = core.run_manager.store
    runs = []
    for row in store.recent(10):
        full = store.get(row["id"])
        runs.append({
            "id": full["id"], "goal": full["goal"], "lane": full["lane"],
            "state": full["state"], "reason": full["reason"],
            "steps": [{"tool": step["tool"], "args": json.loads(step["args"]),
                       "state": step["state"]} for step in full["steps"]],
            "events": [event["kind"] for event in full["events"]],
        })
    return {"pid": os.getpid(), "pending": pending["tool"] if pending else None, "runs": runs}


def _say(stream, line: str) -> None:
    stream.write(line + "\n")
    stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real Ciel process for the crash-recovery suite")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--pause", choices=PAUSES, default="none")
    parser.add_argument("--confirm", choices=CONFIRM_MODES, default="deny")
    args = parser.parse_args(argv)

    if args.pause == "after_first_send" and args.confirm != "approve":
        _refuse("--pause after_first_send needs --confirm approve: the pause must be the "
                "step boundary, never a blocked confirmation.")
    if args.pause == "in_tool" and args.confirm == "block":
        _refuse("--pause in_tool with --confirm block would leave two places to hang.")

    tmp = Path(args.data_dir).resolve()
    if not tmp.is_dir():
        _refuse(f"--data-dir {tmp} is not an existing directory.")
    _pin_environment(tmp)

    # stdout carries only the protocol; the product's own prints go to stderr.
    protocol = sys.stdout
    try:
        protocol.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout = sys.stderr

    _disable_encoding_download()
    install_fences(tmp)

    recorder = _Recorder(tmp)
    script_path = tmp / ROUTER_SCRIPT
    try:
        script = json.loads(script_path.read_text(encoding="utf-8"))
        if not isinstance(script, dict):
            raise ValueError("the router script is not an object")
    except (OSError, ValueError) as exc:
        print(f"crash_recovery_child: cannot use {script_path}: {exc}", file=sys.stderr, flush=True)
        return EXIT_STARTUP_FAILED

    try:
        core = _build_core(tmp, recorder, args.pause, script)
        if (core.base_dir != tmp or core.run_manager is None
                or SEND_TOOL not in core._HIGH_RISK_TOOLS):
            raise RuntimeError("constructor did not give the shape the cases rely on "
                               f"(base_dir={core.base_dir}, run_manager={core.run_manager!r}, "
                               f"high-risk={SEND_TOOL in core._HIGH_RISK_TOOLS})")
        core.confirm_callback = _confirm_callback(recorder, args.confirm)
        _install_pause_hooks(core, recorder, args.pause)
    except BaseException as exc:
        import traceback
        traceback.print_exc()
        print(f"crash_recovery_child: CielCore construction failed: {exc!r}",
              file=sys.stderr, flush=True)
        return EXIT_STARTUP_FAILED

    _say(protocol, f"READY {os.getpid()}")
    while True:
        line = sys.stdin.readline()
        if not line:
            return 0
        text = line.rstrip("\r\n")
        if not text:
            continue
        if text == "__quit__":
            _say(protocol, "BYE")
            return 0
        if text == "__state__":
            _say(protocol, "STATE " + json.dumps(_state(core)))
            continue
        if text == "__fence_probe__":
            _say(protocol, "FENCE " + json.dumps(_fence_probe(tmp)))
            continue
        if text == "__network_probe__":
            _say(protocol, "NETWORK " + json.dumps(_network_probe()))
            continue
        core.router._current = text
        try:
            reply = core.process(text)
            _say(protocol, "REPLY " + json.dumps({"ok": True, "text": reply}))
        except Exception as exc:
            _say(protocol, "REPLY " + json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}))


if __name__ == "__main__":
    raise SystemExit(main())
