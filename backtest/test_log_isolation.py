"""Guard: a test run must never write to the real audit log.

``thoughts.log`` holds real prompts, tool results, and email bodies. The path comes
from ``agent_system/log_paths.py`` (``CIEL_LOG_DIR``, resolved on every call) and every
writer asks for it per write, so a redirect is honored even after ``core`` is imported.
``backtest/run_all.py`` points each child suite at a fresh temporary directory, and a
suite that builds the core redirects again itself when run alone
(``backtest._log_isolation._isolate_logs()`` in its ``__main__``/``main()`` entry, or
once per pytest session from ``backtest/conftest.py``). This suite keeps that contract
from quietly regressing:

  1. sentinel checks: hand a child a synthetic ``thoughts.log`` through
     ``CIEL_LOG_DIR``, run the real runner (``run_all --suite quality_guards``) and the
     standalone suite, and assert the sentinel's bytes, size and ``mtime_ns`` are
     untouched while the redirected log received entries;
  2. check how ``agent_system.config`` resolves the variable (set and unset);
  3. call the core log-writer once with a redirect applied after ``core`` was imported;
  4. check that every suite which builds the core isolates itself at its entry;
  5. assert the real path is unchanged.

The real log is never opened, read, or copied here, and ``CIEL_LOG_DIR`` is never
pointed at it.

Run from the Ciel 2.0 directory:
    python -m backtest.test_log_isolation
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
REAL_LOG = ROOT / "ciel_data" / "logs" / "thoughts.log"
# The suite exercised with a redirected log. It builds real CielCore instances, is in
# the unit tier, and disables the external tool packs itself, so it passes offline
# whether or not run_all prepared the environment.
CORE_SUITE = "backtest.test_quality_guards"
CORE_SUITE_NAME = "quality_guards"  # its name in run_all's SUITES, for `run_all --suite`
# Same prefix as backtest/run_all.py, so both kinds of directory are recognizable.
TEMP_PREFIX = "ciel_test_logs_"
ENTRY_HEADER_RE = re.compile(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] \[")
RESULT_RE = re.compile(r"RESULT:\s*(\d+)/(\d+)\s*passed")
# Where a suite wrote: its own line from _isolate_logs(), or run_all's echo of it (the
# streamed tail of a long suite no longer contains the original).
ISOLATION_LINE_RE = re.compile(
    r"^(?:\[log isolation\] thoughts\.log -> |\s*Suite audit log:\s*)(.+?)\s*$", re.MULTILINE
)
RUNNER_AUDIT_RE = re.compile(r"^\s*Audit log:\s*(.+?)\s*$", re.MULTILINE)
RUNNER_TOTAL_RE = re.compile(r"TOTAL:\s*(\d+) PASS / (\d+) FAIL out of (\d+) suites")
# A synthetic audit log that no test has any reason to write to.
SENTINEL_BYTES = (
    b"[2000-01-01 00:00:00] [TEST] [SENTINEL]\n"
    b"synthetic thoughts.log: a test run must leave it byte-for-byte identical\n"
    + b"-" * 60 + b"\n"
)
# Pinned mtime (2000-01-01 UTC): older than any clock tick a child could rewrite it in.
SENTINEL_MTIME = 946684800

# This process never imports core; every probe runs in a child that receives exactly
# the environment being tested.
_CONFIG_PROBE = """
import json, os
from agent_system import config
print(json.dumps({
    "log_dir": str(config.LOG_DIR),
    "thoughts": str(config.THOUGHTS_LOG_PATH),
    "env": os.environ.get("CIEL_LOG_DIR", "").strip(),
}))
"""
_WRITER_PROBE = """
import os, sys, threading
from core.llm_connector import CielCore
# core is imported: agent_system.config has already resolved the inherited
# CIEL_LOG_DIR. Redirect only now. No clients and no tool packs run, so this stays
# offline.
os.environ["CIEL_LOG_DIR"] = sys.argv[2]
core = CielCore.__new__(CielCore)
core._log_lock = threading.RLock()
core._log_thought("TEST", "LOG_ISOLATION_PROBE", sys.argv[1])
"""

_passed, _failed = 0, []
_scratch: list[Path] = []


def check(name, cond, detail=""):
    global _passed
    if cond:
        _passed += 1
        print(f"  PASS  {name}")
    else:
        _failed.append(name)
        print(f"  FAIL  {name}" + (f"  -- {detail}" if detail else ""))


def _scratch_dir() -> Path:
    """A fresh temp dir for one probe; removed only when the whole suite passes."""
    path = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    _scratch.append(path)
    return path


def _keep_for_cleanup(path: Path) -> None:
    """A ciel_test_logs_* dir a child created directly under the temp dir: removed on pass."""
    resolved, temp_root = path.resolve(), Path(tempfile.gettempdir()).resolve()
    if resolved.parent == temp_root and resolved.name.startswith(TEMP_PREFIX):
        _scratch.append(resolved)


def _snapshot(path: Path) -> tuple[bool, int, int]:
    """(exists, size, mtime_ns) of the real log. os.stat only: its bytes are never read."""
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return (False, 0, 0)
    return (True, stat.st_size, stat.st_mtime_ns)


def _fingerprint(path: Path) -> tuple[bytes, int, int] | None:
    """(bytes, size, mtime_ns) of a temp log. Never called on the real log."""
    if not path.exists():
        return None
    stat = os.stat(path)
    return path.read_bytes(), stat.st_size, stat.st_mtime_ns


def _describe(mark) -> str:
    if mark is None:
        return "missing"
    return f"size={mark[1]} mtime_ns={mark[2]}"


def _sentinel() -> tuple[Path, Path, tuple[bytes, int, int]]:
    """(dir, log, fingerprint) of a synthetic thoughts.log a child inherits as CIEL_LOG_DIR."""
    sentinel_dir = _scratch_dir()
    sentinel_log = sentinel_dir / "thoughts.log"
    sentinel_log.write_bytes(SENTINEL_BYTES)
    os.utime(sentinel_log, (SENTINEL_MTIME, SENTINEL_MTIME))
    return sentinel_dir, sentinel_log, _fingerprint(sentinel_log)


def _run(cmd: list[str], log_dir: str | None) -> tuple[int, str]:
    """Run a child with CIEL_LOG_DIR set to ``log_dir``, or removed when ``None``."""
    env = os.environ.copy()
    if log_dir is None:
        env.pop("CIEL_LOG_DIR", None)
    else:
        env["CIEL_LOG_DIR"] = log_dir
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=600,
        )
    except subprocess.TimeoutExpired:
        return -1, "child timed out after 600s"
    out = proc.stdout or ""
    if proc.stderr:
        out += "\n" + proc.stderr
    return proc.returncode, out


def _tail(out: str, lines: int = 15) -> str:
    return "\n".join(out.strip().splitlines()[-lines:])


def _last_json(out: str) -> dict | None:
    for line in reversed(out.splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def _count_entries(path: Path) -> int:
    """Audit entries in a temp log, by header line. Never called on the real log."""
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
               if ENTRY_HEADER_RE.match(line))


def check_sentinel(what: str, sentinel_dir: Path, before: tuple[bytes, int, int], out: str,
                   runner_dir: Path | None = None) -> None:
    """Assert the sentinel a child inherited is untouched and the entries went elsewhere.

    ``before`` is the sentinel's fingerprint taken right after it was written. ``out``
    is the child's output. ``runner_dir`` is run_all's own fresh directory, the
    fallback when the child printed no isolation line.
    """
    after = _fingerprint(sentinel_dir / "thoughts.log")
    check(
        f"{what}: the inherited thoughts.log is untouched (bytes, size, mtime_ns)",
        after is not None and after == before and before[0] == SENTINEL_BYTES,
        f"before={_describe(before)} after={_describe(after)}",
    )
    redirect = ISOLATION_LINE_RE.search(out)
    redirected = Path(redirect.group(1)) if redirect else runner_dir
    entries = _count_entries(redirected / "thoughts.log") if redirected else 0
    check(
        f"{what}: audit entries went to a redirected log, not the inherited one",
        redirected is not None
        and redirected.resolve() != sentinel_dir.resolve()
        and entries > 0,
        f"redirected={redirected} entries={entries}\n{_tail(out)}",
    )
    if runner_dir is not None:
        # The directory run_all hands its child is an inherited value too.
        check(
            f"{what}: the suite replaces even the directory run_all gave it",
            redirected is not None and redirected.resolve() != runner_dir.resolve(),
            f"run_all={runner_dir} redirected={redirected}",
        )
    for path in (redirected, runner_dir):
        if path is not None:
            _keep_for_cleanup(path)


def check_standalone_sentinel() -> None:
    print(f"\n[1a] Standalone {CORE_SUITE} with CIEL_LOG_DIR pointing at a sentinel log")
    sentinel_dir, _, before = _sentinel()
    code, out = _run([sys.executable, "-m", CORE_SUITE], str(sentinel_dir))
    match = RESULT_RE.search(out)
    check(
        f"{CORE_SUITE} passes",
        code == 0 and match is not None
        and match.group(1) == match.group(2) and int(match.group(2)) > 0,
        f"exit={code}, result={match.group(0) if match else 'no RESULT line'}\n{_tail(out)}",
    )
    check_sentinel("standalone suite", sentinel_dir, before, out)


def check_runner_sentinel() -> None:
    """The real runner, scoped to one suite so it cannot recurse into this guard."""
    print(f"\n[1b] Real runner: run_all --suite {CORE_SUITE_NAME}, CIEL_LOG_DIR pointing at a sentinel log")
    sentinel_dir, _, before = _sentinel()
    code, out = _run([sys.executable, "-m", "backtest.run_all", "--suite", CORE_SUITE_NAME],
                     str(sentinel_dir))
    total, audit = RUNNER_TOTAL_RE.search(out), RUNNER_AUDIT_RE.search(out)
    check(
        f"run_all --suite {CORE_SUITE_NAME} runs that one suite and passes",
        code == 0 and total is not None and total.groups() == ("1", "0", "1") and audit is not None,
        f"exit={code}, summary={total.group(0) if total else 'no TOTAL line'}\n{_tail(out)}",
    )
    runner_dir = Path(audit.group(1)) if audit else None
    check_sentinel("run_all", sentinel_dir, before, out, runner_dir)


def check_config_resolution() -> None:
    print("\n[2] agent_system.config path resolution (path comparison only, no file IO)")
    default = ROOT / "ciel_data" / "logs" / "thoughts.log"

    log_dir = _scratch_dir()
    code, out = _run([sys.executable, "-c", _CONFIG_PROBE], str(log_dir))
    probe = _last_json(out)
    inside = (
        probe is not None and code == 0
        and Path(probe["thoughts"]).resolve() == (log_dir / "thoughts.log").resolve()
        and Path(probe["log_dir"]).resolve() == log_dir.resolve()
    )
    check("CIEL_LOG_DIR=<tmp> -> THOUGHTS_LOG_PATH is inside <tmp>", inside,
          f"exit={code}, probe={probe}\n{_tail(out)}")

    code, out = _run([sys.executable, "-c", _CONFIG_PROBE], None)
    probe = _last_json(out)
    expected, note = default, ""
    if probe and probe["env"]:
        # A .env in this checkout supplies the variable even when the shell does not.
        base = Path(probe["env"]).expanduser()
        expected = (base if base.is_absolute() else ROOT / base) / "thoughts.log"
        note = f" (CIEL_LOG_DIR={probe['env']!r} comes from .env)"
    check(
        "CIEL_LOG_DIR unset -> default <root>/ciel_data/logs/thoughts.log" + note,
        probe is not None and code == 0 and Path(probe["thoughts"]) == expected,
        f"exit={code}, probe={probe}, expected={expected}\n{_tail(out)}",
    )


def check_core_writer() -> None:
    print("\n[3] Core log-writer redirected after core was imported (offline, no LLM)")
    inherited_dir, late_dir = _scratch_dir(), _scratch_dir()
    nonce = os.urandom(8).hex()
    code, out = _run([sys.executable, "-c", _WRITER_PROBE, nonce, str(late_dir)], str(inherited_dir))
    late_log = late_dir / "thoughts.log"
    text = late_log.read_text(encoding="utf-8", errors="replace") if late_log.exists() else ""
    check(
        "the entry landed in the directory set after import",
        code == 0 and "[TEST] [LOG_ISOLATION_PROBE]" in text and nonce in text,
        f"exit={code}, log={'missing' if not late_log.exists() else 'written'}\n{_tail(out)}",
    )
    check(
        "nothing landed in the inherited directory",
        not (inherited_dir / "thoughts.log").exists(),
        f"{inherited_dir / 'thoughts.log'} was created",
    )


def _is_isolate_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "_isolate_logs")


def _is_main_guard(node: ast.AST) -> bool:
    """`if __name__ == "__main__":` at module level."""
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    left, comparators = node.test.left, node.test.comparators
    return (isinstance(left, ast.Name) and left.id == "__name__"
            and any(isinstance(c, ast.Constant) and c.value == "__main__" for c in comparators))


def _isolates_at_entry(tree: ast.Module) -> bool:
    """_isolate_logs() runs without a test calling it first.

    Accepted places: a ``__main__`` block, or a function such as ``main()`` that a
    ``__main__`` block calls. A module-level call is rejected: it would be an import-time
    side effect that breaks in-process pytest collection.
    """
    main_blocks = [node for node in tree.body if _is_main_guard(node)]
    entry_names = {name.id for block in main_blocks for name in ast.walk(block)
                   if isinstance(name, ast.Name)}
    for stmt in tree.body:
        is_entry_function = (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in entry_names
        )
        reaches_entry = stmt in main_blocks or is_entry_function
        if reaches_entry and any(_is_isolate_call(node) for node in ast.walk(stmt)):
            return True
    return False


def check_standalone_coverage() -> None:
    """A suite run on its own gets no CIEL_LOG_DIR from run_all; it must ask for one."""
    print("\n[4] Suites that build the core isolate themselves when run alone")
    constructors = {"CielCore", "AgentLoop", "LLMConnector"}
    missing, unparseable = [], []
    for path in sorted((ROOT / "backtest").glob("test_*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            unparseable.append(f"{path.name} ({type(exc).__name__})")
            continue
        builds_core = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                # X.__new__(X) skips __init__, so it loads nothing and writes nothing.
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if name in constructors:
                    builds_core = True
        if builds_core and not _isolates_at_entry(tree):
            missing.append(path.name)
    check(
        "every backtest suite that constructs CielCore/AgentLoop calls _isolate_logs() "
        "in its __main__/main() entry, not at import",
        not missing and not unparseable,
        (f"missing _isolate_logs() at the entry: {', '.join(missing)}; " if missing else "")
        + (f"unparseable: {', '.join(unparseable)}" if unparseable else ""),
    )


def main() -> int:
    print("=" * 72)
    print("LOG ISOLATION (unit — test runs never write to the real audit log)")
    print("=" * 72)
    print(f"  Real audit log: {REAL_LOG}")

    before = _snapshot(REAL_LOG)
    print(f"  Before: exists={before[0]} size={before[1]} mtime_ns={before[2]}")

    check_standalone_sentinel()
    check_runner_sentinel()
    check_config_resolution()
    check_core_writer()
    check_standalone_coverage()

    print("\n[5] Real audit log after all of the above")
    after = _snapshot(REAL_LOG)
    print(f"  After:  exists={after[0]} size={after[1]} mtime_ns={after[2]}")
    check(
        "the real audit log is unchanged",
        after == before,
        "a test wrote to it (the bug this suite guards against), or a live Ciel process "
        f"was writing at the same time. Before={before} after={after}",
    )

    if not _failed:
        # Keep the scratch logs only when something failed and they may explain it.
        for path in _scratch:
            shutil.rmtree(path, ignore_errors=True)

    total = _passed + len(_failed)
    print("\n" + "=" * 72)
    print(f"RESULT: {_passed}/{total} passed")
    if _failed:
        print("Failed:", ", ".join(_failed))
    print("=" * 72)
    return 0 if not _failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
