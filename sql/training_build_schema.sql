-- Grain: one row, the pipeline run that last built training_phone.
CREATE TABLE training_build (
    run_id TEXT NOT NULL,
    built_at TEXT NOT NULL,
    row_count INTEGER NOT NULL
) STRICT;
