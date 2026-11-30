CREATE TABLE receipt_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE receipt_anchor_batch_request (
    batch_id TEXT PRIMARY KEY,
    merkle_root TEXT NOT NULL,
    last_seq INTEGER NOT NULL
) STRICT;

CREATE TABLE receipt_anchor_batch_response (
    anchored INTEGER NOT NULL,
    anchor_id TEXT PRIMARY KEY,
    witness_uri TEXT NOT NULL
) STRICT;

CREATE TABLE receipt_append_request (
    row_id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    inputs TEXT NOT NULL,
    artifacts TEXT,
    governance TEXT,
    telemetry TEXT,
    worker_claim_jws TEXT NOT NULL
) STRICT;

CREATE TABLE receipt_append_response (
    receipt_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    prev_receipt_sha256 TEXT NOT NULL,
    batch_merkle_root TEXT NOT NULL,
    merkle_inclusion_proof TEXT,
    host_jws TEXT NOT NULL
) STRICT;

CREATE TABLE receipt_export_evidence_request (
    row_id INTEGER PRIMARY KEY,
    workflow_run_id TEXT NOT NULL,
    format TEXT
) STRICT;

CREATE TABLE receipt_export_evidence_response (
    row_id INTEGER PRIMARY KEY,
    receipt_count INTEGER NOT NULL,
    bundle_sha256 TEXT NOT NULL,
    statements TEXT
) STRICT;

CREATE TABLE receipt_verify_chain_request (
    row_id INTEGER PRIMARY KEY,
    ledger_path TEXT NOT NULL,
    trust_root_path TEXT,
    from_seq INTEGER
) STRICT;

CREATE TABLE receipt_verify_chain_response (
    row_id INTEGER PRIMARY KEY,
    valid INTEGER NOT NULL,
    verified_count INTEGER NOT NULL,
    first_seq INTEGER NOT NULL,
    last_seq INTEGER NOT NULL,
    errors TEXT
) STRICT;
