"""Inspect metric_cells for RPT-005/009/010 in the configured project database.

Run with RUN_METRIC_CELLS_INSPECTION=1. All database writes are rolled back.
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

from app.main import app
from app.storage.database import connect_database

SAMPLES = {
    "RPT-005": Path(__file__).resolve().parents[1] / "data" / "CJ_2024_Q3_경영실적.pdf",
    "RPT-009": Path(__file__).resolve().parents[1] / "data" / "CJ_2025_Q3_경영실적.pdf",
    "RPT-010": Path(__file__).resolve().parents[1] / "data" / "CJ_2025_Q4_경영실적.pdf",
}
EXPECTED_PERIODS = {"RPT-005": "2024-Q3", "RPT-009": "2025-Q3", "RPT-010": "2025-Q4"}


@pytest.fixture
def metric_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    if os.environ.get("RUN_METRIC_CELLS_INSPECTION") != "1":
        pytest.skip("Set RUN_METRIC_CELLS_INSPECTION=1 to inspect the configured PostgreSQL database.")

    outer = connect_database()
    outer.autocommit = False
    lock = threading.RLock()
    savepoint_ids = count(1)
    baseline_count = outer.execute("SELECT count(*) FROM report_agent.reports").fetchone()[0]
    inserted: dict[str, str] = {}

    class SavepointContext:
        def __init__(self):
            self.name = f"metric_inspection_{next(savepoint_ids)}"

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

    def transaction_connection():
        return SavepointContext()

    import app.documents.confirmation as confirmation
    import app.documents.registration as registration

    monkeypatch.setattr(registration, "connect_database", transaction_connection)
    monkeypatch.setattr(confirmation, "connect_database", transaction_connection)
    monkeypatch.setenv("REPORT_STORAGE_ROOT", str(tmp_path))

    workspace = {"client": None, "connection": outer, "inserted": inserted, "storage": tmp_path}
    try:
        with TestClient(app) as client:
            workspace["client"] = client
            yield workspace
    finally:
        outer.rollback()
        outer.close()
        with connect_database() as verify:
            assert verify.execute("SELECT count(*) FROM report_agent.reports").fetchone()[0] == baseline_count
            for report_id in inserted.values():
                assert verify.execute(
                    "SELECT 1 FROM report_agent.reports WHERE report_id = %s", (report_id,),
                ).fetchone() is None
                assert verify.execute(
                    "SELECT 1 FROM report_agent.jobs WHERE report_id = %s", (report_id,),
                ).fetchone() is None
                assert verify.execute(
                    "SELECT 1 FROM report_agent.metric_cells WHERE report_id = %s", (report_id,),
                ).fetchone() is None
        shutil.rmtree(tmp_path / "reports", ignore_errors=True)
        assert not (tmp_path / "reports").exists()


def test_rpt005_009_010_metric_cells_shape_and_values(metric_workspace):
    http: TestClient = metric_workspace["client"]
    conn = metric_workspace["connection"]
    observed: dict[str, dict] = {}

    for alias, path in SAMPLES.items():
        upload = http.post("/api/reports", files={
            "file": (path.name, path.read_bytes() + b"\n" * (17 + len(alias)), "application/pdf"),
        })
        assert upload.status_code == 202, upload.text
        report_id = upload.json()["report_id"]
        metric_workspace["inserted"][alias] = report_id
        registration = http.get(f"/api/jobs/{upload.json()['job_id']}").json()
        assert registration["state"] == "completed", registration

        draft_response = http.get(f"/api/reports/{report_id}", params={"view": "draft"})
        assert draft_response.status_code == 200, draft_response.text
        draft = draft_response.json()
        confirmed = http.post(f"/api/reports/{report_id}/confirm", json={
            "base_revision": draft["base_revision"],
            "draft_revision": draft["draft_revision"],
        })
        assert confirmed.status_code == 202, confirmed.text
        indexing = http.get(f"/api/jobs/{confirmed.json()['job_id']}").json()
        assert indexing["state"] == "completed", indexing

        count_names = ["total", "valid", "not_provided", "needs_review", "company_set",
                       "segment_set", "scope_set", "exclusions_set", "metric_key_set",
                       "data_period_set", "period_type_set", "column_role_set", "unit_set",
                       "normalized_value_set"]
        counts_row = conn.execute("""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE status = 'valid') AS valid,
                   count(*) FILTER (WHERE status = 'not_provided') AS not_provided,
                   count(*) FILTER (WHERE status = 'needs_review') AS needs_review,
                   count(*) FILTER (WHERE company IS NOT NULL) AS company_set,
                   count(*) FILTER (WHERE segment IS NOT NULL) AS segment_set,
                   count(*) FILTER (WHERE scope IS NOT NULL) AS scope_set,
                   count(*) FILTER (WHERE excluded_entities IS NOT NULL) AS exclusions_set,
                   count(*) FILTER (WHERE metric_key IS NOT NULL) AS metric_key_set,
                   count(*) FILTER (WHERE data_period IS NOT NULL) AS data_period_set,
                   count(*) FILTER (WHERE period_type IS NOT NULL) AS period_type_set,
                   count(*) FILTER (WHERE column_role IS NOT NULL) AS column_role_set,
                   count(*) FILTER (WHERE unit IS NOT NULL) AS unit_set,
                   count(*) FILTER (WHERE normalized_value IS NOT NULL) AS normalized_value_set
            FROM report_agent.metric_cells WHERE report_id = %s AND revision = 1
        """, (report_id,)).fetchone()
        counts = dict(zip(count_names, counts_row, strict=True))
        period = conn.execute(
            "SELECT report_period FROM report_agent.reports WHERE report_id = %s", (report_id,),
        ).fetchone()[0]
        assert period == EXPECTED_PERIODS[alias], (alias, period)
        assert counts["column_role_set"] > 0, (alias, counts)
        assert counts["valid"] == 0 and counts["normalized_value_set"] == 0, (alias, counts)
        assert counts["company_set"] == 0 and counts["exclusions_set"] == 0, (alias, counts)
        if alias in {"RPT-009", "RPT-010"}:
            assert counts["metric_key_set"] > 0, (alias, counts)
            assert counts["scope_set"] > 0, (alias, counts)
            assert counts["unit_set"] > 0, (alias, counts)
        if alias == "RPT-010":
            assert conn.execute("""
                SELECT count(*) FROM report_agent.metric_cells
                WHERE report_id = %s AND data_period = '2025'
                  AND period_type = 'annual' AND column_role = 'other'
                """, (report_id,)).fetchone()[0] > 0
        samples = conn.execute("""
            SELECT page, row_label, column_label, raw_value, display_value,
                   company, segment, scope, excluded_entities, metric_key,
                   report_period, data_period, period_type, column_role, unit,
                   normalized_value::text AS normalized_value, status
            FROM report_agent.metric_cells
            WHERE report_id = %s AND (
                row_label ILIKE '%%매출%%' OR row_label ILIKE '%%영업이익%%'
                OR row_label ILIKE '%%점포수%%' OR row_label ILIKE '%%온라인%%'
            )
            ORDER BY page, table_id, cell_id LIMIT 24
            """, (report_id,)).fetchall()
        observed[alias] = {
            "report_id": report_id,
            "report_period": period,
            "index_result": indexing["result"],
            "counts": counts,
            "samples": [dict(zip(["page", "row_label", "column_label", "raw_value", "display_value",
                                  "company", "segment", "scope", "excluded_entities", "metric_key",
                                  "report_period", "data_period", "period_type", "column_role", "unit",
                                  "normalized_value", "status"], row, strict=True)) for row in samples],
        }

    print("METRIC_CELLS_RESULTS=" + json.dumps(observed, ensure_ascii=False, separators=(",", ":")))
