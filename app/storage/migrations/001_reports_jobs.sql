CREATE SCHEMA report_agent;

CREATE TABLE report_agent.reports (
    report_id text PRIMARY KEY,
    sha256 text NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    title text,
    keywords jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(keywords) = 'array'),
    issuer text,
    report_period text,
    published_at text,
    published_precision text,
    active_revision integer CHECK (active_revision > 0),
    draft_revision integer CHECK (draft_revision > 0),
    state text NOT NULL CHECK (state IN ('extracting', 'review', 'indexing', 'ready', 'failed', 'deleting')),
    reviewed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX reports_period_state_idx ON report_agent.reports (report_period, state);
CREATE INDEX reports_published_at_idx ON report_agent.reports (published_at);

CREATE TABLE report_agent.jobs (
    job_id text PRIMARY KEY,
    request_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('register', 'index')),
    report_id text NOT NULL,
    target_revision integer CHECK (target_revision > 0),
    state text NOT NULL CHECK (state IN ('queued', 'running', 'completed', 'failed')),
    stage text,
    progress jsonb,
    result jsonb,
    error jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz,
    previous_job_id text REFERENCES report_agent.jobs (job_id),
    CHECK (
        (state IN ('queued', 'running') AND result IS NULL AND error IS NULL)
        OR (state = 'completed' AND result IS NOT NULL AND jsonb_typeof(result) = 'object' AND error IS NULL)
        OR (state = 'failed' AND result IS NULL AND error IS NOT NULL AND jsonb_typeof(error) = 'object')
    )
);

CREATE INDEX jobs_state_created_at_idx ON report_agent.jobs (state, created_at);
CREATE INDEX jobs_report_created_at_idx ON report_agent.jobs (report_id, created_at);
