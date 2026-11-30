CREATE TABLE bento_rpc_error (
    row_id INTEGER PRIMARY KEY,
    code INTEGER NOT NULL,
    message TEXT NOT NULL,
    data TEXT
) STRICT;

CREATE TABLE wire_error_data (
    row_id INTEGER PRIMARY KEY,
    error_code TEXT NOT NULL,
    retryable INTEGER NOT NULL,
    retry_after_ms INTEGER,
    http_status INTEGER,
    policy_decision TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_bento_rpc_error_data ON bento_rpc_error(data);
