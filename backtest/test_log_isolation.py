"""Guard: a test run must never write to the real audit log.

``thoughts.log`` holds real prompts, tool results, and email bodies. Every writer and
reader now takes its path from ``agent_system.config`` (``CIEL_LOG_DIR``), and
``backtest/run_all.py`` points each child suite at a fresh temporary directory. This
suite keeps that contract from quietly regressing:

  1. snapshot the real default log path with ``os.stat`` only;
  2. run an existing unit suite that builds ``CielCore`` with ``CIEL_LOG_DIR`` set;
  3. check how ``agent_system.config`` resolves the variable (set and unset);
  4. call the core log-writer once with ``CIEL_LOG_DIR`` set;
  5. check that every suite which builds the core isolates itself when run alone;
  6. assert the real path is unchanged.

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
# Same prefix as backtest/run_all.py, so both kinds of directory are recognizable.
TEMP_PREFIX = "ciel_test_logs_"
ENTRY_HEADER_RE = re.compile(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] \[")
RESULT_RE = re.compile(r"RESULT:\s*(\d+)/(\d+)\s*passed")

# This process never imports core: config reads CIEL_LOG_DIR once at import time, so
# every probe runs in a child that receives exactly the environment being tested.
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
import sys, threading
from core.llm_connector import CielCore
# No clients and no tool packs: only the log writer runs, so this stays offline.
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


def _snapshot(path: Path) -> tuple[bool, int, int]:
    """(exists, size, mtime_ns) of the real log. os.stat only: its bytes are never read."""
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return (False, 0, 0)
    return (True, stat.st_size, stat.st_mtime_ns)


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


def check_suite_subprocess() -> None:
    print(f"\n[1] Unit suite {CORE_SUITE} with CIEL_LOG_DIR pointing at a temp dir")
    log_dir = _scratch_dir()
    code, out = _run([sys.executable, "-m", CORE_SUITE], str(log_dir))
    match = RESULT_RE.search(out)
    check(
        f"{CORE_SUITE} passes with the redirected log",
        code == 0 and match is not None
        and match.group(1) == match.group(2) and int(match.group(2)) > 0,
        f"exit={code}, result={match.group(0) if match else 'no RESULT line'}\n{_tail(out)}",
    )
    entries = _count_entries(log_dir / "thoughts.log")
    check(
        "the suite's audit entries landed in the temp dir",
        entries > 0,
        f"{log_dir / 'thoughts.log'} holds {entries} entries",
    )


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
    print("\n[3] Core log-writer with CIEL_LOG_DIR pointing at a temp dir (offline, no LLM)")
    log_dir = _scratch_dir()
    nonce = os.urandom(8).hex()
    code, out = _run([sys.executable, "-c", _WRITER_PROBE, nonce], str(log_dir))
    log_file = log_dir / "thoughts.log"
    text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
    check(
        "the entry landed in <tmp>/thoughts.log",
        code == 0 and "[TEST] [LOG_ISOLATION_PROBE]" in text and nonce in text,
        f"exit={code}, log={'missing' if not log_file.exists() else 'written'}\n{_tail(out)}",
    )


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
        isolates = any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "_isolate_logs"
            for node in ast.walk(tree)
        )
        if builds_core and not isolates:
            missing.append(path.name)
    check(
        "every backtest suite that constructs CielCore/AgentLoop calls _isolate_logs()",
        not missing and not unparseable,
        (f"missing _isolate_logs(): {', '.join(missing)}; " if missing else "")
        + (f"unparseable: {', '.join(unparseable)}" if unparseable else ""),
    )


def main() -> int:
    print("=" * 72)
    print("LOG ISOLATION (unit — test runs never write to the real audit log)")
    print("=" * 72)
    print(f"  Real audit log: {REAL_LOG}")

    before = _snapshot(REAL_LOG)
    print(f"  Before: exists={before[0]} size={before[1]} mtime_ns={before[2]}")

    check_suite_subprocess()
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
