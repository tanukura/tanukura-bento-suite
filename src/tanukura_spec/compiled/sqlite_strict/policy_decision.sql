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
