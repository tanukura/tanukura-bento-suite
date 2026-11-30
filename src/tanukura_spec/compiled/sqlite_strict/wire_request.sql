CREATE TABLE wire_request (
    jsonrpc TEXT,
    id TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    params TEXT,
    _bento TEXT NOT NULL
) STRICT;

CREATE TABLE bento_context_metadata (
    row_id INTEGER PRIMARY KEY,
    wire_version TEXT,
    tenant_id TEXT,
    workspace_id TEXT,
    workflow_run_id TEXT,
    parent_receipt_id TEXT,
    traceparent TEXT,
    deadline_epoch_ms INTEGER,
    idempotency_key TEXT,
    taint_level TEXT,
    capability_token TEXT,
    stream INTEGER
) STRICT;

CREATE INDEX IF NOT EXISTS idx_wire_request__bento ON wire_request(_bento);
