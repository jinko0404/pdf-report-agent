import json

from pydantic import BaseModel, Field

from app.agent.question import ReportQuestion
from app.documents.search import SearchRequest, search


class SearchContentsInput(BaseModel):
    question: str = Field(min_length=1, max_length=1000, description="질문에 답하는 데 필요한 보고서 내용")


def make_search_contents_tool(report_ids: list[str] | None, plan: ReportQuestion):
    from langchain.tools import tool

    fixed_scope = list(report_ids) if report_ids is not None else None

    @tool(plan.intent, args_schema=SearchContentsInput)
    def search_contents(question: str) -> str:
        """현재 세션에서 허용된 확정 보고서의 본문과 표를 검색한다. 수치나 사실 답변 전 호출한다."""
        result = search(SearchRequest(
            query=question, report_ids=fixed_scope, limit=5,
            report_periods=plan.report_periods or None,
            data_periods=plan.data_periods or None,
            period_types=[plan.period_type] if plan.period_type and plan.data_periods else None,
            issuer=plan.issuer,
        ), include_chunks=plan.intent == "search_contents")
        reports = {report["report_id"]: report for report in result["reports"]}
        sources = []
        seen = set()
        for page in result.get("chunks", result["pages"]):
            if plan.intent == "search_reports" and page["report_id"] in seen:
                continue
            seen.add(page["report_id"])
            report = reports.get(page["report_id"], {})
            sources.append({
                "source_id": page["chunk_id"],
                "report_id": page["report_id"],
                "revision": page["revision"],
                "title": report.get("title"),
                "report_period": report.get("report_period"),
                "page": page["page"],
                "excerpt": page["excerpt"],
                "source_refs": page["source"],
                "pdf_url": page["pdf_url"],
            })
        return json.dumps({
            "search_mode": result["search_mode"],
            "degraded": result["degraded"],
            "sources": sources,
        }, ensure_ascii=False)

    return search_contents
