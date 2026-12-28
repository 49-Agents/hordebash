"""SQLite DDL extension for fleet account rotations."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS rotations (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        limit_event_id TEXT NOT NULL UNIQUE,
        old_account TEXT,
        new_account TEXT,
        old_generation INTEGER NOT NULL,
        new_generation INTEGER,
        state TEXT NOT NULL CHECK (
            state IN (
                'observed',
                'fenced',
                'selecting',
                'resuming',
                'continued',
                'waiting_for_usage',
                'failed'
            )
        ),
        reason TEXT,
        next_retry_at TEXT,
        history_mark_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rotations_session_state
        ON rotations(session_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rotations_state_retry
        ON rotations(state, next_retry_at)
    """,
)
