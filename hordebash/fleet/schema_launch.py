"""SQLite DDL for run repositories and per-session workspaces."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS run_workspaces (
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        repo TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS joined_sessions (
        native_id TEXT PRIMARY KEY,
        client TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(id),
        session_id TEXT NOT NULL REFERENCES sessions(id),
        cwd TEXT,
        transcript TEXT,
        joined_at TEXT NOT NULL,
        left_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_accounts (
        run_id TEXT NOT NULL REFERENCES runs(id),
        account_ref TEXT NOT NULL,
        PRIMARY KEY (run_id, account_ref)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_workspaces (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id),
        path TEXT NOT NULL,
        branch TEXT,
        created_at TEXT NOT NULL
    )
    """,
)
