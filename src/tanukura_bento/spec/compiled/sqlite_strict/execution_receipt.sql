CREATE TABLE execution_receipt (
    row_id INTEGER PRIMARY KEY,
    _type TEXT,
    subject TEXT,
    predicateType TEXT,
    predicate TEXT,
    signatures TEXT,
    receipt_id TEXT,
    seq INTEGER,
    cartridge_id TEXT,
    capability TEXT,
    input_sha256 TEXT,
    output_sha256 TEXT,
    prev_receipt_sha256 TEXT,
    batch_merkle_root TEXT,
    merkle_inclusion_proof TEXT,
    host_attestation TEXT,
    timestamp TEXT,
    hlc TEXT,
    taint_level TEXT,
    policy_decision TEXT
) STRICT;

CREATE TABLE execution_receipt_predicate (
    row_id INTEGER PRIMARY KEY,
    receipt_id TEXT,
    ledger_instance_uuid TEXT,
    tenant_id TEXT,
    workspace_id TEXT,
    workflow_run_id TEXT,
    parent_receipt_id TEXT,
    seq INTEGER,
    prev_receipt_sha256 TEXT,
    decision TEXT,
    timestamp TEXT,
    hlc TEXT,
    cartridge_id TEXT,
    capability TEXT,
    operation TEXT,
    input_sha256 TEXT,
    output_sha256 TEXT,
    actor TEXT,
    inputs TEXT,
    artifacts TEXT,
    governance TEXT,
    telemetry TEXT,
    merkle_batch TEXT
) STRICT;

CREATE TABLE hlc_stamp (
    row_id INTEGER PRIMARY KEY,
    wall_epoch_ms INTEGER NOT NULL,
    logical INTEGER,
    boot_epoch INTEGER,
    clock_skew_ms INTEGER
) STRICT;

CREATE TABLE in_toto_subject (
    row_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    digest TEXT NOT NULL
) STRICT;

CREATE TABLE receipt_actor (
    row_id INTEGER PRIMARY KEY,
    principal_hash TEXT,
    spiffe_id TEXT,
    cartridge_id TEXT NOT NULL,
    cartridge_version TEXT,
    cartridge_digest TEXT
) STRICT;

CREATE TABLE receipt_artifacts (
    row_id INTEGER PRIMARY KEY,
    model_id TEXT,
    model_sha256 TEXT,
    sandbox_profile TEXT,
    output_sha256 TEXT
) STRICT;

CREATE TABLE receipt_governance (
    row_id INTEGER PRIMARY KEY,
    policy_engine TEXT,
    policy_bundle_id TEXT,
    policy_bundle_sha256 TEXT,
    policy_decision TEXT,
    human_approval_jws_thumbprint TEXT,
    eval_status TEXT
) STRICT;

CREATE TABLE receipt_inputs (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    taint_level TEXT,
    idempotency_key TEXT
) STRICT;

CREATE TABLE receipt_merkle_batch (
    batch_id TEXT PRIMARY KEY,
    batch_merkle_root TEXT NOT NULL,
    merkle_inclusion_proof TEXT
) STRICT;

CREATE TABLE receipt_signatures (
    row_id INTEGER PRIMARY KEY,
    worker_claim TEXT,
    host_attestation TEXT NOT NULL
) STRICT;

CREATE TABLE receipt_telemetry (
    row_id INTEGER PRIMARY KEY,
    duration_ms INTEGER,
    tokens_in INTEGER,
    tokens_out INTEGER,
    estimated_cost_usd REAL
) STRICT;

CREATE TABLE signature_entry (
    row_id INTEGER PRIMARY KEY,
    alg TEXT,
    kid TEXT NOT NULL,
    jws TEXT NOT NULL
) STRICT;

CREATE INDEX IF NOT EXISTS idx_execution_receipt_subject ON execution_receipt(subject);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate ON execution_receipt(predicate);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_signatures ON execution_receipt(signatures);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_hlc ON execution_receipt(hlc);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_hlc ON execution_receipt_predicate(hlc);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_actor ON execution_receipt_predicate(actor);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_inputs ON execution_receipt_predicate(inputs);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_artifacts ON execution_receipt_predicate(artifacts);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_governance ON execution_receipt_predicate(governance);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_telemetry ON execution_receipt_predicate(telemetry);

CREATE INDEX IF NOT EXISTS idx_execution_receipt_predicate_merkle_batch ON execution_receipt_predicate(merkle_batch);

CREATE INDEX IF NOT EXISTS idx_receipt_signatures_worker_claim ON receipt_signatures(worker_claim);

CREATE INDEX IF NOT EXISTS idx_receipt_signatures_host_attestation ON receipt_signatures(host_attestation);
