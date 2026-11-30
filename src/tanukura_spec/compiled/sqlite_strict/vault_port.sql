CREATE TABLE vault_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE vault_list_models_request (
    row_id INTEGER PRIMARY KEY,
    filter_prefix TEXT
) STRICT;

CREATE TABLE vault_list_models_response (
    row_id INTEGER PRIMARY KEY,
    models TEXT
) STRICT;

CREATE TABLE vault_map_zero_copy_request (
    row_id INTEGER PRIMARY KEY,
    artifact_uri TEXT NOT NULL,
    target_dir TEXT NOT NULL,
    link_mode TEXT
) STRICT;

CREATE TABLE vault_map_zero_copy_response (
    row_id INTEGER PRIMARY KEY,
    mount_path TEXT NOT NULL,
    link_type TEXT NOT NULL,
    bytes_saved INTEGER
) STRICT;

CREATE TABLE vault_resolve_artifact_request (
    row_id INTEGER PRIMARY KEY,
    model_id TEXT NOT NULL,
    quantization TEXT
) STRICT;

CREATE TABLE vault_resolve_artifact_response (
    row_id INTEGER PRIMARY KEY,
    artifact_uri TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    format TEXT NOT NULL,
    size_bytes INTEGER NOT NULL
) STRICT;

CREATE TABLE vault_verify_weight_request (
    row_id INTEGER PRIMARY KEY,
    artifact_uri TEXT NOT NULL,
    expected_sha256 TEXT NOT NULL,
    target_runtime TEXT NOT NULL
) STRICT;

CREATE TABLE vault_verify_weight_response (
    vault_id TEXT PRIMARY KEY,
    verified_sha256 TEXT NOT NULL,
    format TEXT NOT NULL,
    mount_path TEXT NOT NULL,
    link_type TEXT NOT NULL
) STRICT;
