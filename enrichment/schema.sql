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
