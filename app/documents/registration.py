import json
import logging
import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pdfplumber.utils.exceptions import PdfminerException
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.documents.confirmation import RevisionConflict
from app.documents.extraction import NoExtractableText, extract_document, save_extraction
from app.storage.database import connect_database

logger = logging.getLogger(__name__)
PDF_ERRORS = (PdfReadError, ValueError, KeyError, TypeError, IndexError, RecursionError)


class InvalidPDF(Exception):
    pass


def register_upload(source: BinaryIO, storage: Path, request_id: str) -> tuple[dict, Path | None]:
    reports = storage / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=reports, prefix=".upload-") as directory:
        staged = Path(directory) / "upload.pdf"
        digest = sha256()
        with staged.open("wb") as target:
            while block := source.read(1024 * 1024):
                digest.update(block)
                target.write(block)
        try:
            with staged.open("rb") as pdf:
                reader = PdfReader(pdf, strict=True)
                if reader.is_encrypted or not len(reader.pages):
                    raise InvalidPDF
        except PDF_ERRORS as exc:
            raise InvalidPDF from exc

        report_id = uuid4().hex
        job_id = uuid4().hex
        with connect_database() as conn:
            with conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    """
                    INSERT INTO report_agent.reports (report_id, sha256, state)
                    VALUES (%s, %s, 'extracting')
                    ON CONFLICT (sha256) DO NOTHING RETURNING report_id
                    """,
                    (report_id, digest.hexdigest()),
                )
                if cursor.fetchone() is None:
                    cursor.execute(
                        "SELECT report_id, state FROM report_agent.reports WHERE sha256 = %s",
                        (digest.hexdigest(),),
                    )
                    return {**cursor.fetchone(), "duplicate": True}, None

                cursor.execute(
                    """
                    INSERT INTO report_agent.jobs (job_id, request_id, kind, report_id, state, stage)
                    VALUES (%s, %s, 'register', %s, 'queued', 'registration')
                    """,
                    (job_id, request_id, report_id),
                )
                original = reports / report_id / "original.pdf"
                original.parent.mkdir()
                staged.replace(original)

    return {"report_id": report_id, "job_id": job_id, "request_id": request_id}, original


def get_job(job_id: str) -> dict | None:
    with connect_database() as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT job_id, request_id, kind, report_id, state, stage, progress, result, error
                FROM report_agent.jobs WHERE job_id = %s
                """,
                (job_id,),
            )
            return cursor.fetchone()


def list_report_summaries(
    report_periods: list[str] | None, state: str | None, sort: str,
) -> list[dict]:
    with connect_database() as conn, conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT report_id, title, issuer, report_period, published_at, published_precision,
                   state, active_revision, draft_revision
            FROM report_agent.reports
            WHERE state <> 'deleting'
              AND (%(periods)s::text[] IS NULL OR report_period = ANY(%(periods)s::text[]))
              AND (%(state)s::text IS NULL OR state = %(state)s)
            ORDER BY CASE WHEN %(sort)s = 'published_at_desc' THEN published_at END DESC NULLS LAST,
                     report_period DESC NULLS LAST, created_at DESC, report_id
            """, {"periods": report_periods, "state": state, "sort": sort}).fetchall()


def get_report_view(
    report_id: str, view: str, storage: Path, *, expected_revision: int | None = None,
) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{32}", report_id):
        return None
    with connect_database() as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                '''
                SELECT r.report_id, r.state, r.active_revision, r.draft_revision,
                       (SELECT job_id FROM report_agent.jobs WHERE report_id = r.report_id
                        ORDER BY created_at DESC, job_id DESC LIMIT 1) AS latest_job_id
                FROM report_agent.reports r WHERE r.report_id = %s AND r.state <> 'deleting'
                ''',
                (report_id,),
            )
            report = cursor.fetchone()
    if report is None:
        return None
    revision = report["draft_revision"] if view == "draft" else report["active_revision"]
    if expected_revision is not None and revision != expected_revision:
        raise RevisionConflict
    if revision is None:
        return {**report, "document": None}

    name = "draft.json" if view == "draft" else f"v{revision}.json"
    document = json.loads((storage / "reports" / report_id / name).read_text(encoding="utf-8"))
    if expected_revision is not None:
        revision_field = "draft_revision" if view == "draft" else "revision"
        if document.get(revision_field) != expected_revision or document.get("report_id") != report_id:
            raise RevisionConflict
    elif view == "draft" and document["draft_revision"] != revision:
        raise ValueError("Draft version does not match the database")
    pages = document["pages"]
    return {
        **report,
        "title": document["metadata"]["title"],
        "base_revision": document.get("base_revision") if view == "draft" else revision,
        "draft_revision": report["draft_revision"] if view == "draft" else None,
        "document": {
            "view": view, "revision": revision, "metadata": document["metadata"],
            "page_count": document["page_count"], "pages": pages,
            "cells": [cell for page in pages for table in page["tables"] for cell in table["cells"]],
            "summary": document["summary"],
        },
    }


def finish_registration(report_id: str, job_id: str, original: Path) -> None:
    try:
        with connect_database() as conn:
            claimed = conn.execute(
                """
                UPDATE report_agent.jobs SET state = 'running', stage = 'pdf_extraction', started_at = now()
                WHERE job_id = %s AND state = 'queued' RETURNING job_id
                """,
                (job_id,),
            ).fetchone()
        if not claimed:
            return

        error = None
        metadata = {}
        try:
            document = extract_document(original, report_id)
            save_extraction(original, document)
            metadata = document["metadata"]
        except NoExtractableText:
            error = {"code": "NO_EXTRACTABLE_TEXT", "message": "PDF에 추출할 수 있는 텍스트가 없습니다."}
        except (*PDF_ERRORS, PdfminerException):
            error = {"code": "INVALID_PDF", "message": "PDF 페이지를 읽을 수 없습니다."}
        except OSError:
            error = {"code": "REGISTRATION_FAILED", "message": "원본 또는 추출 파일을 처리할 수 없습니다."}

        if error:
            error.update(stage="pdf_extraction", retryable=error["code"] == "REGISTRATION_FAILED")
        result = None if error else {"report_id": report_id, "state": "review"}
        with connect_database() as conn:
            conn.execute(
                """
                UPDATE report_agent.reports
                SET state = %s, draft_revision = %s, title = %s, issuer = %s, report_period = %s,
                    published_at = %s, published_precision = %s, updated_at = now()
                WHERE report_id = %s
                """,
                (
                    "failed" if error else "review", None if error else 1,
                    metadata.get("title"), metadata.get("issuer"), metadata.get("report_period"),
                    metadata.get("published_at"), metadata.get("published_precision"), report_id,
                ),
            )
            conn.execute(
                """
                UPDATE report_agent.jobs
                SET state = %s, result = %s, error = %s, completed_at = now()
                WHERE job_id = %s
                """,
                (
                    "failed" if error else "completed",
                    Jsonb(result) if result else None,
                    Jsonb(error) if error else None,
                    job_id,
                ),
            )
    except psycopg.Error:
        logger.error("Could not update registration job %s", job_id)
