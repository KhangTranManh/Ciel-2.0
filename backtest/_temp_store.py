"""Temporary ChromaDB stores that can actually be deleted, on Windows too.

``client.close()`` stops the store, but a background task can still be holding the
database file for a moment afterwards. A single immediate ``shutil.rmtree`` then leaves
``chroma.sqlite3`` behind, and with ``ignore_errors=True`` nobody notices.
"""
from __future__ import annotations

import shutil
import time

ATTEMPTS = 20  # about one second in total


def remove_store(path) -> None:
    """Remove a directory that holds a just-closed ChromaDB store, waiting for the file."""
    for attempt in range(ATTEMPTS):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)
