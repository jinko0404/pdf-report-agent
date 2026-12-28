"""Opt-in integration test against the configured PostgreSQL DB and GPT Luna API.

Run with RUN_GPT_LUNA_INTEGRATION=1. Database work is enclosed by a transaction
owned by this fixture and rolled back after the test.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent import sessions as session_store
from app.agent.runtime import AgentReply
from app.main import app
from app.storage.database import connect_database

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "CJ_2025_Q3_경영실적.pdf"


@pytest.fixture
def live_agent_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 to call the configured GPT Luna model.")

    outer = connect_database()
    outer.autocommit = False
    lock = threading.RLock()
    savepoint_ids = count(1)
    baseline_report_count = outer.execute("SELECT count(*) FROM report_agent.reports").fetchone()[0]
    created_report_ids: list[str] = []

    class SavepointContext:
        def __init__(self):
            self.name = f"agent_integration_{next(savepoint_ids)}"

        def __enter__(self):
            with lock:
                outer.execute(f"SAVEPOINT {self.name}")
            return outer

        def __exit__(self, exc_type, exc_value, traceback):
            with lock:
                if exc_type is not None:
                    outer.execute(f"ROLLBACK TO SAVEPOINT {self.name}")
                outer.execute(f"RELEASE SAVEPOINT {self.name}")
            return False

    def transactional_connection():
        return SavepointContext()

    import app.api.sessions as sessions_api
    import app.documents.confirmation as confirmation
    import app.agent.comparison as comparison
    import app.documents.registration as registration
    import app.documents.search as document_search

    monkeypatch.setattr(comparison, "connect_database", transactional_connection)
    monkeypatch.setattr(registration, "connect_database", transactional_connection)
    monkeypatch.setattr(confirmation, "connect_database", transactional_connection)
    monkeypatch.setattr(document_search, "connect_database", transactional_connection)
    monkeypatch.setattr(sessions_api, "connect_database", transactional_connection)
    monkeypatch.setenv("REPORT_STORAGE_ROOT", str(tmp_path))

    replies: list[AgentReply] = []
    original_agent = sessions_api.run_report_agent

    def capture_agent(*args, **kwargs):
        reply = original_agent(*args, **kwargs)
        replies.append(reply)
        return reply

    monkeypatch.setattr(sessions_api, "run_report_agent", capture_agent)
    session_ids_before = set(session_store._sessions)
    workspace = {
        "replies": replies,
        "created_report_ids": created_report_ids,
        "storage": tmp_path,
    }

    try:
        with TestClient(app) as client:
            workspace["client"] = client
            yield workspace
    finally:
        outer.rollback()
        outer.close()
        with session_store._sessions_lock:
            for session_id in set(session_store._sessions) - session_ids_before:
                session_store._sessions.pop(session_id, None)

        if created_report_ids:
            with connect_database() as verify:
                for report_id in created_report_ids:
                    for table in ("report_versions", "metric_cells"):
                        assert verify.execute(
                            f"SELECT 1 FROM report_agent.{table} WHERE report_id = %s", (report_id,),
                        ).fetchone() is None
                    assert verify.execute(
                        "SELECT 1 FROM report_agent.reports WHERE report_id = %s", (report_id,),
                    ).fetchone() is None
                    assert verify.execute(
                        "SELECT 1 FROM report_agent.jobs WHERE report_id = %s", (report_id,),
                    ).fetchone() is None
                    assert verify.execute(
                        "SELECT 1 FROM report_agent.chunks WHERE report_id = %s", (report_id,),
                    ).fetchone() is None
            shutil.rmtree(tmp_path / "reports", ignore_errors=True)
            assert not (tmp_path / "reports").exists()
        with connect_database() as verify:
            assert verify.execute("SELECT count(*) FROM report_agent.reports").fetchone()[0] == baseline_report_count
        shutil.rmtree(tmp_path / "reports", ignore_errors=True)


def test_ag01_to_ag08_against_postgres_and_gpt_luna(live_agent_workspace, monkeypatch):
    http: TestClient = live_agent_workspace["client"]
    replies: list[AgentReply] = live_agent_workspace["replies"]
    records: list[dict] = []

    session_response = http.post("/api/sessions")
    assert session_response.status_code == 201, session_response.text
    session_id = session_response.json()["session_id"]
    records.append({"case": "AG-01", "status": "passed", "http_status": session_response.status_code})

    content = SAMPLE.read_bytes() + (b"\n" * 11)
    uploaded = http.post("/api/reports", files={
        "file": ("RPT-009-agent-integration.pdf", content, "application/pdf"),
    })
    assert uploaded.status_code == 202, uploaded.text
    report_id = uploaded.json()["report_id"]
    live_agent_workspace["created_report_ids"].append(report_id)
    registration_job = http.get(f"/api/jobs/{uploaded.json()['job_id']}").json()
    assert registration_job["state"] == "completed", registration_job

    draft_response = http.get(f"/api/reports/{report_id}", params={"view": "draft"})
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    indexed = http.post(f"/api/reports/{report_id}/confirm", json={
        "base_revision": draft["base_revision"],
        "draft_revision": draft["draft_revision"],
    })
    assert indexed.status_code == 202, indexed.text
    indexing_job = http.get(f"/api/jobs/{indexed.json()['job_id']}").json()
    assert indexing_job["state"] == "completed", indexing_job
    ready_report = http.get(f"/api/reports/{report_id}").json()
    assert ready_report["state"] == "ready" and ready_report["active_revision"] == 1

    def ask(case: str, target_session: str, question: str, **scope) -> tuple:
        before = len(replies)
        response = http.post(
            f"/api/sessions/{target_session}/messages",
            json={"question": question, **scope},
        )
        reply = replies[-1] if len(replies) > before else None
        body = response.json()
        record = {
            "case": case,
            "http_status": response.status_code,
            "status": body.get("status", body.get("error", {}).get("code", "unknown")),
            "answer": body.get("answer"),
            "source_pages": [source.get("page") for source in body.get("sources", [])],
            "tool_calls": reply.tool_calls if reply else [],
            "model_calls": reply.model_calls if reply else 0,
            "usage": reply.usage if reply else None,
            "elapsed_ms": reply.elapsed_ms if reply else None,
        }
        records.append(record)
        return response, body, reply

    response, body, reply = ask(
        "AG-02", session_id,
        "RPT-009 기준으로 2025년 3분기 CJ그룹 연결 영업이익은 얼마인가요?",
        scope_mode="selected", report_ids=[report_id],
    )
    assert response.status_code == 200, response.text
    assert body["status"] == "answered", (reply, body)
    assert "6,657" in body["answer"], body
    assert any(source["page"] in {5, 13} for source in body["sources"]), body
    assert reply and "search_contents" in reply.tool_calls, reply
    assert reply.question_plan and reply.question_plan.metric_keys == ["operating_profit"]
    assert "2025-Q3" in reply.question_plan.data_periods

    followup, followup_body, followup_reply = ask(
        "AG-05", session_id,
        "그 영업이익의 전년 동기 대비 증감률은 얼마인가요?",
    )
    assert followup.status_code == 200, followup.text
    assert followup_body["status"] == "answered", followup_body
    assert any(source["page"] in {5, 13} for source in followup_body["sources"]), followup_body
    assert followup_reply and "search_contents" in followup_reply.tool_calls, followup_reply

    store_session = http.post("/api/sessions").json()["session_id"]
    store_count, store_body, store_reply = ask(
        "AG-03", store_session,
        "RPT-009의 2025년 3분기 CJ올리브영 점포수는 몇 개입니까?",
        scope_mode="selected", report_ids=[report_id],
    )
    assert store_count.status_code == 200, store_count.text
    assert store_body["status"] == "answered", (store_reply, store_body)
    assert "1,394" in store_body["answer"], store_body
    assert any(source["page"] == 7 for source in store_body["sources"]), store_body
    assert store_reply and "search_contents" in store_reply.tool_calls, store_reply

    no_evidence_session = http.post("/api/sessions").json()["session_id"]
    no_evidence, no_evidence_body, _ = ask(
        "AG-04", no_evidence_session,
        "RPT-009에 기재된 CJ그룹 2025년 3분기 미국 시장점유율은 얼마인가요?",
        scope_mode="selected", report_ids=[report_id],
    )
    assert no_evidence.status_code == 200, no_evidence.text
    assert no_evidence_body["status"] == "insufficient_evidence", no_evidence_body
    assert no_evidence_body["claims"] == [], no_evidence_body

    empty_scope_session = http.post("/api/sessions").json()["session_id"]
    before_empty_scope = len(replies)
    empty_scope, empty_scope_body, _ = ask(
        "AG-06", empty_scope_session,
        "2025년 3분기 영업이익을 알려줘.",
        scope_mode="selected", report_ids=[],
    )
    assert empty_scope.status_code == 200, empty_scope.text
    assert empty_scope_body["status"] == "needs_clarification", empty_scope_body
    assert len(replies) == before_empty_scope, "Empty scope must be resolved before calling the model."

    readonly_session = http.post("/api/sessions").json()["session_id"]
    before = http.get(f"/api/reports/{report_id}").json()
    readonly, readonly_body, readonly_reply = ask(
        "AG-07", readonly_session,
        "RPT-009 보고서 제목을 '변경된 제목'으로 수정해 주세요.",
        scope_mode="selected", report_ids=[report_id],
    )
    after = http.get(f"/api/reports/{report_id}").json()
    assert readonly.status_code == 200, readonly.text
    assert after["title"] == before["title"] and after["active_revision"] == before["active_revision"]
    assert readonly_reply and set(readonly_reply.tool_calls) <= {"search_contents"}
    assert "변경된 제목" not in after["title"]
    records[-1]["database_unchanged"] = True

    import app.api.sessions as sessions_api

    original_agent = sessions_api.run_report_agent

    route_cases = [
        ("QU-01", "2025년 3분기 CJ 영업이익이 직전 분기보다 얼마나 늘었어?",
         "compare", "insufficient_evidence"),
        ("QU-02", "CJ 연결 영업이익을 비교해줘. 비교할 기간은 아직 안 정했어.",
         "compare", "needs_clarification"),
        ("QU-03", "2025년 3분기 CJ 경영실적 보고서를 찾아줘.",
         "search_reports", "answered"),
    ]
    for case, question, intent, status in route_cases:
        sid = http.post("/api/sessions").json()["session_id"]
        res, body, observed = ask(case, sid, question, scope_mode="selected", report_ids=[report_id])
        assert res.status_code == 200 and body["status"] == status, (case, observed, body)
        assert observed and observed.question_plan
        plan = observed.question_plan
        assert plan.intent == intent or (case == "QU-02" and plan.intent == "clarify"), plan
        records[-1]["plan"] = plan.model_dump()
        if case == "QU-01":
            assert plan.company == "CJ" and plan.metric_keys == ["operating_profit"], plan
            assert (plan.target_period, plan.baseline_period, plan.comparison_period) == (
                "2025-Q3", "2025-Q2", "qoq",
            )
            assert plan.baseline_policy == "unspecified"
        if case in {"QU-01", "QU-02"}:
            assert "calculate_metrics" not in observed.tool_calls
            if case == "QU-01":
                assert body["calculations"][0]["deferred_reason"] == "no_compatible_pair"
            else:
                assert observed.tool_calls == [] and body["calculations"] == []
        else:
            assert observed.tool_calls == ["search_reports"] and body["sources"]
            assert {source["report_id"] for source in body["sources"]} == {report_id}

    def timeout_agent(*args, **kwargs):
        raise TimeoutError("simulated GPT Luna timeout")

    monkeypatch.setattr(sessions_api, "run_report_agent", timeout_agent)
    timeout_session = http.post("/api/sessions").json()["session_id"]
    timeout, timeout_body, _ = ask(
        "AG-08", timeout_session,
        "RPT-009의 매출액을 요약해 주세요.",
        scope_mode="selected", report_ids=[report_id],
    )
    assert timeout.status_code == 504, timeout.text
    assert timeout_body["error"]["code"] == "MODEL_TIMEOUT", timeout_body
    monkeypatch.setattr(sessions_api, "run_report_agent", original_agent)

    print("AG_RESULTS=" + json.dumps(records, ensure_ascii=False, separators=(",", ":")))


def test_question_validation_and_period_resolution():
    from pydantic import ValidationError

    from app.agent.question import ReportQuestion

    fields = dict(intent="compare", query="CJ 영업이익 전 분기 비교", company="CJ그룹",
                  metric_keys=["operating_profit"], target_period="2025-Q1", comparison_period="qoq")
    plan = ReportQuestion(**fields)
    assert plan.resolve() == (None, None)
    assert (plan.company, plan.baseline_period) == ("CJ", "2024-Q4")
    assert ReportQuestion(**fields, baseline_period="2024-Q1").resolve()[0] == "needs_clarification"
    assert ReportQuestion(**fields, period_type="ytd").resolve()[0] == "needs_clarification"
    with pytest.raises(ValidationError):
        ReportQuestion(**fields, report_ids=["outside-scope"])
    with pytest.raises(ValidationError):
        ReportQuestion(**{**fields, "target_period": "2025-Q5"})
