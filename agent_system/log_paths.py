# ==========================================================
# LOG PATHS — Where the chronological audit log (thoughts.log) lives.
# Deliberately independent of agent_system.config: no load_dotenv, no
# provider/model constants. Lightweight scripts (--help) and the
# backtest isolation helper import this without pulling the whole config.
# ==========================================================
import os
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


def log_dir() -> Path:
    """Return the audit-log directory, resolved from CIEL_LOG_DIR at call time.

    Precedence: the process environment, then the project ``.env``, then the
    historical default ``<root>/ciel_data/logs``. A relative value is anchored
    to the project root, not the caller's working directory: Ciel is started
    from several places (CLI, Docker, cron).

    Resolved per call (not at import) so a late ``CIEL_LOG_DIR`` change, e.g.
    a test redirecting the log after ``agent_system.config`` was imported,
    is honored by every writer.
    """
    raw = os.environ.get("CIEL_LOG_DIR", "").strip()
    if not raw:
        # Read-only view of .env; never mutates os.environ and never rewrites it.
        try:
            raw = (dotenv_values(ROOT / ".env").get("CIEL_LOG_DIR") or "").strip()
        except Exception:
            raw = ""
    path = Path(raw or "ciel_data/logs").expanduser()
    return path if path.is_absolute() else ROOT / path


def thoughts_log_path() -> Path:
    """Return the current thoughts.log path (resolved at call time)."""
    return log_dir() / "thoughts.log"
