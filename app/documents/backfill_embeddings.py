from app.documents.vector_index import index_embeddings
from app.storage.database import connect_database


def backfill() -> int:
    with connect_database() as conn:
        reports = conn.execute("""
            SELECT report_id FROM report_agent.reports
            WHERE active_revision IS NOT NULL AND state <> 'deleting'
            ORDER BY report_id
            """).fetchall()
    total = 0
    for (report_id,) in reports:
        with connect_database() as conn:
            row = conn.execute("""
                SELECT active_revision FROM report_agent.reports
                WHERE report_id = %s AND state <> 'deleting' FOR UPDATE
                """, (report_id,)).fetchone()
            if row and row[0] is not None:
                total += index_embeddings(conn, report_id, row[0])
    return total


if __name__ == "__main__":
    print(f"Embeddings stored: {backfill()}")
