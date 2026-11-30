BEGIN IMMEDIATE;
CREATE TABLE audit_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    event TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    body_json TEXT NOT NULL,
    jsonl_pending INTEGER NOT NULL DEFAULT 1 CHECK (jsonl_pending IN (0, 1)),
    UNIQUE (run_id, operation_id, event)
);
CREATE INDEX audit_events_run ON audit_events(run_id, sequence);
PRAGMA user_version = 1;
COMMIT;
