"""Regression cases for single-metric answers drawn from active report cells."""

from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import os

import pytest

from app.agent import comparison, sessions as session_store
from app.agent.question import ReportQuestion
from app.api import sessions
from app.documents import search
from test_metric_cells_integration import SAMPLES, metric_workspace, register


@pytest.mark.parametrize("amounts, expected", [
    ((), "insufficient_evidence"),
    (("100", "100"), "answered"),
    (("100", "101"), "needs_clarification"),
    ((None,), "answered"),
])
def test_lookup_handles_missing_equivalent_and_conflicting_cells(monkeypatch, amounts, expected):
    @contextmanager
    def connection():
        yield None

    rows = [
        dict(
            company="CJ", metric_key="revenue", report_id=f"r{page}", revision=1, page=page,
            table_id="table", cell_id="r2c2", row_label="매출액", title="테스트",
            column_label="25.2Q", column_role="current", report_period="2025-Q2",
            data_period="2025-Q2", period_type="quarter", segment=None, scope="consolidated",
            excluded_entities=[], unit="억원", status="valid" if amount else "not_provided",
            display_value=amount or "-", normalized_value=Decimal(amount) if amount else None,
        )
        for page, amount in enumerate(amounts, 5)
    ]
    monkeypatch.setattr(comparison, "connect_database", connection)
    monkeypatch.setattr(comparison, "_rows", lambda *_: rows)
    plan = ReportQuestion(intent="lookup_metric", query="분기 매출액", company="CJ",
                          metric_keys=["revenue"], data_periods=["2025-Q2"])
    result = comparison.lookup_metric(plan, None, [])
    assert result.status == expected
    assert not result.calculations
    if amounts == (None,):
        assert "미제공" in result.answer
    if expected == "needs_clarification":
        assert len(result.sources) == 2


def test_metric_lookup_live(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 for live GPT Luna.")
    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (comparison, search, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    monkeypatch.setitem(SAMPLES, "008", "2025-Q2")
    reports = {key: register(http, db, ids, key)[0]["report_id"] for key in ("005", "008", "009")}
    hashes = dict(db.execute(
        "SELECT report_id, sha256 FROM report_agent.reports WHERE report_id = ANY(%s)", (ids,)
    ).fetchall())
    replies = []
    original_agent = sessions.run_report_agent

    def capture(*args, **kwargs):
        reply = original_agent(*args, **kwargs)
        replies.append(reply)
        return reply

    monkeypatch.setattr(sessions, "run_report_agent", capture)
    failures = []
    cases = [
        ("ML-01", "2025년 2분기 실적보고서에서 매출액 얼마인지 찾아봐",
         ("008",), "CJ", "2025-Q2", "111,190", "008", 13, []),
        ("ML-02", "2024년 3분기의 제일제당 매출액 얼마지?",
         ("009",), "CJ제일제당", "2024-Q3", "46,204", "009", 6, ["CJ대한통운"]),
        ("ML-03", "2024년 3분기의 제일제당 매출액 얼마지?",
         ("005", "009"), "CJ제일제당", "2024-Q3", "46,204", "005", 6, ["CJ대한통운"]),
    ]
    for case, question, selection, company, period, value, alias, page, exclusions in cases:
        session = http.post("/api/sessions").json()["session_id"]
        count = len(replies)
        try:
            response = http.post(f"/api/sessions/{session}/messages", json={
                "question": question, "scope_mode": "selected", "report_ids": [reports[key] for key in selection],
            })
            body = response.json()
            reply = replies[-1] if len(replies) > count else None
            plan = reply.question_plan if reply else None
            tools = reply.tool_calls if reply else []
            sources = body.get("sources", [])
            source = sources[0] if len(sources) == 1 else None
            cell = None
            pdf_ok = False
            if source and "cell_id" in source["source_refs"]:
                refs = source["source_refs"]
                cell = db.execute("""
                    SELECT company, data_period, metric_key, normalized_value, scope, excluded_entities, column_role
                    FROM report_agent.metric_cells
                    WHERE report_id = %s AND revision = %s AND page = %s AND table_id = %s AND cell_id = %s
                    """, (source["report_id"], source["revision"], source["page"], refs["table_id"], refs["cell_id"])
                ).fetchone()
                pdf = http.get(source["pdf_url"])
                pdf_ok = pdf.status_code == 200 and sha256(pdf.content).hexdigest() == hashes.get(source["report_id"])
            if response.status_code != 200:
                issue = "API 실행"
            elif not plan or plan.intent != "lookup_metric":
                issue = "질문 해석"
            elif (cell is None or not source or (source["report_id"], source["revision"], source["page"]) !=
                  (reports[alias], 1, page) or cell[:6] !=
                  (company, period, "revenue", Decimal(value.replace(",", "")), "consolidated", exclusions)):
                issue = "셀 선택·출처"
            elif (body["status"] != "answered" or value not in body["answer"] or "12,342" in body["answer"]
                  or any(entity + " 제외" not in body["answer"] for entity in exclusions)
                  or tools != ["lookup_metric"] or reply.model_calls != 1 or body["calculations"] or not pdf_ok):
                issue = "답변 표시·원문"
            else:
                issue = None
            print("ML_RECORD " + json.dumps({
                "case": case, "request_id": body["request_id"], "question": question, "selected": selection,
                "answer": body.get("answer"), "status": body.get("status"), "http": response.status_code,
                "plan": plan.model_dump() if plan else None, "tools": tools, "source_page": source["page"] if source else None,
                "cell": cell, "pdf_ok": pdf_ok, "issue": issue, "model_calls": reply.model_calls if reply else None,
            }, ensure_ascii=False, default=str))
            if issue:
                failures.append((case, issue))
        finally:
            with session_store._sessions_lock:
                session_store._sessions.pop(session, None)
    assert not failures, failures
