"""pytest isolation: a collected backtest suite must not write to the real audit log.

Suite modules call ``backtest._log_isolation._isolate_logs()`` themselves only when run
as a script (``__main__``/``main()``). Importing them is side-effect free so that pytest
can collect them, so this fixture performs the redirect once per session instead. It
runs before the first test, and every ``thoughts.log`` writer resolves its path per
write, so the redirect is honored even though ``core`` was already imported.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Same bootstrap as the suite modules, so bare `pytest` works as well as `python -m`.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backtest._log_isolation import _isolate_logs  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def isolate_audit_log() -> None:
    """Point CIEL_LOG_DIR at a fresh temp dir for the whole pytest session."""
    _isolate_logs()
