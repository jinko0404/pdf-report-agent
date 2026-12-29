"""Selected-report routing and opt-in NL-01~05 acceptance against PostgreSQL and GPT Luna."""
import json
import os
from contextlib import contextmanager
from decimal import Decimal

import pytest

from app.agent import comparison, sessions as session_store
from app.agent.question import ReportQuestion, SelectedReport
from app.api import sessions
from app.documents import search
from test_metric_cells_integration import SAMPLES, metric_workspace, register


@pytest.mark.parametrize("question, fields, documents, expected, stop", [
    ("실적 차이 얼마야?", {"comparison_period": "custom"}, [("CJ", "2025-Q4"), ("CJ", "2025-Q3")],
     ("CJ", ["revenue", "operating_profit"], "2025-Q3", "2025-Q4", "qoq", "unspecified", "consolidated"), False),
    ("2025년 3분기를 기준으로 올리브영 점포 수 차이", {
        "company": "올리브영", "metric_keys": ["store_count"], "baseline_period": "2025-Q3",
    }, [("CJ", "2025-Q3"), ("CJ", "2025-Q4")],
     ("CJ올리브영", ["store_count"], "2025-Q3", "2025-Q4", "qoq", "unspecified", None), False),
    ("CJ 별도 영업이익 2024년 4분기와 2025년 4분기 최초 발표값 비교", {
        "company": "CJ", "metric_keys": ["operating_profit"], "scope": "separate",
        "target_period": "2025-Q4", "baseline_period": "2024-Q4", "baseline_policy": "first_release",
    }, [("CJ", "2025-Q3"), ("CJ", "2025-Q4")],
     ("CJ", ["operating_profit"], "2024-Q4", "2025-Q4", "custom", "first_release", "separate"), False),
    ("실적 차이 얼마야?", {}, [("CJ", "2025-Q4")], None, True),
    ("실적 차이 얼마야?", {}, [("CJ", "2025-Q3"), ("다른 회사", "2025-Q4")], None, True),
    ("실적 차이 얼마야?", {}, [("CJ", None), ("CJ", "2025-Q4")], None, True),
    ("영업이익이 달라진 이유", {"intent": "search_contents", "metric_keys": ["operating_profit"]},
     [("CJ", "2025-Q3"), ("CJ", "2025-Q4")], None, False),
])
def test_selected_comparison_conditions(question, fields, documents, expected, stop):
    plan = ReportQuestion.model_validate({"intent": "compare", "query": question, **fields})
    message = plan.apply_selected_comparison(question, [SelectedReport(*doc) for doc in documents])
    assert bool(message) is stop
    if expected is None:
        if plan.intent == "search_contents":
            assert plan.company is plan.target_period is plan.baseline_period is None
        return
    assert plan.resolve() == (None, None)
    assert (plan.company, plan.metric_keys, plan.baseline_period, plan.target_period,
            plan.comparison_period, plan.baseline_policy, plan.scope) == expected


def _matches(case, body):
    if case == "NL-04":
        return body["status"] == "needs_clarification" and not body["calculations"]
    if case == "NL-05":
        return (body["status"] == "needs_clarification"
                and {item["metric_key"]: item.get("deferred_reason") for item in body["calculations"]}
                == {"revenue": "ambiguous", "operating_profit": "ambiguous"}
                and all(v in body["answer"] for v in ("6,301", "6,270", "31", "116,828", "116,827"))
                and "1억원" in body["answer"].replace(" ", "")
                and len({r["report_id"] for r in body["sources"]}) == 2)
    expected = {"operating_profit": ("6657", "7123", "466", "7.00")}
    if case != "NL-03":
        expected["revenue"] = ("114285", "118709", "4424", "3.87")
    try:
        actual = {
            c["metric_key"]: (c["baseline"]["value"], c["comparison"]["value"],
                              c["computed"]["delta"], c["computed"]["rate"])
            for c in body["calculations"] if not c.get("deferred_reason")
        }
    except (KeyError, TypeError):
        return False
    return (body["status"] == "answered" and actual == expected
            and len(body["sources"]) == len(expected) * 2
            and {r["page"] for r in body["sources"]} == {13}
            and len({r["report_id"] for r in body["sources"]}) == 2
            and all(c.get("comparison_period") in {"qoq", "custom"} and not c.get("disclosed_rate")
                    for c in body["calculations"]))


def _failure_stage(plan, tools, body):
    if not plan or plan["intent"] not in {"compare", "reconcile"} or not tools:
        return "질문 해석"
    if "calculate_metrics" not in tools:
        return "기준값 선택"
    if any(c.get("deferred_reason") for c in body.get("calculations", [])):
        return "계산"
    return "계산·표시 대조 필요"


def test_natural_language_acceptance(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 for live model requests.")
    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (comparison, search, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    monkeypatch.setitem(SAMPLES, "006", "2024-Q4")
    reports = {}
    for alias in ("006", "009", "010"):
        rows = register(http, db, ids, alias)
        reports[alias] = rows[0]["report_id"]

    # Check the underlying inputs before asking the model, independently of its plan.
    expected_rows = {
        "006": {"2024-Q4": ("116828", "6301")},
        "009": {"2025-Q3": ("114285", "6657")},
        "010": {"2025-Q4": ("118709", "7123"), "2024-Q4": ("116827", "6270")},
    }
    for alias, periods in expected_rows.items():
        for period, expected in periods.items():
            values = dict(db.execute("""
                SELECT metric_key, normalized_value FROM report_agent.metric_cells
                WHERE report_id=%s AND page=13 AND company='CJ' AND segment IS NULL
                  AND scope='consolidated' AND period_type='quarter' AND status='valid'
                  AND unit=%s AND column_role IN ('current','prior_year')
                  AND data_period=%s AND metric_key IN ('revenue','operating_profit')
                """, (reports[alias], "억원", period)).fetchall())
            assert values == dict(zip(("revenue", "operating_profit"), map(Decimal, expected), strict=True)), values
    print("Input cells confirmed: RPT-006/009/010 consolidated revenue and operating profit")

    replies = []
    real_agent = sessions.run_report_agent

    def record_agent(*args, **kwargs):
        reply = real_agent(*args, **kwargs)
        replies.append(reply)
        return reply

    monkeypatch.setattr(sessions, "run_report_agent", record_agent)
    failures = []
    for case, aliases, question in [
        ("NL-01", ("009", "010"), "실적 차이 얼마야?"),
        ("NL-02", ("010", "009"), "실적 차이 얼마야?"),
        ("NL-03", ("009", "010"), "영업이익 차이만 알려줘"),
        ("NL-04", ("010",), "실적 차이 얼마야?"),
        ("NL-05", ("006", "010"), "실적 차이 얼마야?"),
    ]:
        sid = http.post("/api/sessions").json()["session_id"]
        try:
            count = len(replies)
            result = http.post(f"/api/sessions/{sid}/messages", json={
                "question": question, "scope_mode": "selected",
                "report_ids": [reports[a] for a in aliases],
            })
            body = result.json()
            reply = replies[-1] if len(replies) > count else None
            plan = reply.question_plan.model_dump() if reply and reply.question_plan else None
            tools = reply.tool_calls if reply else []
            passed = result.status_code == 200 and _matches(case, body)
            stage = None if passed else _failure_stage(plan, tools, body) if reply else "실행 오류"
            print("NL_RECORD " + json.dumps({
                "case": case, "passed": passed, "stage": stage, "http": result.status_code,
                "request_id": body["request_id"], "status": body.get("status"),
                "answer": body.get("answer"), "plan": plan, "tools": tools,
                "calculations": body.get("calculations", []),
                "source_pages": [row["page"] for row in body.get("sources", [])],
            }, ensure_ascii=False))
            if not passed:
                failures.append((case, stage))
        finally:
            with session_store._sessions_lock:
                session_store._sessions.pop(sid, None)
    assert not failures, failures

    sid = http.post("/api/sessions").json()["session_id"]
    try:
        result = http.post(f"/api/sessions/{sid}/messages", json={
            "question": "CJ 연결 영업이익은 2024년 4분기와 2025년 4분기 각 분기 최초 발표값 기준으로 얼마나 달라졌어?",
            "scope_mode": "selected",
            "report_ids": [reports["006"], reports["010"]],
        })
        body = result.json()
        print("NL_DIAGNOSTIC " + json.dumps({
            "request_id": body["request_id"], "http": result.status_code,
            "status": body.get("status"), "answer": body.get("answer"),
        }, ensure_ascii=False))
        assert result.status_code == 200 and body["status"] == "answered", body
        calculation, = body["calculations"]
        assert calculation["metric_key"] == "operating_profit"
        assert calculation["baseline_policy"] == "first_release"
        assert calculation["baseline"]["value"] == "6301"
        assert calculation["comparison"]["value"] == "7123"
        assert calculation["computed"]["delta"] == "822"
        assert calculation["computed"]["rate"] == "13.05"
    finally:
        with session_store._sessions_lock:
            session_store._sessions.pop(sid, None)
