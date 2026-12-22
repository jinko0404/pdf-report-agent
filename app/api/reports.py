from os import environ
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from fastapi import APIRouter, BackgroundTasks, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.documents.confirmation import (
    ReportNotFound,
    RevisionConflict,
    enqueue_confirmation,
    finish_confirmation,
    original_pdf_path,
)

from app.documents.registration import InvalidPDF, finish_registration, get_job, get_report_view, register_upload

router = APIRouter(prefix="/api")
DEFAULT_STORAGE = Path(__file__).resolve().parents[2] / "storage"


def api_error(status: int, request_id: str, code: str, stage: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "request_id": request_id,
        "error": {"code": code, "stage": stage, "message": message, "retryable": status == 503},
    })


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


@router.get("/reports/{report_id}/pdf", response_class=FileResponse, response_model=None)
def read_original_pdf(report_id: str) -> FileResponse | JSONResponse:
    request_id = uuid4().hex
    try:
        path = original_pdf_path(report_id, Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE))))
    except (psycopg.Error, OSError):
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "pdf_lookup", "문서 저장소를 사용할 수 없습니다.")
    if path is None:
        return api_error(404, request_id, "REPORT_NOT_FOUND", "pdf_lookup", "원문 PDF를 찾을 수 없습니다.")
    return FileResponse(path, media_type="application/pdf", headers={"Content-Disposition": "inline"})
