from typing import Literal
from uuid import uuid4

import psycopg
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from openai import APITimeoutError
from pydantic import BaseModel, Field

from app.agent.model import AgentConfigurationError
from app.agent.question import SelectedReport
from app.agent.runtime import run_report_agent
from app.agent.sessions import PendingComparison, create_session, get_session
from app.agent.summary import SummaryFailed
from app.documents.confirmation import ReportNotFound, RevisionConflict
from app.storage.database import connect_database

router = APIRouter(prefix="/api")


class ComparisonChoice(BaseModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    scope: Literal["consolidated", "separate"]


class MessageRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    scope_mode: Literal["all", "selected"] | None = None
    report_ids: list[str] | None = Field(default=None, max_length=100)
    comparison_choice: ComparisonChoice | None = None


def _error(status: int, request_id: str, code: str, stage: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "request_id": request_id,
        "error": {
            "code": code,
            "stage": stage,
            "message": message,
            "retryable": status in {502, 503, 504},
        },
    })


def _active_reports(report_ids: list[str]) -> dict[str, tuple[int, SelectedReport]]:
    if not report_ids:
        return {}
    with connect_database() as conn:
        rows = conn.execute("""
            SELECT report_id, active_revision, issuer, report_period
            FROM report_agent.reports
            WHERE report_id = ANY(%s::text[])
              AND state <> 'deleting' AND active_revision IS NOT NULL
            """, (report_ids,)).fetchall()
    return {report_id: (revision, SelectedReport(issuer, period))
            for report_id, revision, issuer, period in rows}


def _active_versions(report_ids: list[str]) -> dict[str, int]:
    return {report_id: revision for report_id, (revision, _) in _active_reports(report_ids).items()}


def _current_sources(sources: list[dict]) -> bool:
    expected = {source["report_id"]: source["revision"] for source in sources}
    if not expected:
        return True
    return _active_versions(list(expected)) == expected


def _scope_versions(mode: str, report_ids: list[str] | None, sources: list[dict], selected_versions: dict[str, int]) -> dict:
    if mode == "selected":
        versions = selected_versions
        used_ids = report_ids or []
    else:
        versions = {source["report_id"]: source["revision"] for source in sources}
        used_ids = list(versions)
    return {
        "scope_mode": mode,
        "report_ids": used_ids,
        "report_versions": [
            {"report_id": report_id, "revision": revision}
            for report_id, revision in versions.items()
        ],
    }


def _needs_selection(request_id: str, report_ids: list[str] | None) -> dict:
    return {
        "request_id": request_id,
        "status": "needs_clarification",
        "scope": {"scope_mode": "selected", "report_ids": report_ids or [], "report_versions": []},
        "answer": "선택 범위에서 현재 확인할 수 있는 확정 보고서를 찾지 못했습니다. 문서 범위를 다시 선택해 주세요.",
        "claims": [],
        "sources": [],
        "calculations": [],
        "summary_coverage": None,
        "scope_choices": [],
    }


@router.post("/sessions", status_code=201)
def create_conversation() -> dict:
    session = create_session()
    return {"session_id": session.session_id, "scope_mode": session.scope_mode}


@router.post("/sessions/{session_id}/messages", response_model=None)
def send_message(session_id: str, body: MessageRequest) -> dict | JSONResponse:
    request_id = uuid4().hex
    session = get_session(session_id)
    if session is None:
        return _error(404, request_id, "SESSION_NOT_FOUND", "session_lookup", "대화를 찾을 수 없습니다.")
    if body.scope_mode == "all" and body.report_ids:
        return _error(422, request_id, "INVALID_REQUEST", "request_validation", "전체 문서 범위에는 report_ids를 함께 지정할 수 없습니다.")

    with session.lock:
        previous_scope = (session.scope_mode, session.report_ids)
        if body.scope_mode == "all":
            session.scope_mode, session.report_ids = "all", None
        elif body.scope_mode == "selected":
            if session.scope_mode != "selected" and body.report_ids is None:
                session.report_ids = []
            session.scope_mode = "selected"
            if body.report_ids is not None:
                session.report_ids = list(dict.fromkeys(body.report_ids))
        elif body.report_ids is not None:
            session.scope_mode = "selected"
            session.report_ids = list(dict.fromkeys(body.report_ids))

        choice = body.comparison_choice
        pending = session.pending_comparison
        comparison_plan = None
        comparison_report_ids = session.report_ids
        if choice is not None:
            if (pending is None or choice.request_id != pending.request_id
                    or pending.scope_mode != session.scope_mode
                    or set(pending.report_ids or []) != set(session.report_ids or [])):
                return _error(409, request_id, "COMPARISON_CHOICE_EXPIRED", "comparison_choice",
                              "이 비교 선택지가 만료됐습니다. 비교 질문을 다시 보내 주세요.")
            option = next((item for item in pending.choices if item["scope"] == choice.scope), None)
            if option is None:
                return _error(409, request_id, "COMPARISON_CHOICE_EXPIRED", "comparison_choice",
                              "현재 비교에서 사용할 수 없는 기준입니다.")
            try:
                if not _current_sources(pending.sources):
                    return _error(409, request_id, "REVISION_CONFLICT", "source_validation",
                                  "비교 후보의 보고서 버전이 바뀌었습니다. 다시 질문해 주세요.")
            except psycopg.Error:
                return _error(503, request_id, "STORAGE_UNAVAILABLE", "source_validation",
                              "비교 후보의 버전을 확인할 수 없습니다.")
            comparison_plan = pending.plan.model_copy(update={"scope": choice.scope})
            comparison_report_ids = list(dict.fromkeys(
                source["report_id"] for source in pending.sources if source["id"] in option["source_ids"]
            ))
        session.pending_comparison = None

        selected_versions: dict[str, int] = {}
        selected_reports: list[SelectedReport] = []
        if session.scope_mode == "selected":
            try:
                active = _active_reports(session.report_ids or [])
                selected_versions = {report_id: revision for report_id, (revision, _) in active.items()}
                selected_reports = [report for _, report in active.values()]
            except psycopg.Error:
                return _error(503, request_id, "STORAGE_UNAVAILABLE", "scope_lookup", "문서 범위를 확인할 수 없습니다.")
            if not session.report_ids or set(selected_versions) != set(session.report_ids):
                return _needs_selection(request_id, session.report_ids)

        try:
            scope_changed = previous_scope != (session.scope_mode, session.report_ids)
            reply = run_report_agent(
                body.question, session.history, comparison_report_ids, session.previous_sources,
                scope_changed=scope_changed, comparison_plan=comparison_plan, selected_reports=selected_reports,
            )
        except (RevisionConflict, ReportNotFound):
            return _error(409, request_id, "REVISION_CONFLICT", "source_validation", "보고서 버전이 바뀌었습니다. 최신 보고서로 다시 질문해 주세요.")
        except SummaryFailed:
            return _error(502, request_id, "SUMMARY_FAILED", "summary", "보고서의 전체 페이지 요약을 완료하지 못했습니다.")
        except AgentConfigurationError:
            return _error(502, request_id, "MODEL_FAILED", "agent_configuration", "AI 에이전트 설정을 확인할 수 없습니다.")
        except (APITimeoutError, TimeoutError):
            return _error(504, request_id, "MODEL_TIMEOUT", "model_call", "모델 응답 시간이 초과되었습니다.")
        except psycopg.Error:
            return _error(503, request_id, "STORAGE_UNAVAILABLE", "search", "검색 저장소를 사용할 수 없습니다.")
        except Exception as exc:
            if isinstance(exc.__cause__, APITimeoutError):
                return _error(504, request_id, "MODEL_TIMEOUT", "model_call", "모델 응답 시간이 초과되었습니다.")
            return _error(502, request_id, "MODEL_FAILED", "agent", "AI 에이전트 요청을 처리하지 못했습니다.")

        try:
            if session.scope_mode == "selected" and _active_versions(session.report_ids or []) != selected_versions:
                return _error(409, request_id, "REVISION_CONFLICT", "source_validation", "응답 생성 중 선택 문서의 버전이 바뀌었습니다. 다시 질문해 주세요.")
            if not _current_sources(reply.sources):
                return _error(409, request_id, "REVISION_CONFLICT", "source_validation", "응답 생성 중 근거 문서의 버전이 바뀌었습니다. 다시 질문해 주세요.")
        except psycopg.Error:
            return _error(503, request_id, "STORAGE_UNAVAILABLE", "source_validation", "답변 근거의 버전을 확인할 수 없습니다.")

        session.history = reply.history
        if reply.scope_choices and reply.question_plan is not None:
            session.pending_comparison = PendingComparison(
                request_id, reply.question_plan, session.scope_mode, session.report_ids,
                reply.scope_choices, reply.sources,
            )
        if reply.status in {"answered", "partial"}:
            session.previous_sources = reply.sources
        scope = _scope_versions(session.scope_mode, session.report_ids, reply.sources, selected_versions)
        return {
            "request_id": request_id,
            "status": reply.status,
            "scope": scope,
            "answer": reply.answer,
            "claims": reply.claims,
            "sources": reply.sources,
            "calculations": reply.calculations,
            "summary_coverage": reply.summary_coverage,
            "scope_choices": reply.scope_choices,
        }
