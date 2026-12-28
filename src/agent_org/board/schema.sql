CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'claimed', 'in_review', 'done', 'blocked', 'cancelled')),
    body TEXT NOT NULL,
    title TEXT GENERATED ALWAYS AS (json_extract(body, '$.title')) VIRTUAL,
    description TEXT GENERATED ALWAYS AS (json_extract(body, '$.description')) VIRTUAL,
    acceptance TEXT GENERATED ALWAYS AS (json_extract(body, '$.acceptance')) VIRTUAL,
    kind TEXT GENERATED ALWAYS AS (json_extract(body, '$.kind')) VIRTUAL,
    run_id TEXT,
    lease_expires_at REAL,
    waiting_capacity INTEGER NOT NULL DEFAULT 0 CHECK (waiting_capacity IN (0, 1)),
    capacity_reset_at REAL,
    dispatch_hold TEXT,
    -- Tokens used before a person last unblocked the card. They no longer count.
    budget_base INTEGER NOT NULL DEFAULT 0,
    review_skipped INTEGER NOT NULL DEFAULT 0 CHECK (review_skipped IN (0, 1)),
    -- Where the card's commits are. NULL means org/<id>, or that it never ran.
    branch TEXT,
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
    effort TEXT,
    model_tier TEXT CHECK (model_tier IN ('high', 'medium', 'low')),
    cli_version TEXT,
    session_id TEXT,
    resumed INTEGER NOT NULL DEFAULT 0 CHECK (resumed IN (0, 1)),
    forked INTEGER NOT NULL DEFAULT 0 CHECK (forked IN (0, 1)),
    cached_input_tokens INTEGER CHECK (cached_input_tokens >= 0),
    uncached_input_tokens INTEGER CHECK (uncached_input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens >= 0),
    retrieval TEXT NOT NULL DEFAULT '[]',
    submission TEXT,
    base_head TEXT,
    error_kind TEXT,
    exploration_usage TEXT,
    modification_usage TEXT,
    explore_tokens TEXT,
    modify_tokens TEXT,
    first_edit_at REAL,
    phase_split_method TEXT CHECK (phase_split_method IN ('exact', 'estimated', 'unavailable')),
    read_only INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'execute' CHECK (phase IN ('execute', 'review')),
    review_of TEXT REFERENCES runs(run_id),
    review_input TEXT,
    review_result TEXT,
    merge_progress TEXT,
    merged_sha TEXT,
    merge_error TEXT,
    -- Who passed the work after an independent review that could not decide.
    accepted_by TEXT
);

CREATE INDEX IF NOT EXISTS runs_by_card ON runs (card_id, claimed_at);
CREATE INDEX IF NOT EXISTS runs_by_end ON runs (recorded_at);
CREATE UNIQUE INDEX IF NOT EXISTS active_review_by_executor
    ON runs (review_of) WHERE review_of IS NOT NULL AND recorded_at IS NULL;

CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id),
    run_id TEXT REFERENCES runs(run_id),
    from_state TEXT,
    to_state TEXT NOT NULL,
    occurred_at REAL NOT NULL,
    reason TEXT,
    lesson TEXT,
    merged_sha TEXT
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
    skills TEXT NOT NULL DEFAULT '[]',
    role_version TEXT,
    skill_commit_sha TEXT,
    artifact_path TEXT,
    profile TEXT,
    model TEXT,
    effort TEXT,
    model_tier TEXT,
    cli_version TEXT,
    session_id TEXT,
    resumed INTEGER,
    forked INTEGER,
    cached_input_tokens INTEGER,
    uncached_input_tokens INTEGER,
    output_tokens INTEGER,
    retrieval TEXT NOT NULL DEFAULT '[]',
    error_kind TEXT,
    exploration_usage TEXT,
    modification_usage TEXT,
    read_only INTEGER,
    explore_tokens TEXT,
    modify_tokens TEXT,
    first_edit_at REAL,
    phase_split_method TEXT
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
    session_key TEXT,
    -- Who sent the message when it was not the person: the name of an API token.
    author TEXT,
    -- Explains to the person why a turn failed.
    error TEXT,
    attachments TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS chat_by_lane ON chat_messages (lane, turn);
CREATE UNIQUE INDEX IF NOT EXISTS active_chat_by_lane ON chat_messages (lane)
    WHERE status = 'running';

-- Messages written while the orchestrator still answers an earlier one, in the order they start.
CREATE TABLE IF NOT EXISTS chat_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    text TEXT NOT NULL,
    at REAL NOT NULL,
    provider TEXT,
    request_id TEXT,
    attachments TEXT NOT NULL DEFAULT '[]'
);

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

CREATE TABLE IF NOT EXISTS request_revisions (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES interactive_runs(run_id),
    request_id TEXT NOT NULL
);

-- Where a merged run's own commits start; the commits before it belong to other cards.
CREATE TABLE IF NOT EXISTS run_deliveries (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id),
    base_sha TEXT NOT NULL
);

-- The card whose run opened this one, so that both stay in the same request.
CREATE TABLE IF NOT EXISTS card_parents (
    card_id TEXT PRIMARY KEY NOT NULL REFERENCES cards(id),
    parent_id TEXT NOT NULL REFERENCES cards(id)
);

-- The row with an empty id marks when the board began to track acceptance.
CREATE TABLE IF NOT EXISTS request_acceptances (
    request_id TEXT PRIMARY KEY NOT NULL,
    accepted_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'ended')),
    next_at INTEGER,
    problem TEXT,
    CHECK ((status = 'active') = (next_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_at) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS schedules_project ON schedules(project, id);

CREATE TABLE IF NOT EXISTS schedule_occurrences (
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    scheduled_at INTEGER NOT NULL,
    card_id TEXT REFERENCES cards(id),
    PRIMARY KEY (schedule_id, scheduled_at)
);

-- Each time a schedule runs a tool instead of opening a card at once.
CREATE TABLE IF NOT EXISTS tool_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_id TEXT NOT NULL,
    version INTEGER,
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    scheduled_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'ok', 'needs_ai', 'needs_person', 'failed', 'unavailable')),
    summary TEXT,
    output TEXT,
    seconds REAL,
    finished_at REAL,
    card_id TEXT REFERENCES cards(id),
    UNIQUE (schedule_id, scheduled_at)
);
-- Each time a role runs a tool with run_tool while it works.
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    role_id TEXT NOT NULL,
    card_id TEXT REFERENCES cards(id),
    status TEXT NOT NULL CHECK (status IN ('ok', 'needs_ai', 'needs_person', 'failed')),
    summary TEXT NOT NULL,
    seconds REAL NOT NULL,
    finished_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_by_tool ON tool_calls(tool_id, id);
CREATE INDEX IF NOT EXISTS tool_runs_by_tool ON tool_runs(tool_id, id);
CREATE INDEX IF NOT EXISTS tool_runs_pending ON tool_runs(id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    source_run_id TEXT,
    source_path TEXT,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    created_at REAL NOT NULL,
    referenced_at REAL
);
CREATE INDEX IF NOT EXISTS attachments_by_created ON attachments(created_at);
