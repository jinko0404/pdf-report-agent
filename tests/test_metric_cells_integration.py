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
