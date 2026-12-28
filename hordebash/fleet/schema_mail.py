"""SQLite DDL for fleet mail, links, claims, wakes, and questions."""

from __future__ import annotations

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS links (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        a_session_id TEXT NOT NULL REFERENCES sessions(id),
        b_session_id TEXT NOT NULL REFERENCES sessions(id),
        purpose TEXT NOT NULL CHECK (
            purpose IN ('parent', 'review', 'publication', 'escalation')
        ),
        created_at TEXT NOT NULL,
        CHECK (a_session_id != b_session_id),
        CHECK (a_session_id < b_session_id),
        UNIQUE (run_id, a_session_id, b_session_id, purpose)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_links_a
        ON links(a_session_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_links_b
        ON links(b_session_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_links_run
        ON links(run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        run_id TEXT NOT NULL REFERENCES runs(id),
        link_id TEXT NOT NULL REFERENCES links(id),
        sender_id TEXT NOT NULL REFERENCES sessions(id),
        recipient_id TEXT NOT NULL REFERENCES sessions(id),
        kind TEXT NOT NULL DEFAULT 'message' CHECK (
            kind IN ('message', 'question', 'answer', 'cancellation')
        ),
        body TEXT NOT NULL,
        reply_to TEXT REFERENCES messages(id),
        created_at TEXT NOT NULL,
        handled_at TEXT,
        disposition TEXT,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_recipient_unhandled_seq
        ON messages(recipient_id, seq)
        WHERE handled_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_link_seq
        ON messages(link_id, seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_run
        ON messages(run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS claims (
        id TEXT PRIMARY KEY,
        recipient_id TEXT NOT NULL REFERENCES sessions(id),
        token_hash TEXT NOT NULL UNIQUE,
        expires_at TEXT NOT NULL,
        generation INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_claims_recipient_expires
        ON claims(recipient_id, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS claim_items (
        claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
        message_id TEXT NOT NULL REFERENCES messages(id),
        PRIMARY KEY (claim_id, message_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_claim_items_message
        ON claim_items(message_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS recipient_state (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id),
        generation INTEGER NOT NULL DEFAULT 0,
        high_water INTEGER NOT NULL DEFAULT 0,
        last_hint_at TEXT,
        hint_pending INTEGER NOT NULL DEFAULT 0 CHECK (hint_pending IN (0, 1))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS questions (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        link_id TEXT NOT NULL REFERENCES links(id),
        message_id TEXT NOT NULL UNIQUE REFERENCES messages(id),
        asker_id TEXT NOT NULL REFERENCES sessions(id),
        addressee_id TEXT NOT NULL REFERENCES sessions(id),
        subject_ref TEXT NOT NULL,
        affected_task_refs_json TEXT NOT NULL DEFAULT '[]',
        evidence TEXT,
        state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'answered')),
        answer_message_id TEXT REFERENCES messages(id),
        answer_evidence TEXT,
        plan_revision_required INTEGER NOT NULL DEFAULT 0 CHECK (
            plan_revision_required IN (0, 1)
        ),
        created_at TEXT NOT NULL,
        answered_at TEXT,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_questions_addressee_state
        ON questions(addressee_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_questions_asker_state
        ON questions(asker_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_questions_run
        ON questions(run_id)
    """,
)
