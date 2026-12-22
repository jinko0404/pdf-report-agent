import json
import os
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app.main import app

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "CJ_2025_Q3_경영실적.pdf"


@pytest.fixture
def client(monkeypatch, tmp_path):
    test_dsn = os.environ.get("REPORT_TEST_DATABASE_URL")
    if not test_dsn:
        pytest.skip("Set REPORT_TEST_DATABASE_URL to a disposable PostgreSQL database.")
    with psycopg.connect(test_dsn) as db:
        name = db.execute("SELECT current_database()").fetchone()[0]
        assert name.startswith("report_agent_test_"), "Expected a disposable test database."
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    monkeypatch.setenv("REPORT_STORAGE_ROOT", str(tmp_path))
    with TestClient(app) as http:
        yield http, tmp_path, test_dsn


def upload(client, content, name="report.pdf"):
    return client.post("/api/reports", files={"file": (name, content, "application/pdf")})


def row_count(dsn, table):
    with psycopg.connect(dsn) as db:
        query = psycopg.sql.SQL("SELECT count(*) FROM report_agent.{}").format(psycopg.sql.Identifier(table))
        return db.execute(query).fetchone()[0]


def test_rpt009_registration_and_job_lookup(client):
    http, storage, _ = client
    content = SAMPLE.read_bytes()
    accepted = upload(http, content)
    assert accepted.status_code == 202
    body = accepted.json()
    original = storage / "reports" / body["report_id"] / "original.pdf"
    assert original.read_bytes() == content
    job = http.get(f"/api/jobs/{body['job_id']}")
    assert job.status_code == 200
    assert job.json()["state"] == "completed"
    assert job.json()["request_id"] == body["request_id"]
    assert job.json()["result"] == {"report_id": body["report_id"], "state": "review"}
    assert http.get(f"/api/jobs/{body['job_id']}").json() == job.json()
    draft_response = http.get(f"/api/reports/{body['report_id']}", params={"view": "draft"})
    assert draft_response.status_code == 200
    view = draft_response.json()
    assert view["draft_revision"] == 1 and view["base_revision"] is None
    initial = json.loads(original.with_name("initial.json").read_text(encoding="utf-8"))
    draft = json.loads(original.with_name("draft.json").read_text(encoding="utf-8"))
    assert view["document"]["pages"] == draft["pages"] == initial["pages"]
    assert [page["page"] for page in initial["pages"]] == list(range(1, 17))
    assert all(page["text"].strip() for page in initial["pages"])
    store_count = next(
        c for c in view["document"]["cells"]
        if c["page"] == 7 and c["row_label"] == "점포수" and c["column_label"] == "25.3Q"
    )
    assert store_count["raw_value"] is None
    assert store_count["display_value"] == "1,394"
    assert store_count["source"]["method"] == "coordinate"
    assert http.get(f"/api/reports/{body['report_id']}").json()["error"]["code"] == "REPORT_VIEW_NOT_FOUND"


def test_same_bytes_under_another_filename_are_not_registered_twice(client):
    http, storage, dsn = client
    content = SAMPLE.read_bytes() + b"\n"
    first = upload(http, content)
    assert first.status_code == 202
    reports_before = row_count(dsn, "reports")
    jobs_before = row_count(dsn, "jobs")
    duplicate = upload(http, content, "renamed.pdf")
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["report_id"] == first.json()["report_id"]
    assert row_count(dsn, "reports") == reports_before
    assert row_count(dsn, "jobs") == jobs_before
    assert list((storage / "reports").glob("*/original.pdf")) == [
        storage / "reports" / first.json()["report_id"] / "original.pdf"
    ]


def test_damaged_pdf_is_rejected_before_registration(client):
    http, storage, dsn = client
    counts = [row_count(dsn, table) for table in ("reports", "jobs")]
    response = upload(http, b"%PDF-1.7\ntruncated file\n")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_PDF"
    assert response.json()["request_id"]
    assert [row_count(dsn, table) for table in ("reports", "jobs")] == counts
    assert not list((storage / "reports").iterdir())


def test_textless_pdf_has_a_failed_job_and_unknown_job_is_404(client):
    from io import BytesIO

    http, _, _ = client
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    stream = BytesIO()
    writer.write(stream)
    accepted = upload(http, stream.getvalue())
    assert accepted.status_code == 202
    job = http.get(f"/api/jobs/{accepted.json()['job_id']}")
    assert job.status_code == 200
    assert job.json()["state"] == "failed"
    assert job.json()["result"] is None
    assert job.json()["error"]["code"] == "NO_EXTRACTABLE_TEXT"
    assert http.get("/api/jobs/missing").status_code == 404


def test_confirmation_indexes_draft_and_serves_pdf(client):
    http, storage, dsn = client
    content = SAMPLE.read_bytes() + b"\n\n"
    uploaded = upload(http, content)
    assert uploaded.status_code == 202
    report_id = uploaded.json()["report_id"]
    url = f"/api/reports/{report_id}"
    draft = http.get(url, params={"view": "draft"}).json()
    tokens = {"base_revision": draft["base_revision"], "draft_revision": draft["draft_revision"]}
    assert http.post(url + "/confirm", json={**tokens, "draft_revision": 2}).status_code == 409
    accepted = http.post(url + "/confirm", json=tokens)
    assert accepted.status_code == 202
    job = http.get(f"/api/jobs/{accepted.json()['job_id']}").json()
    assert job["state"] == "completed"
    assert job["result"]["chunks"] > 0 and job["result"]["chunk_periods"] > 0
    confirmed = http.get(url).json()
    assert confirmed["active_revision"] == 1 and confirmed["document"]["page_count"] == 16
    assert http.get(url, params={"view": "draft"}).status_code == 404
    assert (storage / "reports" / report_id / "v1.json").is_file()
    pdf = http.get(url + "/pdf")
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content == content
    assert http.get(url + "/pdf", headers={"Range": "bytes=0-7"}).status_code == 206
    with psycopg.connect(dsn) as db:
        assert db.execute(
            "SELECT count(*) FROM report_agent.chunks WHERE report_id=%s AND revision=1",
            (report_id,),
        ).fetchone() == (job["result"]["chunks"],)
