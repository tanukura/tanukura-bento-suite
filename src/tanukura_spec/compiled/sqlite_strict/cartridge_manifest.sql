CREATE TABLE cartridge_manifest (
    row_id INTEGER PRIMARY KEY,
    apiVersion TEXT,
    kind TEXT,
    metadata TEXT NOT NULL,
    runtime TEXT,
    capabilities TEXT,
    events TEXT,
    permissions TEXT,
    resilience TEXT,
    supply_chain TEXT,
    lifecycle TEXT,
    ui TEXT
) STRICT;

CREATE TABLE capability_provision (
    row_id INTEGER PRIMARY KEY,
    contract TEXT NOT NULL,
    operations TEXT
) STRICT;

CREATE TABLE capability_requirement (
    row_id INTEGER PRIMARY KEY,
    contract TEXT NOT NULL,
    optional INTEGER
) STRICT;

CREATE TABLE cartridge_capabilities (
    row_id INTEGER PRIMARY KEY,
    provides TEXT,
    requires TEXT
) STRICT;

CREATE TABLE cartridge_events (
    row_id INTEGER PRIMARY KEY,
    publishes TEXT,
    subscribes TEXT
) STRICT;

CREATE TABLE cartridge_lifecycle (
    row_id INTEGER PRIMARY KEY,
    status TEXT,
    sunset_date TEXT,
    eval_suite TEXT
) STRICT;

CREATE TABLE cartridge_metadata (
    id TEXT PRIMARY KEY,
    name TEXT,
    version TEXT,
    tier TEXT,
    owner TEXT,
    license TEXT
) STRICT;

CREATE TABLE cartridge_permissions (
    row_id INTEGER PRIMARY KEY,
    network_egress TEXT,
    filesystem TEXT,
    secrets TEXT,
    pii_access INTEGER,
    taint_policy TEXT,
    require_human_approval_for TEXT
) STRICT;

CREATE TABLE cartridge_resilience (
    row_id INTEGER PRIMARY KEY,
    fallback_adapter TEXT,
    circuit_breaker TEXT
) STRICT;

CREATE TABLE cartridge_resources (
    row_id INTEGER PRIMARY KEY,
    max_memory_mb INTEGER,
    max_gpu_vram_mb INTEGER,
    startup_timeout_ms INTEGER,
    idle_ttl_seconds INTEGER,
    max_concurrent_requests INTEGER,
    max_queue_depth INTEGER
) STRICT;

CREATE TABLE cartridge_runtime (
    row_id INTEGER PRIMARY KEY,
    transport TEXT,
    entrypoint TEXT,
    isolation TEXT,
    resources TEXT
) STRICT;

CREATE TABLE cartridge_supply_chain (
    row_id INTEGER PRIMARY KEY,
    sbom_path TEXT,
    signature_path TEXT
) STRICT;

CREATE TABLE cartridge_ui (
    row_id INTEGER PRIMARY KEY,
    mount_path TEXT,
    nav_label TEXT,
    slots TEXT
) STRICT;

CREATE TABLE circuit_breaker_config (
    row_id INTEGER PRIMARY KEY,
    max_errors_per_minute INTEGER,
    max_cost_usd_per_hour REAL,
    cooldown_seconds INTEGER
) STRICT;

CREATE TABLE filesystem_policy (
    row_id INTEGER PRIMARY KEY,
    read TEXT,
    write TEXT
) STRICT;

CREATE TABLE network_egress_policy (
    row_id INTEGER PRIMARY KEY,
    mode TEXT,
    domains TEXT
) STRICT;

CREATE TABLE secret_scope (
    row_id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL
) STRICT;

CREATE TABLE taint_policy (
    row_id INTEGER PRIMARY KEY,
    allow_egress_when_tainted INTEGER
) STRICT;

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_metadata ON cartridge_manifest(metadata);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_runtime ON cartridge_manifest(runtime);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_capabilities ON cartridge_manifest(capabilities);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_events ON cartridge_manifest(events);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_permissions ON cartridge_manifest(permissions);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_resilience ON cartridge_manifest(resilience);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_supply_chain ON cartridge_manifest(supply_chain);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_lifecycle ON cartridge_manifest(lifecycle);

CREATE INDEX IF NOT EXISTS idx_cartridge_manifest_ui ON cartridge_manifest(ui);

CREATE INDEX IF NOT EXISTS idx_cartridge_capabilities_provides ON cartridge_capabilities(provides);

CREATE INDEX IF NOT EXISTS idx_cartridge_capabilities_requires ON cartridge_capabilities(requires);

CREATE INDEX IF NOT EXISTS idx_cartridge_permissions_network_egress ON cartridge_permissions(network_egress);

CREATE INDEX IF NOT EXISTS idx_cartridge_permissions_filesystem ON cartridge_permissions(filesystem);

CREATE INDEX IF NOT EXISTS idx_cartridge_permissions_secrets ON cartridge_permissions(secrets);

CREATE INDEX IF NOT EXISTS idx_cartridge_permissions_taint_policy ON cartridge_permissions(taint_policy);

CREATE INDEX IF NOT EXISTS idx_cartridge_resilience_circuit_breaker ON cartridge_resilience(circuit_breaker);

CREATE INDEX IF NOT EXISTS idx_cartridge_runtime_resources ON cartridge_runtime(resources);
