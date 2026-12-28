"""SQLite DDL extension for fleet reports and approved results."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS reports (
        id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL REFERENCES assignments(id),
        round INTEGER NOT NULL CHECK (round >= 1),
        release_id TEXT NOT NULL REFERENCES releases(id),
        worker_session_id TEXT NOT NULL REFERENCES sessions(id),
        output_refs TEXT NOT NULL,
        checks TEXT NOT NULL,
        limitations TEXT NOT NULL,
        digest TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'current' CHECK (state IN ('current', 'superseded')),
        created_at TEXT NOT NULL,
        UNIQUE(assignment_id, round)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reports_release_state
        ON reports(release_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reports_worker
        ON reports(worker_session_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_reports_immutable
    BEFORE UPDATE OF id, assignment_id, round, release_id, worker_session_id,
                     output_refs, checks, limitations, digest, created_at
    ON reports
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'reports content columns are immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_reports_no_unsupersede
    BEFORE UPDATE OF state ON reports
    FOR EACH ROW
    WHEN OLD.state = 'superseded' AND NEW.state != 'superseded'
    BEGIN
        SELECT RAISE(ABORT, 'superseded report state is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS results (
        id TEXT PRIMARY KEY,
        release_id TEXT NOT NULL UNIQUE REFERENCES releases(id),
        planner_session_id TEXT NOT NULL REFERENCES sessions(id),
        report_manifest TEXT NOT NULL,
        combined_candidate_digest TEXT NOT NULL,
        checks TEXT NOT NULL,
        verdict TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_results_planner
        ON results(planner_session_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_results_immutable
    BEFORE UPDATE ON results
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'results table is immutable');
    END
    """,
)
