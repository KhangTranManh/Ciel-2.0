"""Keep a test run from writing to the real audit log.

``agent_system.config`` resolves ``CIEL_LOG_DIR`` once, when it is imported, and every
``thoughts.log`` writer follows it. ``backtest/run_all.py`` sets the variable for each
child suite. A suite that builds ``CielCore``/``AgentLoop`` and is run on its own calls
``_isolate_logs()`` before importing ``core``; without that, a standalone run appends
test traffic to the real ``ciel_data/logs/thoughts.log``.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

TEMP_PREFIX = "ciel_test_logs_"


def _isolate_logs() -> Path:
    """Return the audit-log directory this process uses.

    An already-set ``CIEL_LOG_DIR`` (from ``run_all`` or the operator) is kept. Otherwise
    a fresh temporary directory is created and exported. It is not removed afterwards, so
    a live suite's log can still be inspected.
    """
    current = os.environ.get("CIEL_LOG_DIR", "").strip()
    if current:
        return Path(current)
    if "agent_system.config" in sys.modules:
        # Too late to redirect: config already resolved the real path and every writer
        # bound it. Failing loudly beats silently appending to the real audit log.
        raise RuntimeError(
            "_isolate_logs() must run before agent_system.config is imported; "
            "move the call above the first core import"
        )
    log_dir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    os.environ["CIEL_LOG_DIR"] = str(log_dir)
    print(f"[log isolation] thoughts.log -> {log_dir}")
    return log_dir
