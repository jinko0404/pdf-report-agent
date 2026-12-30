from uuid import uuid4

import psycopg
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.reports import api_error
from app.documents.search import SearchRequest, search

router = APIRouter(prefix="/api")


@router.post("/search", response_model=None)
def search_reports(body: SearchRequest) -> dict | JSONResponse:
    request_id = uuid4().hex
    try:
        return {"request_id": request_id, **search(body)}
    except psycopg.Error:
        return api_error(503, request_id, "STORAGE_UNAVAILABLE", "search", "검색 저장소를 사용할 수 없습니다.")
