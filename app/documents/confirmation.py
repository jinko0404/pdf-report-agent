import json
import logging
import os
import re
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from app.documents.indexing import build_index
from app.documents.metrics import enrich_document
from app.documents.vector_index import index_embeddings
from app.storage.database import connect_database

logger = logging.getLogger(__name__)


class ReportNotFound(Exception):
    pass


class RevisionConflict(Exception):
    pass


def _lock_report(conn, report_id: str) -> tuple | None:
    return conn.execute("""
        SELECT state, active_revision, draft_revision
        FROM report_agent.reports WHERE report_id = %s FOR UPDATE
        """, (report_id,)).fetchone()


def enqueue_confirmation(report_id: str, base: int | None, draft: int, request_id: str) -> dict:
    job_id = uuid4().hex
    with connect_database() as conn:
        report = _lock_report(conn, report_id)
        if not report or report[0] == "deleting":
            raise ReportNotFound
        if report[0] not in {"review", "ready"} or report[1:] != (base, draft):
            raise RevisionConflict
        conn.execute("""
            INSERT INTO report_agent.jobs
            (job_id, request_id, kind, report_id, target_revision, state, stage)
            VALUES (%s, %s, 'index', %s, %s, 'queued', 'indexing')
            """, (job_id, request_id, report_id, draft))
        conn.execute("""
            UPDATE report_agent.reports SET state = 'indexing', updated_at = now() WHERE report_id = %s
            """, (report_id,))
    return {"report_id": report_id, "job_id": job_id, "request_id": request_id}


def _publish_version(conn, directory: Path, report_id: str, base: int | None, draft: int) -> dict:
    if _lock_report(conn, report_id) != ("indexing", base, draft):
        raise RevisionConflict
    document = json.loads((directory / "draft.json").read_text(encoding="utf-8"))
    if (document["report_id"], document["base_revision"], document["draft_revision"]) != (report_id, base, draft):
        raise RevisionConflict

    revision = (base or 0) + 1
    # Upgrade drafts created before structured metrics were introduced.
    if document.get("schema_version") == 1:
        enrich_document(document["metadata"], document["pages"])
        document["schema_version"] = 2
    document.pop("draft_revision")
    document["revision"] = revision
    filename = f"v{revision}.json"
    encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    output = directory / filename
    with TemporaryDirectory(dir=directory, prefix=".confirm-") as staging:
        staged = Path(staging) / filename
        staged.write_bytes(encoded)
        conn.execute("""
            INSERT INTO report_agent.report_versions (report_id, revision, json_path, json_sha256, page_count)
            VALUES (%s, %s, %s, %s, %s)
            """, (report_id, revision, f"reports/{report_id}/{filename}", sha256(encoded).hexdigest(), document["page_count"]))
        counts = build_index(conn, report_id, revision, document)
        counts["embeddings"] = index_embeddings(conn, report_id, revision)
        for query in (
            "DELETE FROM report_agent.chunks WHERE report_id = %s AND revision <> %s",
            "DELETE FROM report_agent.metric_cells WHERE report_id = %s AND revision <> %s",
        ):
            conn.execute(query, (report_id, revision))
        conn.execute("""
            UPDATE report_agent.reports
            SET active_revision = %s, issuer = %s, draft_revision = NULL, state = 'ready', reviewed = true, updated_at = now()
            WHERE report_id = %s
            """, (revision, document["metadata"].get("issuer"), report_id))
        # Publish without replacing any previous file. A DB rollback keeps this file hidden.
        os.link(staged, output)
    return {"report_id": report_id, "revision": revision, "state": "ready", **counts}


def finish_confirmation(storage: Path, report_id: str, job_id: str, base: int | None, draft: int) -> None:
    try:
        with connect_database() as conn:
            claimed = conn.execute("""
                UPDATE report_agent.jobs SET state = 'running', started_at = now()
                WHERE job_id = %s AND kind = 'index' AND state = 'queued' RETURNING job_id
                """, (job_id,)).fetchone()
        if not claimed:
            return
        try:
            with connect_database() as conn:
                result = _publish_version(conn, storage / "reports" / report_id, report_id, base, draft)
                conn.execute("""
                    UPDATE report_agent.jobs SET state = 'completed', result = %s, completed_at = now()
                    WHERE job_id = %s
                    """, (Jsonb(result), job_id))
        except (RevisionConflict, OSError, ValueError, KeyError, psycopg.Error) as exc:
            conflict = isinstance(exc, RevisionConflict)
            error = {"code": "REVISION_CONFLICT" if conflict else "INDEXING_FAILED",
                     "message": "초안 버전이 변경되었습니다." if conflict else "확정본을 저장하거나 색인할 수 없습니다.",
                     "stage": "indexing", "retryable": not conflict}
            with connect_database() as conn:
                conn.execute("""
                    UPDATE report_agent.reports SET state = CASE WHEN active_revision IS NULL THEN 'review' ELSE 'ready' END,
                        updated_at = now()
                    WHERE report_id = %s AND state = 'indexing'
                      AND active_revision IS NOT DISTINCT FROM %s::integer AND draft_revision = %s
                    """, (report_id, base, draft))
                conn.execute("""
                    UPDATE report_agent.jobs SET state = 'failed', error = %s, completed_at = now()
                    WHERE job_id = %s
                    """, (Jsonb(error), job_id))
    except psycopg.Error:
        logger.error("Could not update indexing job %s", job_id)


def delete_report(report_id: str, storage: Path) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", report_id):
        raise ReportNotFound

    # Hide the document before touching files. Workers own extracting/indexing reports.
    with connect_database() as conn:
        report = _lock_report(conn, report_id)
        if report is None:
            raise ReportNotFound
        if report[0] in {"extracting", "indexing"}:
            raise RevisionConflict
        conn.execute("""
            UPDATE report_agent.reports SET state = 'deleting', updated_at = now()
            WHERE report_id = %s AND state <> 'deleting'
            """, (report_id,))

    # Serialize retries. A cleanup error leaves the committed deleting state in place.
    with connect_database() as conn:
        if _lock_report(conn, report_id) is None:
            return
        directory = storage.resolve() / "reports" / report_id
        if directory.parent.resolve() != directory.parent or directory.resolve() != directory or directory.is_symlink():
            raise OSError("Invalid report storage path")
        if directory.exists():
            rmtree(directory)
        # Version, chunk, period and cell rows cascade. Keep completed job records.
        conn.execute("DELETE FROM report_agent.reports WHERE report_id = %s", (report_id,))


def original_pdf_path(
    report_id: str, storage: Path, *, revision: int | None = None, target_kind: str = "active",
) -> Path | None:
    if not re.fullmatch(r"[0-9a-f]{32}", report_id):
        return None
    with connect_database() as conn:
        visible = conn.execute("""
            SELECT active_revision, draft_revision FROM report_agent.reports\n            WHERE report_id = %s AND state <> 'deleting'
            """, (report_id,)).fetchone()
    if not visible:
        return None
    if revision is not None and visible[0 if target_kind == "active" else 1] != revision:
        raise RevisionConflict
    path = storage / "reports" / report_id / "original.pdf"
    return path if path.is_file() else None
