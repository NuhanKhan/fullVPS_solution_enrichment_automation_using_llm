-- Tables for the parallel pipeline. Safe to run more than once.

CREATE TABLE IF NOT EXISTS extracts (
    expert text NOT NULL,
    url text NOT NULL,
    prompt_version text,
    source text,
    cost numeric,
    email_lookup boolean,
    extract jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (expert, url)
);

CREATE TABLE IF NOT EXISTS ocr_texts (
    url text PRIMARY KEY,
    text text,
    cost numeric,
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    id bigserial PRIMARY KEY,
    sheet_id text,
    input_tab text,
    output_tab text,
    expert text,
    settings jsonb,
    status text CHECK (status IN ('running', 'finished', 'stopped')),
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE TABLE IF NOT EXISTS jobs (
    id bigserial PRIMARY KEY,
    run_id bigint REFERENCES runs (id),
    row_index int,
    input_row jsonb,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'working', 'done')),
    output_rows jsonb,
    cost numeric NOT NULL DEFAULT 0,
    error text,
    started_at timestamptz,
    finished_at timestamptz,
    UNIQUE (run_id, row_index)
);

CREATE INDEX IF NOT EXISTS jobs_run_id_status_idx ON jobs (run_id, status);

-- One row per finished step of a job. Written when the step ends, so a killed run keeps what it paid for.
CREATE TABLE IF NOT EXISTS job_steps (
    id bigserial PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES runs (id),
    job_id bigint NOT NULL REFERENCES jobs (id),
    attempt int NOT NULL,
    step text NOT NULL CHECK (step IN ('cache', 'download', 'native_text', 'ocr', 'extract', 'email_lookup')),
    status text NOT NULL CHECK (status IN ('ok', 'skipped', 'failed')),
    started_at timestamptz NOT NULL,
    duration_ms int NOT NULL,
    cost numeric NOT NULL DEFAULT 0,
    detail text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS job_steps_job_id_idx ON job_steps (job_id);
CREATE INDEX IF NOT EXISTS job_steps_run_id_idx ON job_steps (run_id);

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS attempts int NOT NULL DEFAULT 0;
