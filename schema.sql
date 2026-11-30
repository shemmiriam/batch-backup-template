-- BatchData utility: operation-tracking schema (SQLite).
-- Applied automatically on startup (idempotent).

CREATE TABLE IF NOT EXISTS backups (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            TEXT    NOT NULL,          -- unique id for the batch (name, or name~hash if duplicated)
    batch_name          TEXT    NOT NULL,
    source_path         TEXT    NOT NULL,          -- the BatchData folder that was backed up
    archive_name        TEXT,
    archive_path        TEXT,                      -- final archive path at the destination
    destination         TEXT,                      -- destination root
    status              TEXT    NOT NULL,          -- started|compressing|verifying|verified|copying|completed|failed
    original_size       INTEGER,
    compressed_size     INTEGER,
    file_count          INTEGER,
    compression_ratio   REAL,                      -- original / compressed
    saved_percent       REAL,                      -- (1 - compressed/original) * 100
    compression_level   INTEGER,
    started_at          TEXT    NOT NULL,          -- ISO-8601 UTC
    ended_at            TEXT,
    duration_seconds    REAL,
    verification_result TEXT,                      -- pending|passed|failed
    verification_detail TEXT,                      -- JSON: per-check results
    hash_algorithm      TEXT    DEFAULT 'sha256',
    archive_sha256      TEXT,                      -- hash of the final archive file
    images_checked      INTEGER DEFAULT 0,
    images_failed       INTEGER DEFAULT 0,
    delete_requested    INTEGER DEFAULT 0,         -- operator asked to delete source
    source_deleted      INTEGER DEFAULT 0,         -- 1 only after verified cleanup
    error               TEXT
);
CREATE INDEX IF NOT EXISTS idx_backups_source ON backups(source_path);

-- Step-by-step audit trail for each backup.
CREATE TABLE IF NOT EXISTS backup_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    backup_id INTEGER NOT NULL REFERENCES backups(id),
    ts        TEXT    NOT NULL,
    stage     TEXT    NOT NULL,
    message   TEXT
);

-- Per-file manifest (relative path, size, sha256 of the SOURCE file).
CREATE TABLE IF NOT EXISTS backup_files (
    backup_id INTEGER NOT NULL REFERENCES backups(id),
    rel_path  TEXT    NOT NULL,
    size      INTEGER NOT NULL,
    sha256    TEXT    NOT NULL,
    PRIMARY KEY (backup_id, rel_path)
);

CREATE TABLE IF NOT EXISTS restores (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    backup_id      INTEGER NOT NULL REFERENCES backups(id),
    batch_name     TEXT,
    mode           TEXT    NOT NULL,               -- full|selected
    selected_files TEXT,                           -- JSON list (selected mode)
    destination    TEXT    NOT NULL,               -- operator-chosen folder
    target_folder  TEXT,                           -- folder actually written to
    conflict_policy TEXT,
    started_at     TEXT    NOT NULL,
    ended_at       TEXT,
    status         TEXT    NOT NULL,               -- started|completed|completed_with_errors|failed
    files_restored INTEGER DEFAULT 0,
    files_skipped  INTEGER DEFAULT 0,
    files_failed   INTEGER DEFAULT 0,
    detail         TEXT,                           -- JSON: skipped/failed file lists
    error          TEXT
);
