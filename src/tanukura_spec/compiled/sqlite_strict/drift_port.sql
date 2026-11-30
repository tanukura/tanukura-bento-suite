CREATE TABLE drift_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE drift_scan_science_feed_request (
    row_id INTEGER PRIMARY KEY,
    feed_url TEXT NOT NULL,
    max_items INTEGER
) STRICT;

CREATE TABLE drift_scan_science_feed_response (
    row_id INTEGER PRIMARY KEY,
    new_papers TEXT,
    scanned_count INTEGER NOT NULL
) STRICT;

CREATE TABLE drift_scan_upstream_request (
    row_id INTEGER PRIMARY KEY,
    stream_id TEXT NOT NULL,
    upstream_repo TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    watched_paths TEXT
) STRICT;

CREATE TABLE drift_scan_upstream_response (
    row_id INTEGER PRIMARY KEY,
    drift_severity TEXT NOT NULL,
    breaking_symbols TEXT,
    worktree_branch TEXT,
    eval_gate_required INTEGER
) STRICT;

CREATE TABLE drift_stage_parity_sync_request (
    row_id INTEGER PRIMARY KEY,
    stream_id TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    target_branch TEXT NOT NULL
) STRICT;

CREATE TABLE drift_stage_parity_sync_response (
    row_id INTEGER PRIMARY KEY,
    worktree_branch TEXT NOT NULL,
    tests_passed INTEGER NOT NULL,
    parity_sha256 TEXT NOT NULL
) STRICT;

CREATE TABLE drift_triage_surface_request (
    row_id INTEGER PRIMARY KEY,
    stream_id TEXT NOT NULL,
    changed_symbols TEXT NOT NULL
) STRICT;

CREATE TABLE drift_triage_surface_response (
    row_id INTEGER PRIMARY KEY,
    drift_severity TEXT NOT NULL,
    affected_cartridges TEXT,
    recommended_action TEXT NOT NULL
) STRICT;
