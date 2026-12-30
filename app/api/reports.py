from os import environ
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from fastapi import APIRouter, BackgroundTasks, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from openai import APITimeoutError

from app.agent.model import create_chat_model
from app.agent.summary import summarize_report

from app.documents.confirmation import (
    ReportNotFound,
    RevisionConflict,
    delete_report,
    enqueue_confirmation,
    finish_confirmation,
    original_pdf_path,
)

from app.documents.registration import (
    InvalidPDF, finish_registration, get_job, get_report_view, list_report_summaries, register_upload,
)

router = APIRouter(prefix="/api")
DEFAULT_STORAGE = Path(__file__).resolve().parents[2] / "storage"


def api_error(status: int, request_id: str, code: str, stage: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "request_id": request_id,
        "error": {"code": code, "stage": stage, "message": message, "retryable": status in {502, 503, 504}},
    })


@router.get("/reports", response_model=None)
def list_reports(
    report_periods: Annotated[list[str] | None, Query(max_length=100)] = None,
    state: Literal["extracting", "review", "indexing", "ready", "failed", "deleting"] | None = None,
    sort: Literal["report_period_desc", "published_at_desc"] = "report_period_desc",
) -> dict | JSONResponse:
    request_id = uuid4().hex
    try:
        items = list_report_summaries(report_periods, state, sort)
    except psycopg.Error:
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "report_list", "보고서 목록을 읽을 수 없습니다.")
    return {"request_id": request_id, "items": items}


@router.post("/reports", status_code=202)
def upload_report(
    background_tasks: BackgroundTasks,
    file: Annotated[UploadFile, File()],
    registration_mode: Annotated[Literal["review"], Form()] = "review",
) -> JSONResponse:
    request_id = uuid4().hex
    storage = Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE)))
    try:
        payload, original = register_upload(file.file, storage, request_id)
    except InvalidPDF:
        return api_error(422, request_id, "INVALID_PDF", "upload", "읽을 수 없는 PDF입니다.")
    except (OSError, psycopg.Error):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "upload", "문서 저장소를 사용할 수 없습니다.")

    if original is None:
        return JSONResponse(status_code=200, content=payload)
    background_tasks.add_task(finish_registration, payload["report_id"], payload["job_id"], original)
    return JSONResponse(status_code=202, content=payload)


@router.get("/jobs/{job_id}", response_model=None)
def read_job(job_id: str) -> dict | JSONResponse:
    request_id = uuid4().hex
    try:
        job = get_job(job_id)
    except psycopg.Error:
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "job_lookup", "작업 저장소를 사용할 수 없습니다.")
    if job is None:
        return api_error(404, request_id, "JOB_NOT_FOUND", "job_lookup", "등록된 작업을 찾을 수 없습니다.")
    return job


@router.get("/reports/{report_id}", response_model=None)
def read_report(report_id: str, view: Literal["active", "draft"] = "active") -> dict | JSONResponse:
    request_id = uuid4().hex
    storage = Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE)))
    try:
        report = get_report_view(report_id, view, storage)
    except (OSError, KeyError, ValueError, psycopg.Error):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "report_lookup", "문서 저장소를 사용할 수 없습니다.")
    if report is None:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "report_lookup", "등록된 문서를 찾을 수 없습니다.")
    if report["document"] is None:
        return api_error(404, request_id, "REPORT_VIEW_NOT_FOUND", "report_lookup", "요청한 문서 버전을 찾을 수 없습니다.")
    return report


class Confirmation(BaseModel):
    base_revision: Annotated[int, Field(strict=True, gt=0)] | None
    draft_revision: Annotated[int, Field(strict=True, gt=0)]


@router.post("/reports/{report_id}/confirm", status_code=202)
def confirm_report(report_id: str, body: Confirmation, background_tasks: BackgroundTasks) -> JSONResponse:
    request_id = uuid4().hex
    storage = Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE)))
    try:
        payload = enqueue_confirmation(report_id, body.base_revision, body.draft_revision, request_id)
    except ReportNotFound:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "confirm", "등록된 문서를 찾을 수 없습니다.")
    except RevisionConflict:
        return api_error(409, request_id, "REVISION_CONFLICT", "confirm", "현재 버전에서 초안을 다시 확인해 주세요.")
    except psycopg.Error:
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "confirm", "문서 저장소를 사용할 수 없습니다.")
    background_tasks.add_task(
        finish_confirmation, storage, report_id, payload["job_id"], body.base_revision, body.draft_revision,
    )
    return JSONResponse(status_code=202, content=payload)


class SummaryRequest(BaseModel):
    target_kind: Literal["active", "draft"]
    revision: Annotated[int, Field(strict=True, gt=0)]
    mode: Literal["generate", "regenerate"]


@router.post("/reports/{report_id}/summary", response_model=None)
def generate_summary(report_id: str, body: SummaryRequest) -> dict | JSONResponse:
    request_id = uuid4().hex
    try:
        result = summarize_report(report_id, body.revision, create_chat_model(), kind=body.target_kind)
    except ReportNotFound:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "summary", "요약할 보고서를 찾을 수 없습니다.")
    except RevisionConflict:
        return api_error(409, request_id, "REVISION_CONFLICT", "summary", "대상 보고서의 버전이 바뀌었습니다.")
    except (APITimeoutError, TimeoutError):
        return api_error(504, request_id, "MODEL_TIMEOUT", "summary", "요약 모델 응답 시간이 초과됐습니다.")
    except (OSError, psycopg.Error):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "summary", "문서 저장소를 사용할 수 없습니다.")
    except Exception:
        return api_error(502, request_id, "SUMMARY_FAILED", "summary", "전체 페이지 요약을 완료하지 못했습니다.")
    return {
        "request_id": request_id, "report_id": report_id, "target_kind": body.target_kind,
        "revision": body.revision, "summary": "\n".join(claim["text"] for claim in result.claims),
        "claims": result.claims, "sources": result.sources, "summary_coverage": result.coverage,
    }


@router.delete("/reports/{report_id}", status_code=204, response_class=Response)
def remove_report(report_id: str) -> Response:
    request_id = uuid4().hex
    storage = Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE)))
    try:
        delete_report(report_id, storage)
    except ReportNotFound:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "delete", "삭제할 보고서를 찾을 수 없습니다.")
    except RevisionConflict:
        return api_error(409, request_id, "REVISION_CONFLICT", "delete", "추출 또는 색인이 끝난 뒤 삭제해 주세요.")
    except (OSError, RuntimeError, psycopg.Error):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "delete", "보고서 정리에 실패했습니다. 삭제를 다시 시도해 주세요.")
    return Response(status_code=204)


@router.get("/reports/{report_id}/pdf", response_class=FileResponse, response_model=None)
def read_original_pdf(
    report_id: str, revision: Annotated[int, Query(gt=0)] | None = None,
    target_kind: Literal["active", "draft"] = "active",
) -> FileResponse | JSONResponse:
    request_id = uuid4().hex
    try:
        path = original_pdf_path(
            report_id, Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE))),
            revision=revision, target_kind=target_kind,
        )
    except RevisionConflict:
        return api_error(409, request_id, "REVISION_CONFLICT", "pdf_lookup", "출처 버전이 바뀌었습니다.")
    except (psycopg.Error, OSError):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "pdf_lookup", "문서 저장소를 사용할 수 없습니다.")
    if path is None:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "pdf_lookup", "원문 PDF를 찾을 수 없습니다.")
    return FileResponse(path, media_type="application/pdf", headers={"Content-Disposition": "inline"})
