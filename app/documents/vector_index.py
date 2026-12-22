import logging

from pgvector import Vector
from pgvector.psycopg import register_vector
from psycopg import Connection

from app.documents.embeddings import EMBEDDING_VERSION, EmbeddingUnavailable, embed

logger = logging.getLogger(__name__)


def index_embeddings(conn: Connection, report_id: str, revision: int) -> int:
    rows = conn.execute("""
        SELECT chunk_id, text FROM report_agent.chunks
        WHERE report_id = %s AND revision = %s AND embedding_version IS DISTINCT FROM %s
        ORDER BY page, chunk_id
        """, (report_id, revision, EMBEDDING_VERSION)).fetchall()
    if not rows:
        return 0
    try:
        vectors = embed([text for _, text in rows])
    except EmbeddingUnavailable:
        logger.warning("Local embeddings unavailable for report %s revision %s", report_id, revision)
        return 0
    register_vector(conn)
    with conn.cursor() as cursor:
        cursor.executemany("""
            UPDATE report_agent.chunks SET embedding = %s, embedding_version = %s WHERE chunk_id = %s
            """, [(Vector(vector), EMBEDDING_VERSION, chunk_id)
                  for (chunk_id, _), vector in zip(rows, vectors, strict=True)])
    return len(rows)
