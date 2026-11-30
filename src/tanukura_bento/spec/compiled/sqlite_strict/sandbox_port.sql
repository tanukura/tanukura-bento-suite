CREATE TABLE sandbox_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE sandbox_exec_isolated_request (
    row_id INTEGER PRIMARY KEY,
    command TEXT NOT NULL,
    sandbox_profile TEXT,
    network_egress TEXT,
    env_allowlist TEXT
) STRICT;

CREATE TABLE sandbox_exec_isolated_response (
    row_id INTEGER PRIMARY KEY,
    exit_code INTEGER NOT NULL,
    stdout_sha256 TEXT NOT NULL,
    stderr_sha256 TEXT NOT NULL,
    duration_ms INTEGER NOT NULL
) STRICT;

CREATE TABLE sandbox_reclaim_vm_memory_request (
    row_id INTEGER PRIMARY KEY,
    reason TEXT,
    target_mb INTEGER
) STRICT;

CREATE TABLE sandbox_reclaim_vm_memory_response (
    row_id INTEGER PRIMARY KEY,
    reclaimed_ram_mb INTEGER NOT NULL,
    stopped_vms TEXT
) STRICT;

CREATE TABLE sandbox_run_tests_request (
    row_id INTEGER PRIMARY KEY,
    workspace_path TEXT NOT NULL,
    test_command TEXT NOT NULL,
    sandbox_profile TEXT,
    timeout_ms INTEGER
) STRICT;

CREATE TABLE sandbox_run_tests_response (
    row_id INTEGER PRIMARY KEY,
    exit_code INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    stdout_sha256 TEXT NOT NULL,
    duration_ms INTEGER NOT NULL
) STRICT;

CREATE TABLE sandbox_verify_patch_request (
    row_id INTEGER PRIMARY KEY,
    sandbox_profile TEXT NOT NULL,
    workspace_sha256 TEXT NOT NULL,
    command TEXT NOT NULL,
    network_egress TEXT,
    env_allowlist TEXT
) STRICT;

CREATE TABLE sandbox_verify_patch_response (
    row_id INTEGER PRIMARY KEY,
    exit_code INTEGER NOT NULL,
    stdout_sha256 TEXT NOT NULL,
    stderr_sha256 TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    reclaimed_ram_mb INTEGER
) STRICT;
