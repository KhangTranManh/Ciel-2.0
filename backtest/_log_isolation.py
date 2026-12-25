"""Keep a test run from writing to the real audit log.

``agent_system.log_paths`` resolves ``CIEL_LOG_DIR`` on every call, and every
``thoughts.log`` writer asks for the path per write, so a redirect is honored even
after ``agent_system.config`` or ``core`` has been imported. ``backtest/run_all.py``
sets the variable for each child suite. A suite that builds ``CielCore``/``AgentLoop``
and is run on its own (as ``__main__``, or collected by pytest through
``backtest/conftest.py``) calls ``_isolate_logs()``; without that, a standalone run
appends test traffic to the real ``ciel_data/logs/thoughts.log``.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

TEMP_PREFIX = "ciel_test_logs_"


def _isolate_logs() -> Path:
    """Create a fresh audit-log directory, export it in ``CIEL_LOG_DIR`` and return it.

    Any inherited ``CIEL_LOG_DIR`` is ignored and replaced, whatever the shell,
    ``.env``, or ``run_all`` put there: a test process never appends to a log it did
    not create itself. Calling this more than once (suite entry plus a pytest
    fixture) is harmless; each call switches subsequent writes to a new directory.
    The directory is not removed afterwards, so a live suite's log can still be
    inspected.
    """
    log_dir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    os.environ["CIEL_LOG_DIR"] = str(log_dir)
    print(f"[log isolation] thoughts.log -> {log_dir}")
    return log_dir
