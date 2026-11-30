CREATE TABLE bento_event (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    source_app TEXT NOT NULL,
    timestamp TEXT,
    payload TEXT,
    correlation_id TEXT
) STRICT;
