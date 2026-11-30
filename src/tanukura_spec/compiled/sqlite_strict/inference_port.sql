CREATE TABLE inference_port (
    row_id INTEGER PRIMARY KEY,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT,
    contract_id TEXT,
    timeout_ms INTEGER,
    idempotent INTEGER,
    receipt_type TEXT
) STRICT;

CREATE TABLE inference_auto_yield_complete_request (
    row_id INTEGER PRIMARY KEY,
    model_sha256 TEXT NOT NULL,
    messages TEXT NOT NULL,
    checkpoint_id TEXT,
    auto_yield_cutoff_ms INTEGER,
    max_tokens INTEGER
) STRICT;

CREATE TABLE inference_auto_yield_complete_response (
    row_id INTEGER PRIMARY KEY,
    output_text TEXT NOT NULL,
    output_sha256 TEXT NOT NULL,
    yielded INTEGER NOT NULL,
    checkpoint_id TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER
) STRICT;

CREATE TABLE inference_complete_request (
    row_id INTEGER PRIMARY KEY,
    model_sha256 TEXT NOT NULL,
    messages TEXT NOT NULL,
    temperature REAL,
    seed INTEGER,
    priority TEXT,
    max_tokens INTEGER
) STRICT;

CREATE TABLE inference_complete_response (
    row_id INTEGER PRIMARY KEY,
    output_text TEXT NOT NULL,
    output_sha256 TEXT NOT NULL,
    tokens_in INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    tok_per_sec REAL NOT NULL,
    yielded_count INTEGER
) STRICT;

CREATE TABLE inference_complete_stream_request (
    row_id INTEGER PRIMARY KEY,
    model_sha256 TEXT NOT NULL,
    messages TEXT NOT NULL,
    temperature REAL,
    seed INTEGER,
    priority TEXT,
    max_tokens INTEGER,
    stream INTEGER
) STRICT;

CREATE TABLE inference_embed_request (
    row_id INTEGER PRIMARY KEY,
    model_sha256 TEXT NOT NULL,
    texts TEXT NOT NULL
) STRICT;

CREATE TABLE inference_embed_response (
    row_id INTEGER PRIMARY KEY,
    embeddings TEXT NOT NULL,
    dimensions INTEGER NOT NULL
) STRICT;

CREATE TABLE inference_spark_metrics_request (
    row_id INTEGER PRIMARY KEY,
    include_history INTEGER
) STRICT;

CREATE TABLE inference_spark_metrics_response (
    row_id INTEGER PRIMARY KEY,
    tok_per_sec REAL NOT NULL,
    active_workers INTEGER NOT NULL,
    gpu_memory_used_mb REAL NOT NULL,
    cluster_busy INTEGER
) STRICT;
