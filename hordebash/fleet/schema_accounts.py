"""SQLite DDL extension for fleet account profiles, bench keys, and limit dedupe."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS account_profiles (
        account_id TEXT PRIMARY KEY REFERENCES accounts(id),
        bench_key TEXT NOT NULL,
        home_path TEXT,
        selector_key TEXT,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_account_profiles_bench_key
        ON account_profiles(bench_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_account_profiles_active
        ON account_profiles(is_active, bench_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS bench_keys (
        bench_id TEXT PRIMARY KEY REFERENCES benches(id),
        bench_key TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bench_keys_key
        ON bench_keys(bench_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS limit_events (
        event_id TEXT PRIMARY KEY,
        bench_id TEXT NOT NULL REFERENCES benches(id),
        created_at TEXT NOT NULL
    )
    """,
)
