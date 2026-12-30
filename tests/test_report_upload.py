import json
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app.main import app

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "CJ_2025_Q3_경영실적.pdf"


class RedactedTestDsn(str):
    def __repr__(self):
        return "<redacted PostgreSQL test DSN>"


@pytest.fixture
def client(monkeypatch, tmp_path, report_test_database_url):
    test_dsn = report_test_database_url
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    monkeypatch.setenv("REPORT_STORAGE_ROOT", str(tmp_path))
    with TestClient(app) as http:
        yield http, tmp_path, RedactedTestDsn(test_dsn)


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


def test_hybrid_search_ranks_sources_respects_empty_scope_and_falls_back(client, monkeypatch):
    import app.documents.search as document_search
    from app.documents.embeddings import EmbeddingUnavailable

    http, _, dsn = client
    accepted = upload(http, SAMPLE.read_bytes() + b"\n\n\n")
    assert accepted.status_code == 202
    report_id = accepted.json()["report_id"]
    report_url = f"/api/reports/{report_id}"
    draft = http.get(report_url, params={"view": "draft"}).json()
    indexed = http.post(report_url + "/confirm", json={
        "base_revision": draft["base_revision"],
        "draft_revision": draft["draft_revision"],
    })
    assert indexed.status_code == 202
    job = http.get(f"/api/jobs/{indexed.json()['job_id']}").json()
    assert job["state"] == "completed", job

    with psycopg.connect(dsn) as db:
        total, vectors, versions = db.execute("""
            SELECT count(*), count(embedding), count(embedding_version)
            FROM report_agent.chunks WHERE report_id=%s AND revision=1
            """, (report_id,)).fetchone()
    assert total > 0
    assert vectors == versions == total

    query = "2025년 3분기 영업이익"
    hybrid = http.post("/api/search", json={
        "query": query, "report_ids": [report_id], "limit": 5,
    })
    assert hybrid.status_code == 200, hybrid.text
    hybrid_body = hybrid.json()
    assert hybrid_body["search_mode"] == "hybrid", hybrid_body
    assert hybrid_body["degraded"] is False
    assert hybrid_body["pages"]
    assert all(page["report_id"] == report_id for page in hybrid_body["pages"])
    assert all(page["source"] and page["pdf_url"].startswith("/api/reports/") for page in hybrid_body["pages"])
    assert len({(page["report_id"], page["page"]) for page in hybrid_body["pages"]}) == len(hybrid_body["pages"])

    empty_scope = http.post("/api/search", json={"query": query, "report_ids": [], "limit": 5})
    assert empty_scope.status_code == 200, empty_scope.text
    assert empty_scope.json()["pages"] == []
    assert empty_scope.json()["reports"] == []

    def unavailable(*args, **kwargs):
        raise EmbeddingUnavailable("test encoder failure")

    monkeypatch.setattr(document_search, "embed", unavailable)
    fallback = http.post("/api/search", json={
        "query": query, "report_ids": [report_id], "limit": 5,
    })
    assert fallback.status_code == 200, fallback.text
    fallback_body = fallback.json()
    assert fallback_body["search_mode"] == "keyword", fallback_body
    assert fallback_body["degraded"] is True
    assert fallback_body["pages"]



def test_delete_report_retries_cleanup_and_allows_reregistration(client, monkeypatch):
    from app.documents import confirmation

    http, storage, dsn = client
    content = SAMPLE.read_bytes() + b"\\n\\n% delete regression\\n"
    accepted = upload(http, content)
    assert accepted.status_code == 202
    rid = accepted.json()["report_id"]
    url = f"/api/reports/{rid}"
    with psycopg.connect(dsn) as db:
        db.execute("UPDATE report_agent.reports SET state='extracting' WHERE report_id=%s", (rid,))
    assert http.delete(url).status_code == 409
    with psycopg.connect(dsn) as db:
        db.execute("UPDATE report_agent.reports SET state='review' WHERE report_id=%s", (rid,))
    indexed = http.post(url + "/confirm", json={"base_revision": None, "draft_revision": 1})
    assert indexed.status_code == 202
    assert http.get(f"/api/jobs/{indexed.json()['job_id']}").json()["state"] == "completed"
    assert http.get(url + "/pdf").status_code == 200
    assert (storage / "reports" / rid / "v1.json").is_file()

    def blocked(*args):
        raise PermissionError("simulated locked PDF")

    with monkeypatch.context() as patch:
        patch.setattr(confirmation, "rmtree", blocked)
        assert http.delete(url).status_code == 503
    assert http.get(url + "/pdf").status_code == 404
    assert all(row["report_id"] != rid for row in http.get("/api/reports").json()["items"])
    assert http.delete(url).status_code == 204
    assert not (storage / "reports" / rid).exists()
    assert http.delete(url).status_code == 404
    with psycopg.connect(dsn) as db:
        for name in ("reports", "report_versions", "metric_cells", "chunks"):
            assert db.execute(
                psycopg.sql.SQL("SELECT 1 FROM report_agent.{} WHERE report_id=%s").format(
                    psycopg.sql.Identifier(name)
                ), (rid,)
            ).fetchone() is None
    assert http.get(f"/api/jobs/{accepted.json()['job_id']}").status_code == 200
    again = upload(http, content)
    assert again.status_code == 202 and again.json()["report_id"] != rid
