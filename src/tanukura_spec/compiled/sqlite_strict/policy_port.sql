CREATE TABLE policy_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE policy_broker_secret_request (
    row_id INTEGER PRIMARY KEY,
    cartridge_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    purpose TEXT
) STRICT;

CREATE TABLE policy_broker_secret_response (
    row_id INTEGER PRIMARY KEY,
    granted INTEGER NOT NULL,
    secret_ref TEXT NOT NULL,
    expires_epoch_ms INTEGER NOT NULL
) STRICT;

CREATE TABLE policy_check_quota_request (
    row_id INTEGER PRIMARY KEY,
    cartridge_id TEXT NOT NULL,
    cost_estimate_usd REAL,
    gpu_vram_mb INTEGER
) STRICT;

CREATE TABLE policy_check_quota_response (
    row_id INTEGER PRIMARY KEY,
    within_quota INTEGER NOT NULL,
    remaining_usd_per_hour REAL NOT NULL,
    remaining_vram_mb INTEGER NOT NULL
) STRICT;

CREATE TABLE policy_decision (
    row_id INTEGER PRIMARY KEY,
    decision TEXT NOT NULL,
    policy_bundle_id TEXT,
    policy_bundle_sha256 TEXT,
    reason_code TEXT,
    reason TEXT,
    rule_id TEXT,
    violated_rule_id TEXT,
    approval_token_id TEXT
) STRICT;

CREATE TABLE policy_evaluate_request (
    row_id INTEGER PRIMARY KEY,
    cartridge_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    target_resource TEXT NOT NULL,
    taint_level TEXT,
    cost_estimate_usd REAL
) STRICT;

CREATE TABLE policy_request_approval_request (
    row_id INTEGER PRIMARY KEY,
    cartridge_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    params_sha256 TEXT NOT NULL,
    reason TEXT
) STRICT;

CREATE TABLE policy_request_approval_response (
    approval_request_id TEXT PRIMARY KEY,
    status TEXT NOT NULL
) STRICT;
