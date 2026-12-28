"""Where Hordebash keeps its local state: ``~/.hordebash``."""
from __future__ import annotations

NEW_STATE_DIR = "~/.hordebash"


def state_dir() -> str:
    """Return the state directory as a ``~``-relative string (expanded by the caller)."""
    return NEW_STATE_DIR


STATE_DIR = state_dir()
