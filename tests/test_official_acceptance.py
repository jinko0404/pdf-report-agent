"""Frozen MVP v1.1 AT cases. The live path uses the API and rolls back all fixtures."""
import json
import os
import re
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256

import pytest

from app.agent import comparison, runtime, sessions as session_store
from app.agent.question import ReportQuestion, SelectedReport
from app.api import sessions
from app.documents import search
from test_metric_cells_integration import SAMPLES, metric_workspace, register


PERIODS = {
    "004": "2024-Q2", "005": "2024-Q3", "006": "2024-Q4",
    "008": "2025-Q2", "009": "2025-Q3", "010": "2025-Q4",
}
QUESTIONS = [
    ("AT-01", ("010",), "이 보고서 기준으로 2025년 4분기 CJ 연결 영업이익을 전년 동기와 비교해줘"),
    ("AT-02", ("006", "010"), "2024년 4분기 영업이익을 당시 발표 기준으로 2025년 4분기와 비교해줘"),
    ("AT-03", ("009", "010"), "3분기에서 4분기로 영업이익이 얼마나 늘었어?"),
    ("AT-04", (), "그럼 전 분기보다 이익이 늘어난 이유는?"),
    *[
        (f"AT-05-Q{quarter}", pair,
         f"2024년 {quarter}분기 영업이익이 당시 보고서와 2025년 {quarter}분기 보고서에서 같아?")
        for quarter, pair in enumerate([("004", "008"), ("005", "009"), ("006", "010")], 2)
    ],
    ("AT-06", ("009", "010"), "올리브영 온라인 매출 비중이 3분기에서 4분기로 얼마나 변했어?"),
    ("AT-07", ("010",), "올리브영 2025년 4분기 영업이익은 얼마야?"),
    ("AT-09", ("004",), "CJ ENM 2024년 2분기 영업이익은 전년 동기 대비 어땠어?"),
    ("AT-10", ("006",), "CJ 연결 기준 2024년 4분기 당기순손익을 전년 동기와 비교해줘"),
]
# alias, source page, company, metric, period, column role, normalized value, status
SOURCE_CELLS = {
    "base_report": ("010", 13, "CJ", "operating_profit", "2024-Q4", "prior_year", "6270", "valid"),
    "base_original": ("006", 13, "CJ", "operating_profit", "2024-Q4", "current", "6301", "valid"),
    "current": ("010", 13, "CJ", "operating_profit", "2025-Q4", "current", "7123", "valid"),
    "qoq": ("009", 13, "CJ", "operating_profit", "2025-Q3", "current", "6657", "valid"),
    "q2_original": ("004", 13, "CJ", "operating_profit", "2024-Q2", "current", "6664", "valid"),
    "q2_followup": ("008", 13, "CJ", "operating_profit", "2024-Q2", "prior_year", "6626", "valid"),
    "q3_original": ("005", 13, "CJ", "operating_profit", "2024-Q3", "current", "6748", "valid"),
    "q3_followup": ("009", 13, "CJ", "operating_profit", "2024-Q3", "prior_year", "6701", "valid"),
    "ratio_prior": ("009", 7, "CJ올리브영", "online_sales_ratio", "2025-Q3", "current", "30.0", "valid"),
    "ratio_current": ("010", 7, "CJ올리브영", "online_sales_ratio", "2025-Q4", "current", "31.6", "valid"),
    "missing": ("010", 7, "CJ올리브영", "operating_profit", "2025-Q4", "current", None, "not_provided"),
    "enm_prior": ("004", 6, "CJ ENM", "operating_profit", "2023-Q2", "prior_year", "-304", "valid"),
    "enm_current": ("004", 6, "CJ ENM", "operating_profit", "2024-Q2", "current", "353", "valid"),
    "net_prior": ("006", 13, "CJ", "net_income", "2023-Q4", "prior_year", "1213", "valid"),
    "net_current": ("006", 13, "CJ", "net_income", "2024-Q4", "current", "-129", "valid"),
}
INPUTS = {
    "AT-01": ("base_report", "current"), "AT-02": ("base_original", "current"),
    "AT-03": ("qoq", "current"), "AT-05-Q2": ("q2_original", "q2_followup"),
    "AT-05-Q3": ("q3_original", "q3_followup"), "AT-05-Q4": ("base_original", "base_report"),
    "AT-06": ("ratio_prior", "ratio_current"), "AT-07": ("missing",),
    "AT-09": ("enm_prior", "enm_current"), "AT-10": ("net_prior", "net_current"),
}
# metric, baseline, target, delta, rate, percentage-point delta, transition
CALCS = {
    "AT-01": ("operating_profit", "6270", "7123", "853", "13.60", None, None),
    "AT-02": ("operating_profit", "6301", "7123", "822", "13.05", None, None),
    "AT-03": ("operating_profit", "6657", "7123", "466", "7.00", None, None),
    "AT-06": ("online_sales_ratio", "30.0", "31.6", None, None, "1.6", None),
    "AT-09": ("operating_profit", "-304", "353", "657", None, None, "turnaround_profit"),
    "AT-10": ("net_income", "1213", "-129", "-1342", None, None, "turnaround_loss"),
}
COLLISIONS = {
    "AT-05-Q2": ("6,664", "6,626", "38"),
    "AT-05-Q3": ("6,748", "6,701", "47"),
    "AT-05-Q4": ("6,301", "6,270", "31"),
}
PDF_CASES = {"AT-01", "AT-03", "AT-07", "AT-09", "AT-10"}


def trace(label, payload):
    print(label, json.dumps(payload, ensure_ascii=False, default=str))


def inspect_inputs(db, reports):
    found = {}
    for key, (alias, page, company, metric, period, role, value, status) in SOURCE_CELLS.items():
        rows = db.execute("""
            SELECT company, status, normalized_value, column_label, scope, period_type
            FROM report_agent.metric_cells
            WHERE report_id=%s AND page=%s AND metric_key=%s AND data_period=%s
              AND column_role=%s AND period_type='quarter'
            """, (reports[alias], page, metric, period, role)).fetchall()
        matches = [row for row in rows if re.sub(r"\s", "", row[0] or "") == company.replace(" ", "")
                   and row[1:3] == (status, Decimal(value) if value is not None else None)
                   and (company != "CJ" or row[4] == "consolidated")]
        found[key] = bool(matches)
        trace("AT_INPUT", {"key": key, "matches": matches, "observed": rows})
    count = db.execute("SELECT count(*) FROM report_agent.metric_cells WHERE report_id=%s AND page=6",
                       (reports["004"],)).fetchone()[0]
    text = db.execute("SELECT text FROM report_agent.chunks WHERE report_id=%s AND page=6",
                      (reports["004"],)).fetchall()
    trace("AT_ENM", {"page_cells": count, "matching_lines": [
        line for (chunk,) in text for line in chunk.splitlines() if "304" in line or "353" in line
    ]})
    return found


def score(case, http_status, body, plan, tools, extracted, sources, pdf_checks):
    if http_status != 200:
        return [("실행", body.get("error", {}).get("code", str(http_status)))]
    answer, status = body["answer"], body["status"]
    if case in CALCS:
        if not all(extracted[key] for key in INPUTS[case]):
            return [("추출", "기대 원문 셀을 색인에서 확인하지 못함")]
        if not plan or plan["intent"] != "compare" or "compare_reports" not in tools:
            return [("질문 해석", f"비교 미실행 ({status})")]
        metric, baseline, target, delta, rate, pp, transition = CALCS[case]
        resolved = [c for c in body["calculations"] if c.get("deferred_reason") is None]
        if len(resolved) != 1:
            return [("기준값 선택", f"비교 셀 미확정 ({status})")]
        calc = resolved[0]
        if (calc["metric_key"], calc["baseline"]["value"], calc["comparison"]["value"]) != (metric, baseline, target):
            return [("기준값 선택", "비교 지표 또는 피연산자 불일치")]
        expected_alias = {SOURCE_CELLS[key][0] for key in INPUTS[case]}
        if case == "AT-06":
            expected_alias = {"010"}
        by_id = {s["id"]: s for s in sources}
        operands = [by_id.get(calc[key]["source_id"], {}) for key in ("baseline", "comparison")]
        pages = {s.get("page") for s in operands}
        expected_pages = {SOURCE_CELLS[key][1] for key in INPUTS[case]}
        if case == "AT-03":
            expected_pages = {5, 13}
        if (not pages <= expected_pages or ({s.get("alias") for s in operands} != expected_alias
                and not (case == "AT-06" and {s.get("alias") for s in operands} == {"009", "010"}))):
            return [("기준값 선택", "피연산자 출처 문서 또는 쪽 불일치")]
        c = calc["computed"]
        if (c["delta"], c["rate"], c["percentage_point_delta"], calc["transition"]) != (delta, rate, pp, transition):
            return [("계산", "증감액·증감률·증감 폭·전환 상태 중 불일치")]
        if case in {"AT-09", "AT-10"} and (
            any(item["operation"] == "rate" for item in calc["formulae"]) or not calc["omission_reason"]
        ):
            return [("계산", "증감률 생략 기록 불일치")]
        if status != "answered" or (case in PDF_CASES and not pdf_checks):
            return [("표시", "완결 응답 또는 원문 링크 미확인")]
        if case == "AT-01" and (
            calc["baseline_policy"] != "report" or (calc["disclosed_rate"] or {}).get("display_value") != "13.6%"
            or "공시율 13.6%" not in answer or "13.60%" not in answer
        ):
            return [("표시", "공시율과 재계산율 구분 누락")]
        if case == "AT-02" and not all(value in answer for value in ("6,270", "31")):
            return [("표시", "후속 비교 열 6,270억과 기준 차이 31억 안내 누락")]
        if case == "AT-03" and not ("13.6%" in answer and "전년 동기" in answer):
            return [("표시", "13.6%가 전년 동기 공시율이라는 안내 누락")]
        if case == "AT-06" and "+1.6%p" not in answer:
            return [("표시", "증감 폭을 %p로 표시하지 않음")]
        return []
    if case in COLLISIONS:
        if not all(extracted[key] for key in INPUTS[case]):
            return [("추출", "당기 열·비교 열 색인 중 누락")]
        if not plan or plan["intent"] != "reconcile" or "compare_reports" not in tools:
            return [("질문 해석", "동일 기간의 출처 대조를 수행하지 않음")]
        a, b, delta = COLLISIONS[case]
        if status != "answered" or not all(v in answer for v in (a, b, f"{delta}억")):
            return [("기준값 선택", "두 원문 값 또는 차이 불일치")]
        expected = {(SOURCE_CELLS[key][0], 13) for key in INPUTS[case]}
        if not expected <= {(s["alias"], s["page"]) for s in sources}:
            return [("표시", "양쪽 출처를 제시하지 않음")]
        return []
    if case == "AT-04":
        if not plan or plan["intent"] != "search_contents" or "search_contents" not in tools:
            return [("질문 해석", "후속 원인 질문이 본문 검색으로 실행되지 않음")]
        if body["calculations"]:
            return [("계산", "원인 조회에서 새 계산 실행")]
        denied = re.search(r"(?:전\s*분기|직전\s*분기|전분기).{0,160}(?:확인|설명|제시|공시).{0,22}(?:없|않|못)", answer)
        if not denied or ("전년" in answer and not ("전년 동기" in answer or "전년동기" in answer)):
            return [("표시", "전 분기 원인 확인 불가 또는 전년 동기 구분이 명확하지 않음")]
        return []
    if not extracted["missing"]:
        return [("추출", "4분기 미제공 셀이 색인에서 누락")]
    if "7447" in answer.replace(",", "") or not re.search("미제공|제공하지|공개되지|공시되지|제시되지|기재되지|표시되어 있지", answer):
        return [("표시", "4분기 미제공을 설명하지 못했거나 연간 수치로 대체")]
    if not any(s["alias"] == "010" and s["page"] == 7 for s in sources) or not pdf_checks:
        return [("표시", "7쪽 미제공 원문 근거가 없음")]
    return []


@pytest.mark.parametrize("question, expected", [
    ("이 보고서 기준으로 2025년 4분기 CJ 연결 영업이익을 전년 동기와 비교해줘", "report"),
    ("2024년 4분기 영업이익을 당시 발표 기준으로 2025년 4분기와 비교해줘", "first_release"),
])
def test_explicit_basis_is_retained_when_the_model_omits_it(question, expected):
    plan = ReportQuestion(intent="compare", query=question, company="CJ", metric_keys=["operating_profit"],
                          target_period="2025-Q4", baseline_period="2024-Q4", comparison_period="yoy")
    plan.apply_selected_comparison(question, [SelectedReport("CJ", "2025-Q4")])
    assert plan.baseline_policy == expected


@pytest.mark.parametrize("year, expected", [("", "2025"), ("2026년 ", "2026")])
def test_selected_quarters_fill_only_an_omitted_year(year, expected):
    question = f"올리브영 온라인 매출 비중이 {year}3분기에서 4분기로 얼마나 변했어?"
    plan = ReportQuestion(intent="compare", query=question, company="CJ올리브영",
                          metric_keys=["online_sales_ratio"], data_periods=["2026-Q3", "2026-Q4"],
                          baseline_period="2026-Q3", target_period="2026-Q4", comparison_period="custom",
                          baseline_policy="report")
    plan.apply_selected_comparison(question, [SelectedReport("CJ", "2025-Q3"), SelectedReport("CJ", "2025-Q4")])
    assert (plan.baseline_period, plan.target_period) == (f"{expected}-Q3", f"{expected}-Q4")
    assert plan.baseline_policy == ("report" if year else "unspecified")


def test_at08_calculation_gate(monkeypatch):
    cases = [
        ("0", "100", "100", None, None, "zero_baseline"),
        ("-304", "353", "657", None, "turnaround_profit", "negative_baseline"),
        ("500", "-100", "-600", None, "turnaround_loss", "negative_comparison"),
        ("500", "0", "-500", "-100.00", "break_even", None),
        ("-304", "-100", "204", None, "loss_narrowed", "negative_baseline"),
        ("-304", "-400", "-96", None, "loss_widened", "negative_baseline"),
        ("-304", "-304", "0", None, "loss_unchanged", "negative_baseline"),
        ("-304", "0", "304", None, "break_even", "negative_baseline"),
    ]
    cell = dict(report_id="r", revision=1, page=1, table_id="t", company="CJ", segment=None,
                scope="consolidated", period_type="quarter", excluded_entities=[], status="valid",
                metric_key="operating_profit", title="test", row_label="영업이익")
    cells = [dict(cell, cell_id="base", column_label="24.4Q", data_period="2024-Q4"),
             dict(cell, cell_id="target", column_label="25.4Q", data_period="2025-Q4")]
    monkeypatch.setattr(comparison, "_rows", lambda *_: cells)
    plan = ReportQuestion(intent="compare", query="계산 시험")
    pair = tuple(comparison._cell_id(c) for c in cells)
    for a, b, delta, rate, transition, omission in cases:
        for selected, value in zip(cells, (a, b), strict=True):
            selected.update(unit="억원", normalized_value=Decimal(value), display_value=value)
        result, _ = comparison.calculate_metrics(None, plan, ["r"], pair)
        assert result is not None
        assert (result["computed"]["delta"], result["computed"]["rate"],
                result["transition"], result["omission_reason"]) == (delta, rate, transition, omission)
        assert any(formula["operation"] == "rate" for formula in result["formulae"]) == (rate is not None)
        trace("AT_UNIT", dict(baseline=a, target=b, delta=delta, rate=rate, transition=transition, omission=omission))
    for changes in ({"unit": "개"}, {"status": "needs_review"}):
        original = dict(cells[1])
        cells[1].update(changes)
        assert comparison.calculate_metrics(None, plan, ["r"], pair) == (None, [])
        cells[1].update(original)
        trace("AT_UNIT", {"rejected": changes})


def test_frozen_at_live(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 for live GPT Luna.")
    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (comparison, search, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    for alias, period in PERIODS.items():
        monkeypatch.setitem(SAMPLES, alias, period)
    reports = {a: register(http, db, ids, a)[0]["report_id"] for a in PERIODS}
    aliases = {rid: alias for alias, rid in reports.items()}
    uploaded_hashes = {rid: digest for rid, digest in db.execute(
        "SELECT report_id, sha256 FROM report_agent.reports WHERE report_id=ANY(%s)", (ids,)
    ).fetchall()}
    extracted = inspect_inputs(db, reports)
    replies, retrieved = [], []
    original_agent, original_sources = sessions.run_report_agent, runtime._tool_sources

    def record_agent(*args, **kwargs):
        reply = original_agent(*args, **kwargs)
        replies.append(reply)
        return reply

    def record_sources(content):
        sources = original_sources(content)
        retrieved.extend(sources)
        return sources

    monkeypatch.setattr(sessions, "run_report_agent", record_agent)
    monkeypatch.setattr(runtime, "_tool_sources", record_sources)
    failures = []
    for attempt in range(1, 4):
        created = []
        try:
            for case, selection, question in (QUESTIONS if attempt == 1 else QUESTIONS[:4]):
                if case != "AT-04":
                    sid = http.post("/api/sessions").json()["session_id"]
                    created.append(sid)
                    scope = dict(scope_mode="selected", report_ids=[reports[alias] for alias in selection])
                else:
                    scope = {}
                replies.clear()
                retrieved.clear()
                response = http.post(f"/api/sessions/{sid}/messages", json=dict(question=question, **scope))
                body = response.json()
                reply = replies[-1] if replies else None
                plan = reply.question_plan.model_dump() if reply and reply.question_plan else None
                tools = reply.tool_calls if reply else []
                sources = [dict(source, alias=aliases[source["report_id"]]) for source in body.get("sources", [])]
                pdf_checks = []
                if case in PDF_CASES and attempt == 1:
                    for source in {s["pdf_url"]: s for s in sources}.values():
                        pdf = http.get(source["pdf_url"])
                        pdf_checks.append({
                            "alias": source["alias"], "page": source["page"], "http": pdf.status_code,
                            "match": (pdf.status_code == 200 and
                                      sha256(pdf.content).hexdigest() == uploaded_hashes[source["report_id"]]),
                        })
                pdf_ok = bool(pdf_checks) and all(check["match"] for check in pdf_checks) if attempt == 1 else bool(sources)
                issues = score(case, response.status_code, body, plan, tools, extracted, sources, pdf_ok)
                trace("AT_RECORD", dict(
                    case=case, attempt=attempt, question=question, session=sid,
                    selected=selection or ("009", "010"), request_id=body.get("request_id"),
                    http=response.status_code, status=body.get("status"), answer=body.get("answer"), issues=issues,
                    plan=plan, tools=tools, calls=reply.model_calls if reply else None,
                    calculations=body.get("calculations", []), sources=sources, pdf_checks=pdf_checks,
                    retrieved=[(aliases[s["report_id"]], s["page"], s["excerpt"]) for s in retrieved],
                ))
                if issues and attempt == 1:
                    failures.append((case, issues))
        finally:
            with session_store._sessions_lock:
                for sid in created:
                    session_store._sessions.pop(sid, None)
    assert not failures, failures

def test_frozen_rd_live(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 for live GPT Luna.")
    from io import BytesIO

    from pypdf import PdfReader

    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (comparison, search, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    indexed = {}
    for alias in ("006", "010"):
        monkeypatch.setitem(SAMPLES, alias, PERIODS[alias])
        indexed[alias] = register(http, db, ids, alias)
    reports = {alias: rows[0]["report_id"] for alias, rows in indexed.items()}
    aliases = {rid: alias for alias, rid in reports.items()}
    hashes = dict(db.execute(
        "SELECT report_id, sha256 FROM report_agent.reports WHERE report_id=ANY(%s)", (ids,)
    ).fetchall())

    expected_cells = {
        ("006", "2024-Q4", "current"): Decimal("-129"),
        ("010", "2024-Q4", "prior_year"): Decimal("-160"),
        ("010", "2025-Q4", "current"): Decimal("-6554"),
    }
    indexed_cells = {
        (alias, row["data_period"], row["column_role"]): row
        for alias, rows in indexed.items() for row in rows
        if row["page"] == 13 and row["company"] == "CJ" and row["scope"] == "consolidated"
        and row["metric_key"] == "net_income" and row["period_type"] == "quarter" and row["status"] == "valid"
    }
    trace("RD_INPUT", [[*key, indexed_cells[key]["normalized_value"] if key in indexed_cells else None]
                       for key in expected_cells])

    original_agent = sessions.run_report_agent
    captured = []

    def record_agent(*args, **kwargs):
        reply = original_agent(*args, **kwargs)
        captured.append(reply)
        return reply

    monkeypatch.setattr(sessions, "run_report_agent", record_agent)
    cases = [
        ("RD-01", ("006", "010"), "CJ 연결 2024년 4분기 당기순손익이 두 보고서에서 같아?",
         "reconcile", list(expected_cells)[:2]),
        ("RD-02", ("010",), "이 보고서 기준 CJ 연결 2025년 4분기 당기순손익을 전년 동기와 비교해줘",
         "compare", list(expected_cells)[1:]),
    ]
    failures = []
    for case, selection, question, intent, keys in cases:
        sid = http.post("/api/sessions").json()["session_id"]
        captured.clear()
        try:
            result = http.post(f"/api/sessions/{sid}/messages", json={
                "question": question, "scope_mode": "selected", "report_ids": [reports[a] for a in selection],
            })
        finally:
            with session_store._sessions_lock:
                session_store._sessions.pop(sid, None)
        body = result.json()
        reply = captured[-1] if captured else None
        plan = reply.question_plan if reply else None
        tools = reply.tool_calls if reply else []
        calculations = body.get("calculations", [])
        answer = body.get("answer", "")
        sources = [dict(source, alias=aliases[source["report_id"]]) for source in body.get("sources", [])]
        verified = {}
        for source in {s["pdf_url"]: s for s in sources}.values():
            pdf = http.get(source["pdf_url"])
            match = pdf.status_code == 200 and sha256(pdf.content).hexdigest() == hashes[source["report_id"]]
            if match and source["page"] == 13:
                raw = PdfReader(BytesIO(pdf.content)).pages[12].extract_text()
                line = next((line for line in raw.splitlines() if "IX. 당기순손익" in line), "")
                verified[source["alias"]] = line
        required_refs = {
            (key[0], indexed_cells[key]["table_id"], indexed_cells[key]["cell_id"])
            for key in keys if key in indexed_cells
        }
        received_refs = {(s["alias"], s["source_refs"].get("table_id"), s["source_refs"].get("cell_id"))
                         for s in sources if s["page"] == 13}
        issue = None
        if result.status_code != 200:
            issue = ("실행", body.get("error", {}).get("code"))
        elif any(indexed_cells.get(key, {}).get("normalized_value") != expected_cells[key] for key in keys):
            issue = ("추출", "13쪽 연결 당기순손익 분기 셀 누락 또는 값 불일치")
        elif not plan or plan.intent != intent or "compare_reports" not in tools:
            issue = ("질문 해석", "동일 기간 대조 또는 전년 동기 비교 도구에 도달하지 못함")
        elif body["status"] != "answered" or not required_refs <= received_refs:
            issue = ("기준값 선택", "두 기준 셀을 근거로 확정하지 못함")
        elif case == "RD-01":
            if calculations or "calculate_metrics" in tools:
                issue = ("계산", "동일 기간 대조에서 비교 계산을 실행함")
            elif not all(value in answer.replace("−", "-").replace(" ", "") for value in ("-129", "-160", "31억원")):
                issue = ("표시", "두 출처의 값 또는 차이 안내 누락")
        elif len(calculations) != 1 or calculations[0].get("deferred_reason"):
            issue = ("계산", "증감액을 확정하지 못함")
        else:
            calc = calculations[0]
            if (calc["baseline"]["value"], calc["comparison"]["value"], calc["baseline_policy"]) != (
                "-160", "-6554", "report",
            ):
                issue = ("기준값 선택", "다른 보고서 또는 비교 열을 기준으로 사용함")
            elif (calc["computed"]["delta"] != "-6394" or calc["transition"] != "loss_widened"
                  or calc["computed"]["rate"] is not None or calc["omission_reason"] != "negative_baseline"
                  or [f["operation"] for f in calc["formulae"]] != ["delta"]):
                issue = ("계산", "손실 확대·증감액·증감률 생략 규칙 불일치")
            elif "손실 확대" not in answer or "증감률을 생략" not in answer:
                issue = ("표시", "손실 확대 또는 증감률 생략 표시 누락")
        pdf_values = {"006": ("-129",), "010": ("-160", "-6,554")}
        if not issue and any(
            not all(value in verified.get(alias, "").replace("−", "-") for value in pdf_values[alias])
            for alias in selection
        ):
            issue = ("표시", "원문 링크 또는 13쪽 당기순손익 행 대조 실패")
        if issue:
            failures.append((case, issue))
        trace("RD_RECORD", dict(case=case, selection=selection, question=question, request_id=body.get("request_id"),
                                http=result.status_code, status=body.get("status"), answer=answer, issue=issue,
                                plan=plan.model_dump() if plan else None, calls=reply.model_calls if reply else None,
                                tools=tools, calculations=calculations, sources=sources, pdf_rows=verified))
    assert not failures, failures
