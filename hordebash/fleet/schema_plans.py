"""SQLite DDL extension for fleet plans, versions, tasks, releases, and assignments."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS plans (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        author_session_id TEXT NOT NULL REFERENCES sessions(id),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_plans_run_author
        ON plans(run_id, author_session_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS plan_versions (
        id TEXT PRIMARY KEY,
        plan_id TEXT NOT NULL REFERENCES plans(id),
        number INTEGER NOT NULL CHECK (number >= 1),
        predecessor_id TEXT REFERENCES plan_versions(id),
        spec_digest TEXT NOT NULL,
        canonical_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        base_ref TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('published', 'superseded')),
        created_at TEXT NOT NULL,
        UNIQUE(plan_id, number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_plan_versions_plan_state
        ON plan_versions(plan_id, state)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_plan_versions_immutable
    BEFORE UPDATE OF canonical_json, digest, spec_digest, base_ref, number, plan_id, predecessor_id
    ON plan_versions
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'plan_versions immutable fields cannot be updated');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        version_id TEXT NOT NULL REFERENCES plan_versions(id),
        task_key TEXT NOT NULL,
        depends_on TEXT NOT NULL,
        scope TEXT NOT NULL,
        checks TEXT NOT NULL,
        UNIQUE(version_id, task_key)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tasks_version
        ON tasks(version_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS releases (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        plan_id TEXT NOT NULL REFERENCES plans(id),
        version_id TEXT NOT NULL REFERENCES plan_versions(id),
        digest TEXT NOT NULL,
        manager_session_id TEXT NOT NULL REFERENCES sessions(id),
        state TEXT NOT NULL CHECK (state IN ('active', 'superseded')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_releases_one_active_per_plan
        ON releases(plan_id)
        WHERE state = 'active'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_releases_version_state
        ON releases(version_id, state)
    """,
    """
    CREATE TABLE IF NOT EXISTS assignments (
        id TEXT PRIMARY KEY,
        release_id TEXT NOT NULL REFERENCES releases(id),
        task_id TEXT NOT NULL REFERENCES tasks(id),
        worker_session_id TEXT NOT NULL REFERENCES sessions(id),
        reviewer_session_id TEXT NOT NULL REFERENCES sessions(id),
        round INTEGER NOT NULL DEFAULT 1 CHECK (round >= 1),
        base_ref TEXT NOT NULL,
        workspace_ref TEXT NOT NULL,
        state TEXT NOT NULL CHECK (
            state IN ('assigned', 'working', 'waiting', 'reported', 'closed', 'superseded')
        ),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_assignments_one_current_per_task
        ON assignments(task_id)
        WHERE state NOT IN ('superseded', 'closed')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_assignments_worker_state
        ON assignments(worker_session_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_assignments_release_state
        ON assignments(release_id, state)
    """,
)
