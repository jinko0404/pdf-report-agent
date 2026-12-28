"""Browser smoke test against the configured DB and GPT Luna, without committed test data."""
import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn

from app.agent import comparison, sessions as session_store, summary
from app.api import sessions
from app.documents import confirmation, registration, search
from app.main import app
from app.storage.database import connect_database

DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture
def browser_server(monkeypatch, tmp_path):
    if os.environ.get("RUN_REPORT_BROWSER_TEST") != "1":
        pytest.skip("Set RUN_REPORT_BROWSER_TEST=1 for live PostgreSQL, GPT Luna and browser testing.")
    from playwright.sync_api import sync_playwright

    storage = tmp_path / "storage"
    monkeypatch.setenv("REPORT_STORAGE_ROOT", str(storage))
    lock = threading.RLock()
    ids = []
    with connect_database() as db, db.transaction(force_rollback=True):
        @contextmanager
        def savepoint():
            with lock, db.transaction():
                yield db

        for module in (comparison, confirmation, registration, search, sessions, summary):
            monkeypatch.setattr(module, "connect_database", savepoint)
        old_sessions = set(session_store._sessions)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", access_log=False))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                for _ in range(150):
                    if server.started:
                        break
                    time.sleep(0.02)
                assert server.started
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(executable_path=os.environ.get("REPORT_BROWSER_PATH"))
                    try:
                        yield browser, f"http://127.0.0.1:{port}", ids, db
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=15)
                assert not thread.is_alive()
                with session_store._sessions_lock:
                    for key in session_store._sessions.keys() - old_sessions:
                        session_store._sessions.pop(key)
        chunk_ids = [r[0] for r in db.execute(
            "SELECT chunk_id FROM report_agent.chunks WHERE report_id = ANY(%s)", (ids,),
        )]
    with connect_database() as verify:
        for name in ("reports", "jobs", "report_versions", "metric_cells", "chunks"):
            assert not verify.execute(
                f"SELECT 1 FROM report_agent.{name} WHERE report_id = ANY(%s)", (ids,),
            ).fetchone()
        assert not verify.execute(
            "SELECT 1 FROM report_agent.chunk_periods WHERE chunk_id = ANY(%s)", (chunk_ids,),
        ).fetchone()
    # pytest owns tmp_path; remove only the fixture's report storage and verify it is gone.
    from shutil import rmtree

    if storage.exists():
        rmtree(storage)
    assert not storage.exists()
    print("Rollback verified", len(ids), "reports and", len(chunk_ids), "chunks")


def test_report_workspace_browser(browser_server):
    from playwright.sync_api import expect

    browser, url, ids, db = browser_server
    page = browser.new_page(viewport={"width": 1400, "height": 1050})
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    expect(page.get_by_role("heading", name="보고서 분석", exact=True)).to_be_visible()
    for q in (3, 4):
        original = DATA / f"CJ_2025_Q{q}_경영실적.pdf"
        # A unique PDF comment after EOF preserves the actual report and avoids touching an existing upload.
        page.locator("#pdf-file").set_input_files({
            "name": original.name, "mimeType": "application/pdf",
            "buffer": original.read_bytes() + b"\n% " + uuid4().hex.encode() + b"\n",
        })
        with page.expect_response(lambda r: r.url.endswith("/api/reports") and r.request.method == "POST") as uploaded:
            page.get_by_role("button", name="업로드", exact=True).click()
        assert uploaded.value.status == 202
        rid = uploaded.value.json()["report_id"]
        ids.append(rid)
        expect(page.locator("#review-meta")).to_contain_text("PDF 16쪽", timeout=30000)
        expect(page.get_by_role("heading", name="추출 검토")).to_be_visible()
        page.get_by_role("button", name="확정 및 색인").click()
        expect(page.locator("#upload-status")).to_contain_text("색인 완료", timeout=45000)
        expect(page.get_by_role("checkbox", name=f"2025년 {q}분기 경영실적")).to_be_checked()
        assert db.execute("SELECT active_revision FROM report_agent.reports WHERE report_id=%s", (rid,)).fetchone() == (1,)
        print(f"RPT 2025-Q{q}: upload, draft review, confirmation, revision 1")

    page.get_by_role("button", name="검색", exact=True).click()
    page.get_by_role("searchbox", name="보고서 검색어").fill("CJ 연결 영업이익 2025년")
    page.get_by_role("button", name="검색 실행").click()
    expect(page.locator("#search-results summary").first).to_be_visible(timeout=30000)
    expect(page.locator("#search-status")).to_contain_text("의미 검색")
    print("Hybrid search result cards visible")

    page.get_by_role("button", name="대화", exact=True).click()
    page.get_by_role("checkbox", name="2025년 3분기 경영실적").uncheck()
    page.get_by_role("button", name="선택 보고서 요약").click()
    answers = page.locator("#chat-log .message:not(.user)")
    expect(answers).to_have_count(1, timeout=130000)
    expect(answers.last).to_contain_text("요약 범위 16/16쪽 · v1")
    expect(answers.last).to_contain_text("7,123")
    answers.last.get_by_role("button", name="출처 2 보기", exact=True).first.click()
    answers.last.get_by_role("button", name="대화에서 원문 확인").click()
    expect(answers).to_have_count(2, timeout=60000)
    expect(answers.last).to_contain_text("13쪽")
    expect(answers.last).to_contain_text("7,123")
    answers.last.get_by_role("button", name="출처 1 보기", exact=True).click()
    expect(answers.last.get_by_role("cell", name="25.4Q")).to_be_visible()
    link = answers.last.get_by_role("link", name="원문 PDF 열기")
    href = link.get_attribute("href")
    assert href == f"/api/reports/{ids[1]}/pdf?revision=1#page=13"
    with page.context.expect_event(
        "response", predicate=lambda r: "/pdf?revision=1" in r.url and r.status == 200,
    ) as downloaded:
        link.click()
    assert downloaded.value.headers["content-type"] == "application/pdf"
    print("Synchronous summary: 16/16; follow-up: 13p, 25.4Q, version 1; PDF navigation: 200")

    page.get_by_role("checkbox", name="2025년 3분기 경영실적").check()
    page.get_by_role("button", name="선택 보고서 비교").click()
    expect(answers).to_have_count(3, timeout=60000)
    expect(answers.last).to_contain_text("466")
    expect(answers.last).to_contain_text("7.00%")
    answers.last.get_by_text("계산 근거", exact=True).first.click()
    expect(answers.last.get_by_text("(118,709) - (114,285)", exact=True)).to_be_visible()
    print("Two-report comparison: +466 at 7.00%, revenue formula visible")

    filtered = page.request.get(url + "/api/reports?report_periods=2025-Q4&state=ready&sort=published_at_desc")
    assert filtered.ok and ids[1] in {r["report_id"] for r in filtered.json()["items"]}
    assert all(r["report_period"] == "2025-Q4" and r["state"] == "ready" for r in filtered.json()["items"])
    page.reload()
    expect(page.get_by_role("checkbox", name="2025년 3분기 경영실적")).to_be_visible()
    expect(page.get_by_role("checkbox", name="2025년 4분기 경영실적")).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not errors
    print("Reports survive reload; mobile width 390px has no page overflow or JS errors")



def test_browser_net_income_scope_choice(browser_server):
    from playwright.sync_api import expect

    browser, url, ids, _ = browser_server
    page = browser.new_page(viewport={"width": 1280, "height": 960})
    page.set_default_timeout(15000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    original = DATA / "CJ_2024_Q4_경영실적.pdf"
    page.locator("#pdf-file").set_input_files({
        "name": original.name, "mimeType": "application/pdf",
        "buffer": original.read_bytes() + b"\\n% " + uuid4().hex.encode() + b"\\n",
    })
    with page.expect_response(lambda r: r.url.endswith("/api/reports") and r.request.method == "POST") as uploaded:
        page.get_by_role("button", name="업로드", exact=True).click()
    assert uploaded.value.status == 202
    ids.append(uploaded.value.json()["report_id"])
    expect(page.locator("#review-meta")).to_contain_text("PDF", timeout=30000)
    page.get_by_role("button", name="확정 및 색인").click()
    expect(page.locator("#upload-status")).to_contain_text("색인 완료", timeout=45000)
    expect(page.locator("#reports input[type=checkbox]:checked")).to_have_count(1)
    expect(page.locator("#reports input[type=checkbox]:checked")).to_have_accessible_name("2024년 4분기 경영실적")

    answers = page.locator("#chat-log .message:not(.user)")
    question = "CJ 2024년 4분기 당기순이익이 적자로 바뀌었다는데, 전년이랑 비교하면 어때?"
    for index, basis, expected_values in (
        (1, "연결 기준", ("1,213", "-129", "-1,342")),
        (3, "별도 기준", ("89", "137", "+48")),
    ):
        page.locator("#question").fill(question)
        page.get_by_role("button", name="질문 보내기").click()
        expect(answers).to_have_count(index, timeout=60000)
        prompt = answers.nth(index - 1)
        expect(prompt).to_contain_text("연결 기준과 별도 기준 중 어느 쪽")
        expect(prompt.locator(".scope-choice")).to_have_count(2)
        expect(prompt.locator(".scope-choice").first).to_contain_text("1,213")
        expect(prompt.locator(".scope-choice").last).to_contain_text("137")
        expect(prompt.locator(":scope > .source-card")).to_have_count(0)
        expect(prompt.get_by_role("link", name="원문 PDF 열기")).to_have_count(0)
        candidate = prompt.locator(".scope-choice").filter(has=page.get_by_role("button", name=basis, exact=True))
        candidate.get_by_text("후보 원문", exact=True).click()
        candidate.locator(".source-card summary").first.click()
        expect(candidate.get_by_role("link", name="원문 PDF 열기").first).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith("/messages") and r.request.method == "POST") as selection:
            prompt.get_by_role("button", name=basis, exact=True).click()
        payload = selection.value.request.post_data_json
        assert payload["comparison_choice"]["scope"] == ("consolidated" if index == 1 else "separate")
        result = selection.value.json()
        assert result["status"] == "answered", result
        expect(answers).to_have_count(index + 1)
        final = answers.nth(index)
        for text in (basis, "2023년 4분기", "2024년 4분기", *expected_values):
            expect(final).to_contain_text(text)
        expect(final.locator(":scope > .source-card")).to_have_count(2)
        page_number = 13 if index == 1 else 15
        assert {source["page"] for source in result["sources"]} == {page_number}
        if index == 1:
            expect(final).to_contain_text("흑자에서 적자로 전환되어 증감률을 생략했습니다.")
            assert result["calculations"][0]["omission_reason"] == "negative_comparison"
            assert result["calculations"][0]["computed"]["rate"] is None
        else:
            expect(final).to_contain_text("53.93%")
        final.get_by_role("button", name="출처 1 보기", exact=True).click()
        href = final.get_by_role("link", name="원문 PDF 열기").get_attribute("href")
        assert href.endswith(f"?revision=1#page={page_number}")
        assert page.request.get(url + href.split("#")[0]).ok
        print(basis, result["answer"], f"원문 {page_number}쪽·버전 1")
    assert not errors
