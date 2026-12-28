"""SQLite DDL for fleet binding credentials."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS bindings (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        generation INTEGER NOT NULL,
        secret_hash TEXT NOT NULL UNIQUE,
        client TEXT NOT NULL,
        created_at TEXT NOT NULL,
        revoked_at TEXT,
        UNIQUE(session_id, generation)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bindings_session_gen
        ON bindings(session_id, generation)
    """,
)
