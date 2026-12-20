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

-- One matchmaker answer per complaint and version. A version is the fingerprint of both prompts,
-- the profiles text, the model and the match limit, so a changed prompt or profile asks again.
CREATE TABLE IF NOT EXISTS matches (
    url text NOT NULL,
    version text NOT NULL,
    matches jsonb,
    dropped jsonb,
    cost numeric,
    provider text,
    tokens_in int,
    tokens_out int,
    tokens_reasoning int,
    seconds numeric,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (url, version)
);

-- Jev stores every level probability in raw, so a threshold change costs nothing and the
-- evaluation can always be made from raw. A row written before this column has null here.
ALTER TABLE matches ADD COLUMN IF NOT EXISTS raw jsonb;

-- One neutral reading per complaint and version: a summary, the attorneys and the case data.
-- A version is the fingerprint of the reader prompt and model, so a changed prompt reads again.
-- A failed call is never stored, and no view hands a reading out.
CREATE TABLE IF NOT EXISTS readings (
    url text NOT NULL,
    version text NOT NULL,
    reading jsonb,
    cost numeric,
    provider text,
    tokens_in int,
    tokens_out int,
    tokens_reasoning int,
    seconds numeric,
    source text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (url, version)
);

-- The email answers of rows written from the reading, one per complaint and attorney. Such a row
-- writes nothing to extracts, so a lookup would be paid again without a place of its own. The two
-- names are the two parts of email_lookup.name_key, in two columns: joined into one text, a name
-- with a space inside ("smith jr.") could not be taken apart again.
CREATE TABLE IF NOT EXISTS reading_lookups (
    url text NOT NULL,
    first_name text NOT NULL,
    last_name text NOT NULL,
    search_query text,
    email text,
    email_source text,
    email_check text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (url, first_name, last_name)
);

-- One screening result per category and radar link. A rerun with a changed prompt updates the row.
-- status is ok, or held when the answer was paid for but malformed: raw_reply then keeps it for a
-- person to read. input_row holds only the fields that were sent, the row number and the PDF link.
CREATE TABLE IF NOT EXISTS screenings (
    category text NOT NULL,
    radar_link text NOT NULL,
    version text NOT NULL,
    status text NOT NULL CHECK (status IN ('ok', 'held')),
    kind text,
    input_row jsonb NOT NULL,
    result jsonb,
    flags jsonb NOT NULL DEFAULT '[]',
    raw_reply text,
    error text,
    cost numeric,
    provider text,
    tokens_in int,
    tokens_out int,
    tokens_reasoning int,
    seconds numeric,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (category, radar_link)
);

-- The pairs a check-unjudged run chose, stored before the first paid call. A stopped check
-- continues with the same pairs even when the answer key grows meanwhile. The primary key is
-- (url, expert, version), so one Jev version has one set of pairs.
CREATE TABLE IF NOT EXISTS match_checks (
    url text NOT NULL,
    expert text NOT NULL,
    version text NOT NULL,
    seed int NOT NULL,
    band text NOT NULL,
    p0 numeric,
    p1 numeric,
    p2 numeric,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (url, expert, version)
);

CREATE INDEX IF NOT EXISTS match_checks_version_seed_idx ON match_checks (version, seed);

-- The two monthly amounts every paid command checks. One row only. The defaults from config.py are
-- stored here by apply_schema when the table is empty; applying the schema never changes the row.
CREATE TABLE IF NOT EXISTS spending_limits (
    id int PRIMARY KEY CHECK (id = 1),
    alert_usd numeric NOT NULL,
    stop_usd numeric NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT now()
);

-- Money held for paid calls that have started but not recorded their cost yet. One row per call,
-- written and settled under the spending_limits row lock, so two commands cannot both take the
-- last affordable dollars. An unresolved row means a cost could not be written: no new paid work
-- until `db_tool.py limits --clear-unresolved` counts it and releases it. An expired row belongs
-- to a process that died and is ignored.
CREATE TABLE IF NOT EXISTS spending_reservations (
    id bigserial PRIMARY KEY,
    amount numeric NOT NULL,
    note text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    unresolved boolean NOT NULL DEFAULT false
);

CREATE INDEX IF NOT EXISTS spending_reservations_expires_idx ON spending_reservations (expires_at);

-- Paid calls outside a run (matchmaker tests and checks), failed ones too, so no spending is hidden.
CREATE TABLE IF NOT EXISTS tool_costs (
    id bigserial PRIMARY KEY,
    tool text NOT NULL,
    cost numeric NOT NULL,
    ok boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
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
    finished_at timestamptz,
    cleared_at timestamptz
);

-- Retention cleared this run's answers and set this. It is set before the first batch, so an
-- export refuses a run that a stopped purge only partly cleared. The run row itself always stays.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS cleared_at timestamptz;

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

-- Retention: one entry per output row with only its expert and the kind of its error, so
-- v_job_experts keeps the same attorney counts and failed rows after output_rows is NULL.
-- NULL means this job's content was not cleared yet.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS cleared jsonb;

-- One row per finished step of a job. Written when the step ends, so a killed run keeps what it paid for.
CREATE TABLE IF NOT EXISTS job_steps (
    id bigserial PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES runs (id),
    job_id bigint NOT NULL REFERENCES jobs (id),
    attempt int NOT NULL,
    step text NOT NULL CHECK (step IN ('cache', 'download', 'native_text', 'ocr', 'read', 'match', 'extract', 'email_lookup')),
    status text NOT NULL CHECK (status IN ('ok', 'skipped', 'failed')),
    started_at timestamptz NOT NULL,
    duration_ms int NOT NULL,
    cost numeric NOT NULL DEFAULT 0,
    detail text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS job_steps_job_id_idx ON job_steps (job_id);
CREATE INDEX IF NOT EXISTS job_steps_run_id_idx ON job_steps (run_id);

-- The step names of an earlier version are widened to the list above; every existing step is kept.
ALTER TABLE job_steps DROP CONSTRAINT IF EXISTS job_steps_step_check;
ALTER TABLE job_steps ADD CONSTRAINT job_steps_step_check
    CHECK (step IN ('cache', 'download', 'native_text', 'ocr', 'read', 'match', 'extract', 'email_lookup'));

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS attempts int NOT NULL DEFAULT 0;

-- A job that may read the native text only: the claims filter says the complaint is unlikely to
-- fit, so a scan it cannot read is never sent to OCR. Old jobs read as false.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS no_ocr boolean NOT NULL DEFAULT false;

-- Who answered an AI step and how many tokens it took. Safe on a database made by an earlier
-- version: the columns are added with empty values and every existing step is kept.
ALTER TABLE job_steps ADD COLUMN IF NOT EXISTS provider text NOT NULL DEFAULT '';
ALTER TABLE job_steps ADD COLUMN IF NOT EXISTS tokens_in int NOT NULL DEFAULT 0;
ALTER TABLE job_steps ADD COLUMN IF NOT EXISTS tokens_out int NOT NULL DEFAULT 0;
ALTER TABLE job_steps ADD COLUMN IF NOT EXISTS tokens_reasoning int NOT NULL DEFAULT 0;

-- The read-only copy of Smartlead's own history. Nothing here is ever sent back to Smartlead.
CREATE TABLE IF NOT EXISTS smartlead_campaigns (
    id bigint PRIMARY KEY,
    name text,
    status text,
    client_id bigint,
    parent_campaign_id bigint,
    created_at timestamptz,
    track_settings jsonb,
    copied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS smartlead_categories (
    id bigint PRIMARY KEY,
    name text,
    sentiment text,
    copied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS smartlead_leads (
    map_id bigint PRIMARY KEY,
    campaign_id bigint,
    lead_id bigint,
    email text,
    first_name text,
    last_name text,
    phone_number text,
    company_name text,
    website text,
    location text,
    status text,
    category text,
    is_unsubscribed boolean,
    unsubscribed_clients jsonb,
    last_sequence int,
    open_count int,
    reply_count int,
    created_at timestamptz,
    custom_fields jsonb,
    copied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS smartlead_emails (
    stats_id text PRIMARY KEY,
    campaign_id bigint,
    lead_email text,
    lead_name text,
    lead_category text,
    sequence_number int,
    variant_id int,
    subject text,
    body text,
    sent_time timestamptz,
    open_time timestamptz,
    click_time timestamptz,
    reply_time timestamptz,
    is_unsubscribed boolean,
    is_bounced boolean,
    sender_bounce boolean,
    ignore_reply boolean,
    copied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS smartlead_progress (
    campaign_id bigint PRIMARY KEY,
    leads_copied int,
    leads_done_at timestamptz,
    emails_offset int DEFAULT 0,
    emails_total int,
    emails_stored int,
    emails_done_at timestamptz,
    error text
);

CREATE INDEX IF NOT EXISTS smartlead_leads_email_idx ON smartlead_leads (email);
CREATE INDEX IF NOT EXISTS smartlead_leads_campaign_id_idx ON smartlead_leads (campaign_id);
CREATE INDEX IF NOT EXISTS smartlead_emails_lead_email_idx ON smartlead_emails (lead_email);
CREATE INDEX IF NOT EXISTS smartlead_emails_campaign_id_idx ON smartlead_emails (campaign_id);

-- The read-only copy of HubSpot's expert contacts. A contact is copied when it has any one of the
-- five signs in `signs` (Contact Type Expert, a bio, a CV, an hourly rate, a referral fee), so a
-- contact with no Contact Type at all is kept when it has a bio. `properties` holds every copied
-- property exactly as HubSpot returned it. A contact that stops matching is marked in `gone_at`,
-- never deleted, and keeps its first_seen_at. w9 and documents are never copied.
CREATE TABLE IF NOT EXISTS hubspot_experts (
    contact_id bigint PRIMARY KEY,
    first_name text,
    last_name text,
    email text,
    phone text,
    company text,
    job_title text,
    lifecycle_stage text,
    contact_type text,
    expert_specialty text,
    expert_bio text,
    cv text,
    cleaned_cv text,
    fee_schedule text,
    litigation_history text,
    hourly_rate numeric,
    referral_fee numeric,
    signs text[],
    properties jsonb,
    hs_created_at timestamptz,
    hs_updated_at timestamptz,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    copied_at timestamptz NOT NULL DEFAULT now(),
    gone_at timestamptz
);

-- The client's "Active retainer" checkbox (added 2026-12-06). Blank in HubSpot is stored false.
ALTER TABLE hubspot_experts ADD COLUMN IF NOT EXISTS active_retainer boolean NOT NULL DEFAULT false;

CREATE INDEX IF NOT EXISTS hubspot_experts_email_idx ON hubspot_experts (email);
CREATE INDEX IF NOT EXISTS hubspot_experts_contact_type_idx ON hubspot_experts (contact_type);

-- Which HubSpot contact is which expert prompt key. One contact may belong to several prompt
-- keys (one person, two specialties). No foreign key: the copy is rebuilt and gone contacts are
-- kept, so the link command checks that the contact exists instead. Never readable by Grafana.
CREATE TABLE IF NOT EXISTS expert_contacts (
    expert text PRIMARY KEY,
    contact_id bigint NOT NULL,
    linked_at timestamptz NOT NULL DEFAULT now()
);

-- Read-only views for Grafana. No attorney name, email, phone or address is reachable here,
-- and no view hands out output_rows or input_row as a whole.
-- The views are dropped before creation because a new column (live, state, in_progress) cannot
-- be added with CREATE OR REPLACE VIEW. They hold no data, so this is safe to run again.
DROP VIEW IF EXISTS v_month, v_job_experts, v_spend, v_steps, v_runs, v_jobs, v_run_live CASCADE;

-- One row per run and whether its process is alive right now. A live run holds the advisory
-- run lock on a connection of its own (run_lock.py, class id 482013, object id is the run id).
-- PostgreSQL keeps that lock in pg_locks and drops it when the process dies.
CREATE OR REPLACE VIEW v_run_live AS
SELECT
    r.id AS run_id,
    EXISTS (
        SELECT 1
        FROM pg_locks l
        WHERE l.locktype = 'advisory'
          AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND l.classid::bigint = 482013
          AND l.objid::bigint = r.id
          AND l.objsubid = 2
          AND l.granted
    ) AS live
FROM runs r;

-- One row per job, with only the first output row. An error from before task 017 sits in that
-- output row instead of jobs.error, so both are read. The error and the step detail go through
-- the same email scrubbing rule as job_steps.detail. A finished row with an error has status
-- 'failed', so the screens can filter and colour failed rows the same way as v_runs counts them.
-- in_progress is a working row of a live run: a working row whose process died is not moving.
CREATE OR REPLACE VIEW v_jobs AS
WITH job_rows AS (
    SELECT
        j.*,
        regexp_replace(
            coalesce(
                nullif(j.error, ''),
                nullif(j.output_rows->0->>'download_error', ''),
                nullif(j.output_rows->0->>'extract_error', '')
            ),
            '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '<email>', 'g'
        ) AS clean_error
    FROM jobs j
)
SELECT
    j.run_id,
    j.id AS job_id,
    j.row_index,
    r.expert,
    CASE WHEN j.status = 'done' AND j.clean_error IS NOT NULL THEN 'failed' ELSE j.status END AS status,
    j.attempts,
    j.cost,
    round(extract(epoch FROM (coalesce(j.finished_at, now()) - j.started_at)), 1) AS seconds,
    j.clean_error AS error,
    coalesce(nullif(j.input_row->>'Complaint Link', ''), j.output_rows->0->>'pdf_url') AS complaint_link,
    coalesce(
        nullif(j.output_rows->0->>'case_name_short', ''),
        (
            SELECT field.value
            FROM jsonb_each_text(j.output_rows->0) AS field
            WHERE field.key ~ '^case_name_short_' AND field.value <> ''
            ORDER BY field.key
            LIMIT 1
        )
    ) AS case_name_short,
    j.output_rows->0->>'expert_fit' AS expert_fit,
    j.output_rows->0->>'confidence_score' AS confidence_score,
    j.output_rows->0->>'nature_of_suit' AS nature_of_suit,
    CASE
        WHEN j.output_rows->0->>'ocr_used' IN ('TRUE', 'true') THEN true
        WHEN j.output_rows->0->>'ocr_used' IN ('FALSE', 'false') THEN false
    END AS ocr_used,
    j.output_rows->0->>'extract_warning' AS extract_warning,
    CASE WHEN j.status = 'working' AND l.live THEN true ELSE false END AS in_progress
FROM job_rows j
JOIN runs r ON r.id = j.run_id
JOIN v_run_live l ON l.run_id = j.run_id;

-- One row per job and expert, from the output rows of every run, match runs and expert runs
-- alike. attorneys is how many output rows that expert has in the job, a count and no data.
-- No name, email, phone or summary is reachable here, and the error is scrubbed like v_jobs.
-- The error is the expert's own: jobs.error is the first failure of the complaint, so it would
-- show one expert's failure on every expert of that complaint.
CREATE OR REPLACE VIEW v_job_experts AS
WITH job_rows AS (
    SELECT
        j.run_id,
        j.id AS job_id,
        j.row_index,
        item.value AS output_row
    FROM jobs j
    CROSS JOIN LATERAL jsonb_array_elements(coalesce(j.output_rows, j.cleared, '[]'::jsonb)) AS item
),
clean_rows AS (
    SELECT
        run_id,
        job_id,
        row_index,
        coalesce(output_row->>'expert', '') AS expert,
        nullif(output_row->>'match_rank', '') AS match_rank,
        nullif(output_row->>'match_percent', '')::numeric AS match_percent,
        nullif(output_row->>'expert_fit', '') AS expert_fit,
        regexp_replace(
            coalesce(
                nullif(output_row->>'download_error', ''),
                nullif(output_row->>'extract_error', ''),
                nullif(output_row->>'error', '')
            ),
            '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '<email>', 'g'
        ) AS error
    FROM job_rows
)
SELECT
    run_id,
    job_id,
    row_index,
    expert,
    match_rank,
    match_percent,
    expert_fit,
    error,
    count(*) AS attorneys
FROM clean_rows
GROUP BY run_id, job_id, row_index, expert, match_rank, match_percent, expert_fit, error;

-- One row per run. The job counts come from v_jobs, so v_runs and v_jobs cannot disagree on
-- failures. state tells a live run from one whose process died while its status still says
-- running. A resumed run is live while its status still says stopped, so it counts as running.
-- Rows working in an interrupted run are not in progress (see v_jobs.in_progress).
CREATE OR REPLACE VIEW v_runs AS
WITH job_counts AS (
    SELECT
        run_id,
        count(*) AS jobs_total,
        count(*) FILTER (WHERE status = 'done') AS jobs_done,
        count(*) FILTER (WHERE status = 'working') AS jobs_working,
        count(*) FILTER (WHERE status = 'queued') AS jobs_queued,
        count(*) FILTER (WHERE status = 'failed') AS jobs_failed,
        coalesce(sum(cost), 0) AS jobs_cost
    FROM v_jobs
    GROUP BY run_id
),
step_costs AS (
    SELECT run_id, coalesce(sum(cost), 0) AS steps_cost
    FROM job_steps
    GROUP BY run_id
)
SELECT
    r.id AS run_id,
    r.expert,
    r.status,
    l.live,
    CASE
        WHEN l.live AND r.status <> 'finished' THEN 'running'
        WHEN r.status = 'running' THEN 'interrupted'
        ELSE r.status
    END AS state,
    r.input_tab,
    r.output_tab,
    r.settings->'board'->>'expert_label' AS board_label,
    (r.settings->'board'->>'row_index')::int AS board_row,
    r.created_at,
    r.finished_at,
    coalesce(j.jobs_total, 0) AS jobs_total,
    coalesce(j.jobs_done, 0) AS jobs_done,
    coalesce(j.jobs_working, 0) AS jobs_working,
    coalesce(j.jobs_queued, 0) AS jobs_queued,
    coalesce(j.jobs_failed, 0) AS jobs_failed,
    coalesce(j.jobs_cost, 0) AS jobs_cost,
    coalesce(s.steps_cost, 0) AS steps_cost,
    CASE
        WHEN coalesce(j.jobs_total, 0) = 0 THEN 0
        ELSE round(100.0 * (coalesce(j.jobs_done, 0) + coalesce(j.jobs_failed, 0)) / j.jobs_total, 1)
    END AS percent_done,
    CASE
        WHEN coalesce(j.jobs_total, 0) = 0 THEN 0
        ELSE round((coalesce(j.jobs_done, 0) + coalesce(j.jobs_failed, 0))
                   / nullif(extract(epoch FROM (coalesce(r.finished_at, now()) - r.created_at)) / 60.0, 0), 1)
    END AS rows_per_minute
FROM runs r
LEFT JOIN job_counts j ON j.run_id = r.id
LEFT JOIN step_costs s ON s.run_id = r.id
JOIN v_run_live l ON l.run_id = r.id;

CREATE OR REPLACE VIEW v_steps AS
SELECT
    s.id,
    s.run_id,
    s.job_id,
    s.attempt,
    s.step,
    s.status,
    s.started_at,
    s.duration_ms,
    s.cost,
    regexp_replace(s.detail, '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '<email>', 'g') AS detail,
    r.expert,
    j.row_index,
    s.provider,
    s.tokens_in,
    s.tokens_out,
    s.tokens_reasoning
FROM job_steps s
JOIN runs r ON r.id = s.run_id
JOIN jobs j ON j.id = s.job_id;

-- Every dollar spent, with the time the call ended: the steps of the runs and the tools' own calls.
CREATE OR REPLACE VIEW v_spend AS
SELECT s.started_at + make_interval(secs => s.duration_ms / 1000.0) AS spent_at, s.cost, 'run' AS source
FROM job_steps s
WHERE s.cost > 0
UNION ALL
SELECT c.created_at, c.cost, c.tool
FROM tool_costs c;

-- This month's spending against the two amounts. The defaults are not written here: apply_schema
-- stores them as the one row of spending_limits, so config.py is the only place they live.
CREATE OR REPLACE VIEW v_month AS
SELECT
    (date_trunc('month', now() AT TIME ZONE 'UTC'))::date AS month,
    (
        SELECT coalesce(sum(cost), 0)
        FROM v_spend
        WHERE spent_at >= (date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
    ) AS spent,
    l.alert_usd AS alert,
    l.stop_usd AS stop
FROM spending_limits l
WHERE l.id = 1;
