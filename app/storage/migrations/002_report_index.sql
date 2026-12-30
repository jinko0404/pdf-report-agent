CREATE TABLE report_agent.report_versions (
    report_id text NOT NULL REFERENCES report_agent.reports (report_id) ON DELETE CASCADE,
    revision integer NOT NULL CHECK (revision > 0),
    json_path text NOT NULL,
    json_sha256 text NOT NULL CHECK (json_sha256 ~ '^[0-9a-f]{64}$'),
    page_count integer NOT NULL CHECK (page_count > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_id, revision)
);

ALTER TABLE report_agent.reports
    ADD CONSTRAINT reports_active_version_fk
    FOREIGN KEY (report_id, active_revision)
    REFERENCES report_agent.report_versions (report_id, revision)
    DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE report_agent.metric_cells (
    report_id text NOT NULL,
    revision integer NOT NULL,
    page integer NOT NULL CHECK (page > 0),
    table_id text NOT NULL,
    cell_id text NOT NULL,
    company text,
    segment text,
    scope text,
    excluded_entities jsonb,
    metric_key text,
    report_period text,
    data_period text,
    period_type text,
    column_role text,
    row_label text,
    column_label text,
    unit text,
    raw_value text,
    display_value text,
    normalized_value numeric,
    status text NOT NULL CHECK (status IN ('valid', 'not_provided', 'needs_review')),
    CHECK (status = 'valid' OR normalized_value IS NULL),
    PRIMARY KEY (report_id, revision, page, table_id, cell_id),
    FOREIGN KEY (report_id, revision) REFERENCES report_agent.report_versions ON DELETE CASCADE
);

CREATE INDEX metric_cells_lookup_idx
    ON report_agent.metric_cells (company, segment, metric_key, data_period, scope, period_type);

CREATE TABLE report_agent.chunks (
    chunk_id text PRIMARY KEY,
    report_id text NOT NULL,
    revision integer NOT NULL,
    page integer NOT NULL CHECK (page > 0),
    kind text NOT NULL CHECK (kind IN ('paragraph', 'table_row')),
    text text NOT NULL,
    source_refs jsonb NOT NULL,
    index_version text NOT NULL,
    FOREIGN KEY (report_id, revision) REFERENCES report_agent.report_versions ON DELETE CASCADE
);

CREATE INDEX chunks_report_revision_page_idx ON report_agent.chunks (report_id, revision, page);
CREATE INDEX chunks_text_idx ON report_agent.chunks
    USING gin (to_tsvector('simple', text));

CREATE TABLE report_agent.chunk_periods (
    chunk_id text NOT NULL REFERENCES report_agent.chunks ON DELETE CASCADE,
    data_period text NOT NULL,
    period_type text NOT NULL CHECK (period_type IN ('quarter', 'annual', 'ytd')),
    PRIMARY KEY (chunk_id, data_period, period_type)
);

CREATE INDEX chunk_periods_lookup_idx ON report_agent.chunk_periods (data_period, period_type, chunk_id);
