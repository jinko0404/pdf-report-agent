"""Live, rollback-only metric index checks. Select development and holdout separately."""
import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.documents import confirmation, registration
from app.documents.metrics import normalized, read_period
from app.main import app
from app.storage.database import connect_database

DATA = Path(__file__).resolve().parents[1] / "data"
SAMPLES = {"005": "2024-Q3", "009": "2025-Q3", "010": "2025-Q4"}


@pytest.fixture
def metric_workspace(monkeypatch):
    if os.environ.get("RUN_METRIC_CELLS_INSPECTION") != "1":
        pytest.skip("Set RUN_METRIC_CELLS_INSPECTION=1 for the configured project database.")

    ids = []
    with TemporaryDirectory() as folder, connect_database() as db:
        monkeypatch.setenv("REPORT_STORAGE_ROOT", folder)

        @contextmanager
        def savepoint():
            with db.transaction():
                yield db

        for module in (registration, confirmation):
            monkeypatch.setattr(module, "connect_database", savepoint)
        with db.transaction(force_rollback=True), TestClient(app) as http:
            try:
                yield http, db, ids
            finally:
                chunk_ids = [row[0] for row in db.execute(
                    "SELECT chunk_id FROM report_agent.chunks WHERE report_id = ANY(%s)", (ids,))]
    assert not Path(folder).exists()
    with connect_database() as verify:
        for table in ("reports", "jobs", "report_versions", "metric_cells", "chunks"):
            assert not verify.execute(
                f"SELECT 1 FROM report_agent.{table} WHERE report_id = ANY(%s)", (ids,)).fetchone()
        assert not verify.execute(
            "SELECT 1 FROM report_agent.chunk_periods WHERE chunk_id = ANY(%s)", (chunk_ids,)).fetchone()
    print("Rollback verified for", len(ids), "reports and", len(chunk_ids), "chunks")


def register(http, db, ids, alias):
    period = SAMPLES[alias]
    path = DATA / f"CJ_{period.replace('-', '_')}_경영실적.pdf"
    content = path.read_bytes()
    uploaded = http.post("/api/reports", files={"file": (path.name, content, "application/pdf")})
    if uploaded.status_code == 200 and uploaded.json().get("duplicate"):
        # Never confirm or edit a pre-existing report.
        uploaded = http.post("/api/reports", files={"file": (path.name, content + b"\n" * 37, "application/pdf")})
    assert uploaded.status_code == 202
    rid = uploaded.json()["report_id"]
    ids.append(rid)
    assert http.get("/api/jobs/" + uploaded.json()["job_id"]).json()["state"] == "completed"
    url = "/api/reports/" + rid
    draft = http.get(url, params={"view": "draft"}).json()
    confirmed = http.post(url + "/confirm", json={k: draft[k] for k in ("base_revision", "draft_revision")})
    assert confirmed.status_code == 202
    job = http.get("/api/jobs/" + confirmed.json()["job_id"]).json()
    assert job["state"] == "completed"
    assert db.execute("SELECT issuer, report_period, active_revision FROM report_agent.reports WHERE report_id=%s",
                      (rid,)).fetchone() == ("CJ", period, 1)
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("SELECT * FROM report_agent.metric_cells WHERE report_id=%s AND revision=1",
                              (rid,)).fetchall()
    cells = {(c["table_id"], c["cell_id"]): c for c in http.get(url).json()["document"]["cells"]
             if "column_role" in c}
    assert len(rows) == len(cells) == job["result"]["metric_cells"] > 0
    for row in rows:
        cell = cells[row["table_id"], row["cell_id"]]
        assert row["report_period"] == period
        for field in row.keys() - {"report_id", "revision", "report_period", "normalized_value"}:
            assert row[field] == cell[field], (alias, row, field)
        if row["status"] == "valid":
            assert row["normalized_value"] == Decimal(cell["normalized_value"])
            assert row["excluded_entities"] is not None and row["company"] and row["metric_key"]
        else:
            assert row["normalized_value"] is cell["normalized_value"] is None
    print(alias, {status: sum(r["status"] == status for r in rows)
                  for status in ["valid", "not_provided", "needs_review"]},
          "total", len(rows), "mapped", sum(bool(r["metric_key"]) for r in rows),
          "chunks", job["result"]["chunks"], "embeddings", job["result"]["embeddings"])
    return rows


def check(rows, page, key, period, value, *, role="current", kind="quarter", company="CJ",
          segment=None, scope="consolidated", unit="억원", exclusions=()):
    matches = [r for r in rows if (r["page"], r["metric_key"], r["data_period"], r["period_type"],
               r["column_role"], r["company"], r["segment"], r["scope"]) ==
               (page, key, period, kind, role, company, segment, scope)]
    assert len(matches) == 1, (page, key, period, matches)
    row = matches[0]
    assert row["unit"] == unit and row["excluded_entities"] == list(exclusions)
    if value is None:
        assert row["status"] == "not_provided" and row["display_value"] == "-"
    else:
        assert row["status"] == "valid" and row["normalized_value"] == Decimal(value), row
    return row


def test_development(metric_workspace):
    old = register(*metric_workspace, "005")
    new = register(*metric_workspace, "009")
    check(old, 5, "revenue", "2024-Q3", 108452)
    check(old, 5, "revenue", "2024-Q3", 42747, segment="물류&신유통")
    a = check(old, 5, "operating_profit", "2024-Q3", 6748)
    check(old, 13, "operating_profit", "2024-Q3", 19174, kind="ytd")
    b = check(new, 13, "operating_profit", "2024-Q3", 6701, role="prior_year")
    assert a["normalized_value"] - b["normalized_value"] == 47
    check(new, 13, "revenue", "2025-Q3", 114285)
    check(new, 13, "operating_profit", "2025-Q3", 6657)
    check(new, 13, "operating_profit", "2025-Q3", "-0.7", role="yoy_rate", unit="%")
    check(new, 13, "operating_margin", "2025-Q3", "5.8", unit="%")
    check(new, 13, "net_income", "2024-Q3", -2998, role="prior_year")
    check(new, 13, "net_income_parent", "2025-Q3", 1436)
    check(new, 13, "net_income_noncontrolling", "2025-Q3", 1586)
    check(new, 15, "operating_profit", "2025-Q3", 208, scope="separate")
    check(new, 6, "operating_profit", "2025-Q3", 2026, company="CJ제일제당", exclusions=["CJ대한통운"])
    olive = dict(company="CJ올리브영", scope="separate")
    store = check(new, 7, "store_count", "2025-Q3", 1394, unit="개", **olive)
    assert store["raw_value"] is None and store["display_value"] == "1,394"
    check(new, 7, "online_sales_ratio", "2025-Q3", "30.0", unit="%", **olive)
    check(new, 7, "operating_profit", "2025-Q3", None, **olive)


def test_holdout(metric_workspace):
    rows = register(*metric_workspace, "010")
    check(rows, 13, "operating_profit", "2024-Q4", 6270, role="prior_year")
    check(rows, 13, "operating_profit", "2025-Q4", 7123)
    check(rows, 13, "operating_profit", "2025-Q4", "13.6", role="yoy_rate", unit="%")
    check(rows, 13, "revenue", "2025-Q4", 118709)
    check(rows, 13, "revenue", "2025", 450188, kind="annual")
    check(rows, 15, "operating_profit", "2025-Q4", 358, scope="separate")
    olive = dict(company="CJ올리브영", scope="separate")
    check(rows, 7, "operating_profit", "2025-Q4", None, **olive)
    check(rows, 7, "operating_profit", "2025", 7447, kind="annual", **olive)
    check(rows, 7, "online_sales_ratio", "2025-Q4", "31.6", unit="%", **olive)
    check(rows, 7, "online_sales_ratio", "2025-Q3", "30.0", role="prior_quarter", unit="%", **olive)


def test_normalization_boundaries():
    cell = dict(metric_key="operating_profit", unit="억원", status="valid", company="CJ",
                scope="consolidated", excluded_entities=[], data_period="2025-Q3", period_type="quarter",
                column_role="current", row_label="영업손실")
    for raw, value in [("0", "0"), ("−304", "-304"), ("304", "-304"), ("1,234", "-1234")]:
        assert normalized(dict(cell, display_value=raw)) == ("valid", value)
    for raw in ("6,6576,701", "1 234", "NaN", "12.3%", None):
        assert normalized(dict(cell, display_value=raw)) == ("needs_review", None)
    assert normalized(dict(cell, display_value="1", excluded_entities=None)) == ("needs_review", None)
    assert read_period("2025", "2025-Q3") is None


def test_comparison_chat_live(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 to call the configured model.")
    from app.agent import comparison, sessions as session_store
    from app.api import sessions

    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (comparison, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    reports = {}
    for alias in SAMPLES:
        reports[alias] = register(http, db, ids, alias)[0]["report_id"]
    cases = [
        ("QoQ", "2025년 4분기 CJ 연결 영업이익이 직전 분기보다 얼마나 늘었어?", ["009", "010"],
         "answered", "466", "7.00", ("6657", "7123")),
        ("YoY", "2025년 4분기 보고서 같은 표 기준으로 CJ 연결 영업이익 전년 동기 대비 증감액과 증감률을 계산해줘.",
         ["010"], "answered", "853", "13.60", ("6270", "7123")),
        ("first_release", "각 분기 최초 발표값으로 2025년 3분기 CJ 연결 영업이익의 전년 동기 대비 증감액과 증감률을 계산해줘.",
         ["005", "009"], "answered", "-91", "-1.35", ("6748", "6657")),
        ("ratio", "CJ올리브영 별도 기준 2025년 3분기와 4분기 온라인 매출 비중 차이를 비교해줘.",
         ["009", "010"], "answered", None, None, ("30.0", "31.6")),
        ("collision", "2024년 3분기 CJ 연결 영업이익이 2024년 3분기 보고서와 2025년 3분기 보고서에 각각 얼마인지 대조해줘.",
         ["005", "009"], "answered", None, None, None),
        ("missing", "2025년 4분기 보고서의 CJ올리브영 분기 영업이익을 같은 표에서 전년 동기와 비교해줘.",
         ["010"], "insufficient_evidence", None, None, None),
        ("margin", "2025년 4분기 CJ 연결 영업이익률을 영업이익과 매출액으로 직접 계산해줘.",
         ["010"], "answered", None, "6.00", ("118709", "7123")),
    ]
    for label, question, aliases, status, delta, rate, operands in cases:
        sid = http.post("/api/sessions").json()["session_id"]
        try:
            response = http.post(f"/api/sessions/{sid}/messages", json={
                "question": question, "scope_mode": "selected",
                "report_ids": [reports[alias] for alias in aliases],
            })
        finally:
            with session_store._sessions_lock:
                session_store._sessions.pop(sid, None)
        body = response.json()
        assert response.status_code == 200 and body["status"] == status, (label, body)
        sources = {source["id"]: source for source in body["sources"]}
        assert {s["report_id"] for s in sources.values()} == {reports[alias] for alias in aliases}
        assert all(s["pdf_url"].endswith(f'#page={s["page"]}') for s in sources.values())
        if operands:
            calc = body["calculations"][0]
            assert calc["computed"]["delta"] == delta and calc["computed"]["rate"] == rate, (label, calc)
            assert tuple(calc[k]["value"] for k in ("baseline", "comparison")) == operands
            assert all(calc[k]["source_id"] in sources for k in ("baseline", "comparison"))
            if label == "YoY":
                assert calc["disclosed_rate"]["display_value"] == "13.6%"
            if label == "ratio":
                assert calc["computed"]["percentage_point_delta"] == "1.6"
        elif label == "collision":
            assert all(v in body["answer"] for v in ("6,748", "6,701", "47"))
        else:
            assert all(c["deferred_reason"] for c in body["calculations"])
            assert "7447" not in body["answer"] and "7,447" not in body["answer"]
        print(label, status, operands, delta, rate)


@pytest.mark.parametrize("a,b,rate,transition,omission", [
    ("0", "100", None, None, "zero_baseline"),
    ("-304", "353", None, "turnaround_profit", "negative_baseline"),
    ("500", "-100", None, "turnaround_loss", "negative_comparison"),
    ("500", "0", "-100.00", "break_even", None),
    ("-304", "-100", None, "loss_narrowed", "negative_baseline"),
    ("-304", "-400", None, "loss_widened", "negative_baseline"),
    ("-304", "-304", None, "loss_unchanged", "negative_baseline"),
    ("-304", "0", None, "break_even", "negative_baseline"),
])
def test_comparison_calculation_boundaries(a, b, rate, transition, omission):
    from app.agent.comparison import _arithmetic

    result = _arithmetic(Decimal(a), Decimal(b), "억원", "operating_profit")
    assert result["computed"]["delta"] == str(Decimal(b) - Decimal(a))
    assert result["computed"]["rate"] == rate
    assert result["transition"] == transition
    assert result["omission_reason"] == omission
    assert any(f["operation"] == "rate" for f in result["formulae"]) == (rate is not None)


def test_summary_then_source_in_same_chat(metric_workspace, monkeypatch):
    if os.environ.get("RUN_GPT_LUNA_INTEGRATION") != "1":
        pytest.skip("Set RUN_GPT_LUNA_INTEGRATION=1 to call the configured model.")
    from app.agent import sessions as session_store, summary
    from app.api import sessions

    http, db, ids = metric_workspace

    @contextmanager
    def savepoint():
        with db.transaction():
            yield db

    for module in (summary, sessions):
        monkeypatch.setattr(module, "connect_database", savepoint)
    sid = http.post("/api/sessions").json()["session_id"]
    endpoint = f"/api/sessions/{sid}/messages"
    try:
        for alias, period, profit in [("009", "2025-Q3", "6,657"), ("010", "2025-Q4", "7,123")]:
            rid = register(http, db, ids, alias)[0]["report_id"]
            response = http.post(endpoint, json={
                "question": "선택한 보고서 한 편 전체를 요약해줘. 연결 매출과 영업이익, 변동 요인을 포함해줘.",
                "scope_mode": "selected", "report_ids": [rid],
            })
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["status"] == "answered" and profit in body["answer"], body
            coverage = body["summary_coverage"]
            assert (coverage["report_id"], coverage["revision"], coverage["target_kind"]) == (rid, 1, "active")
            assert coverage["total_pages"] == 16 and coverage["processed_pages"] == list(range(1, 17))
            assert body["scope"]["report_versions"] == [{"report_id": rid, "revision": 1}]
            sources = {s["id"]: s for s in body["sources"]}
            assert all((s["report_id"], s["revision"]) == (rid, 1) for s in sources.values())
            claim = next(c for c in body["claims"] if "연결 영업이익은" in c["text"] and profit in c["text"])
            cited = sources[claim["source_ids"][0]]
            number = list(sources).index(cited["id"]) + 1
            response = http.post(endpoint, json={"question": f"그 영업이익의 원문 [{number}]를 보여줘."})
            assert response.status_code == 200, response.text
            followup = response.json()
            assert followup["status"] == "answered" and followup["summary_coverage"] is None
            source = followup["sources"][0]
            assert len(followup["sources"]) == 1
            assert (source["id"], source["report_id"], source["revision"], source["page"]) == (
                cited["id"], rid, 1, cited["page"],
            )
            cell = source["table_cells"][0]
            assert cell["data_period"] == period and cell["display_value"] == profit
            assert "영업이익" in cell["row_label"] and cell["column_label"]
            assert source["pdf_url"].endswith(f'#page={source["page"]}')
            pdf = http.get(source["pdf_url"])
            assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
            print(alias, "pages", coverage["total_pages"], "claims", len(body["claims"]),
                  "citation", number, "page", source["page"], "revision", source["revision"], "profit", profit)

        jobs_before = db.execute("SELECT count(*) FROM report_agent.jobs WHERE report_id=%s", (rid,)).fetchone()
        direct = http.post(f"/api/reports/{rid}/summary",
                           json={"target_kind": "active", "revision": 1, "mode": "generate"})
        assert direct.status_code == 200, direct.text
        assert direct.json()["summary_coverage"] == coverage
        assert db.execute("SELECT count(*) FROM report_agent.jobs WHERE report_id=%s", (rid,)).fetchone() == jobs_before
        assert http.get(f"/api/reports/{rid}").json()["document"]["summary"] is None
        print("Direct synchronous summary returned a candidate without creating a job")
        # Simulate version publication inside the rollback-only transaction.
        db.execute("""
            INSERT INTO report_agent.report_versions (report_id, revision, json_path, json_sha256, page_count)
            SELECT report_id, 2, json_path, json_sha256, page_count FROM report_agent.report_versions
            WHERE report_id = %s AND revision = 1
            """, (rid,))
        db.execute("UPDATE report_agent.reports SET active_revision=2 WHERE report_id=%s", (rid,))
        rejected = http.post(endpoint, json={"question": "직전 답변의 출처 [1] 원문을 다시 보여줘."})
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "REVISION_CONFLICT", rejected.text
        assert http.get(source["pdf_url"]).status_code == 409
        stale = http.post(f"/api/reports/{rid}/summary",
                          json={"target_kind": "active", "revision": 1, "mode": "generate"})
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "REVISION_CONFLICT"
        print("Previous chat citation, versioned PDF and stale summary request rejected with HTTP 409")
    finally:
        with session_store._sessions_lock:
            session_store._sessions.pop(sid, None)
