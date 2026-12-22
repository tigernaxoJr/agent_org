CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'claimed', 'in_review', 'done', 'blocked')),
    body TEXT NOT NULL,
    run_id TEXT,
    lease_expires_at REAL,
    waiting_capacity INTEGER NOT NULL DEFAULT 0 CHECK (waiting_capacity IN (0, 1)),
    capacity_reset_at REAL,
    review_skipped INTEGER NOT NULL DEFAULT 0 CHECK (review_skipped IN (0, 1)),
    CHECK ((run_id IS NOT NULL) = (state IN ('claimed', 'in_review'))),
    CHECK ((lease_expires_at IS NOT NULL) = (state = 'claimed')),
    CHECK (state = 'queued' OR waiting_capacity = 0),
    CHECK (capacity_reset_at IS NULL OR waiting_capacity = 1)
);

CREATE INDEX IF NOT EXISTS card_leases ON cards (lease_expires_at) WHERE state = 'claimed';
CREATE INDEX IF NOT EXISTS cards_by_state ON cards (state);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    card_id TEXT NOT NULL REFERENCES cards(id),
    role_id TEXT NOT NULL,
    claimed_at REAL NOT NULL,
    recorded_at REAL,
    role_version TEXT,
    skill_commit_sha TEXT,
    skills TEXT NOT NULL DEFAULT '[]',
    exit_code INTEGER,
    artifact_path TEXT,
    provider TEXT,
    profile TEXT,
    model TEXT,
    model_tier TEXT CHECK (model_tier IN ('high', 'medium', 'low')),
    cli_version TEXT,
    session_id TEXT,
    resumed INTEGER NOT NULL DEFAULT 0 CHECK (resumed IN (0, 1)),
    forked INTEGER NOT NULL DEFAULT 0 CHECK (forked IN (0, 1)),
    cached_input_tokens INTEGER CHECK (cached_input_tokens >= 0),
    uncached_input_tokens INTEGER CHECK (uncached_input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens >= 0),
    retrieval TEXT NOT NULL DEFAULT '[]',
    phase TEXT NOT NULL DEFAULT 'execute' CHECK (phase IN ('execute', 'review')),
    review_of TEXT REFERENCES runs(run_id),
    review_input TEXT,
    review_result TEXT
);

CREATE INDEX IF NOT EXISTS runs_by_card ON runs (card_id, claimed_at);
CREATE INDEX IF NOT EXISTS runs_by_end ON runs (recorded_at);

CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id),
    run_id TEXT REFERENCES runs(run_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    occurred_at REAL NOT NULL,
    reason TEXT,
    lesson TEXT
);

CREATE INDEX IF NOT EXISTS transitions_by_card ON transitions (card_id, id);
CREATE INDEX IF NOT EXISTS finished_cards ON transitions (card_id) WHERE to_state = 'done';

CREATE TABLE IF NOT EXISTS board_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    stopped INTEGER NOT NULL CHECK (stopped IN (0, 1)),
    review_enabled INTEGER CHECK (review_enabled IN (0, 1))
);

INSERT OR IGNORE INTO board_settings (id, stopped) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS interactive_runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    role_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    exit_code INTEGER,
    skills TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS interactive_runs_by_end ON interactive_runs (finished_at);

CREATE TABLE IF NOT EXISTS chat_messages (
    turn INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'orchestrator')),
    text TEXT NOT NULL,
    at REAL NOT NULL,
    run_id TEXT REFERENCES interactive_runs(run_id),
    reply_to INTEGER UNIQUE REFERENCES chat_messages(turn),
    status TEXT CHECK (status IN ('running', 'ok', 'stopped', 'error')),
    stop_requested INTEGER NOT NULL DEFAULT 0,
    session_key TEXT
);

CREATE INDEX IF NOT EXISTS chat_by_lane ON chat_messages (lane, turn);
CREATE UNIQUE INDEX IF NOT EXISTS active_chat_by_lane ON chat_messages (lane)
    WHERE status = 'running';

CREATE TABLE IF NOT EXISTS chat_handoffs (
    lane TEXT PRIMARY KEY,
    summary TEXT NOT NULL
);

-- Access tokens for agents outside this system. Only a hash is stored.
CREATE TABLE IF NOT EXISTS api_tokens (
    name TEXT PRIMARY KEY NOT NULL,
    hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    last_used_at REAL
);

CREATE TABLE IF NOT EXISTS chat_cards (
    run_id TEXT NOT NULL REFERENCES interactive_runs(run_id),
    card_id TEXT NOT NULL REFERENCES cards(id),
    PRIMARY KEY (run_id, card_id)
);
