"""SQLite DDL for the standalone Hordebash fleet store."""

from __future__ import annotations

import sqlite3

FLEET_TABLES: tuple[str, ...] = (
    "counters",
    "runs",
    "sessions",
    "starts",
    "owner_questions",
    "conversations",
    "accounts",
    "attempts",
    "benches",
    "samples",
    "receipts",
    "events",
)

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS counters (
        name TEXT PRIMARY KEY,
        value INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        display_id TEXT NOT NULL UNIQUE,
        root_session_id TEXT REFERENCES sessions(id),
        goal TEXT NOT NULL,
        base_ref TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('build', 'plan')),
        phase TEXT NOT NULL CHECK (phase IN ('open', 'completed', 'cancelled')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        display_id TEXT NOT NULL UNIQUE,
        run_id TEXT NOT NULL REFERENCES runs(id),
        parent_id TEXT REFERENCES sessions(id),
        role TEXT NOT NULL CHECK (role IN ('manager', 'planner', 'worker')),
        name TEXT NOT NULL,
        brief TEXT NOT NULL,
        can_start INTEGER NOT NULL DEFAULT 0 CHECK (can_start IN (0, 1)),
        backend TEXT NOT NULL,
        model TEXT NOT NULL,
        effort TEXT NOT NULL,
        model_source TEXT NOT NULL CHECK (model_source IN ('default', 'named')),
        state TEXT NOT NULL CHECK (
            state IN (
                'requested',
                'starting',
                'bound',
                'idle',
                'active',
                'stopped',
                'cancelled',
                'completed'
            )
        ),
        binding_generation INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        CHECK (
            (role = 'manager' AND parent_id IS NULL)
            OR (role != 'manager' AND parent_id IS NOT NULL)
        )
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_one_manager_per_run
        ON sessions(run_id)
        WHERE role = 'manager'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sessions_run_parent
        ON sessions(run_id, parent_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_sessions_same_run_parent
    BEFORE INSERT ON sessions
    FOR EACH ROW
    WHEN NEW.parent_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'parent session must belong to the same run')
        WHERE NOT EXISTS (
            SELECT 1 FROM sessions
            WHERE id = NEW.parent_id AND run_id = NEW.run_id
        );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_sessions_immutable
    BEFORE UPDATE OF role, parent_id, run_id ON sessions
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'session role, parent_id, and run_id are immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS starts (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        starter_id TEXT NOT NULL REFERENCES sessions(id),
        request_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('planner', 'worker')),
        name TEXT NOT NULL,
        brief TEXT NOT NULL,
        requested_can_start INTEGER NOT NULL DEFAULT 0 CHECK (requested_can_start IN (0, 1)),
        requested_model TEXT,
        requested_effort TEXT,
        model_source TEXT CHECK (model_source IS NULL OR model_source IN ('default', 'named')),
        backend TEXT,
        model TEXT,
        effort TEXT,
        state TEXT NOT NULL CHECK (state IN ('requested', 'failed', 'cancelled', 'completed')),
        error_code TEXT,
        resulting_session_id TEXT REFERENCES sessions(id),
        decision_ref TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_starts_run_starter
        ON starts(run_id, starter_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_starts_resulting_session
        ON starts(resulting_session_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS owner_questions (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        start_id TEXT NOT NULL REFERENCES starts(id),
        starter_id TEXT NOT NULL REFERENCES sessions(id),
        requested_model TEXT,
        requested_effort TEXT,
        error_code TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'answered', 'cancelled')),
        owner_reply_ref TEXT,
        successor_request_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_owner_questions_run_state
        ON owner_questions(run_id, state)
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
        backend TEXT NOT NULL,
        native_id TEXT,
        cwd TEXT,
        history_position TEXT,
        integrity_ref TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversations_run
        ON conversations(run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        account_ref TEXT NOT NULL UNIQUE,
        alias TEXT NOT NULL UNIQUE,
        home_ref TEXT,
        selector TEXT,
        sort_order INTEGER NOT NULL DEFAULT 0,
        eligible_models_json TEXT NOT NULL DEFAULT '[]',
        signin_health TEXT NOT NULL DEFAULT 'unknown',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_accounts_provider_order
        ON accounts(provider, sort_order)
    """,
    """
    CREATE TABLE IF NOT EXISTS attempts (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        session_id TEXT NOT NULL REFERENCES sessions(id),
        conversation_id TEXT REFERENCES conversations(id),
        attempt_number INTEGER NOT NULL,
        binding_generation INTEGER NOT NULL,
        prior_attempt_id TEXT REFERENCES attempts(id),
        account_id TEXT REFERENCES accounts(id),
        verified_home_ref TEXT,
        process_identity TEXT,
        transport_ref TEXT,
        observed_model TEXT,
        observed_effort TEXT,
        state TEXT NOT NULL DEFAULT 'starting',
        is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
        heartbeat_at TEXT,
        last_activity_at TEXT,
        ended_at TEXT,
        end_reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        UNIQUE(session_id, attempt_number)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_one_current_writer
        ON attempts(conversation_id)
        WHERE conversation_id IS NOT NULL AND is_current = 1
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_attempts_session_gen
        ON attempts(session_id, binding_generation)
    """,
    """
    CREATE TABLE IF NOT EXISTS benches (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES accounts(id),
        limit_event_id TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL,
        model TEXT,
        reason_code TEXT NOT NULL,
        source TEXT NOT NULL,
        deadline_at TEXT NOT NULL,
        is_estimate INTEGER NOT NULL DEFAULT 0 CHECK (is_estimate IN (0, 1)),
        cleared_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_benches_account_deadline
        ON benches(account_id, deadline_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS samples (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES accounts(id),
        window_name TEXT NOT NULL,
        used_fraction REAL,
        observed_at TEXT NOT NULL,
        reset_at TEXT,
        source TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_samples_account_observed
        ON samples(account_id, observed_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS receipts (
        id TEXT PRIMARY KEY,
        session_id TEXT REFERENCES sessions(id),
        request_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(session_id, request_id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_receipts_root_request
        ON receipts(request_id)
        WHERE session_id IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(id),
        action TEXT NOT NULL CHECK (
            action IN ('run_opened', 'session_started', 'start_switch_changed', 'plan_published',
                       'plan_released', 'plan_superseded', 'task_assigned', 'report_submitted',
                       'changes_requested', 'result_approved', 'run_mode_changed', 'account_benched',
                       'account_switched', 'question_asked', 'question_answered', 'session_stopped',
                       'session_bound', 'binding_fenced', 'launch_failed')
        ),
        subjects TEXT NOT NULL,
        data TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_events_run_seq
        ON events(run_id, seq)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_events_no_update
    BEFORE UPDATE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events table is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_events_no_delete
    BEFORE DELETE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events table is append-only');
    END
    """,
)


# Later pieces add their own tables in sibling modules named here; each defines DDL_STATEMENTS.
EXTENSION_MODULES: tuple[str, ...] = ("schema_plans", "schema_mail", "schema_identity", "schema_accounts", "schema_review", "schema_rotation", "schema_launch")


def _extension_statements() -> list[str]:
    import importlib

    statements: list[str] = []
    for name in EXTENSION_MODULES:
        try:
            module = importlib.import_module(f"{__package__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name == f"{__package__}.{name}":
                continue
            raise
        statements.extend(module.DDL_STATEMENTS)
    return statements


def apply_schema(conn: sqlite3.Connection) -> None:
    """Apply all fleet schema tables, indexes, and triggers idempotently."""
    for statement in (*DDL_STATEMENTS, *_extension_statements()):
        conn.execute(statement)
