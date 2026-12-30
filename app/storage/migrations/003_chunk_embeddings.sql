ALTER TABLE report_agent.chunks
    ADD COLUMN embedding vector(384),
    ADD COLUMN embedding_version text,
    ADD CONSTRAINT chunks_embedding_version_check
        CHECK ((embedding IS NULL) = (embedding_version IS NULL));
GRANT UPDATE (embedding, embedding_version)
    ON report_agent.chunks TO personal_report_agent_app;
