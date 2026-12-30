import re
from collections import defaultdict
from typing import Literal

from pgvector import Vector
from pgvector.psycopg import register_vector
from pydantic import BaseModel, Field
from psycopg.rows import dict_row

from app.documents.embeddings import EMBEDDING_VERSION, EmbeddingUnavailable, embed
from app.storage.database import connect_database

CANDIDATES = 20
RRF_K = 60
SCOPED = """
WITH scoped AS (
    SELECT c.*, r.title, r.issuer, r.report_period,
           EXISTS (SELECT 1 FROM report_agent.chunk_periods tag WHERE tag.chunk_id = c.chunk_id) AS tagged
    FROM report_agent.chunks c
    JOIN report_agent.reports r ON r.report_id = c.report_id AND r.active_revision = c.revision
    WHERE r.state <> 'deleting'
      AND (%(report_ids)s::text[] IS NULL OR r.report_id = ANY(%(report_ids)s::text[]))
      AND (%(report_periods)s::text[] IS NULL OR r.report_period = ANY(%(report_periods)s::text[]))
      AND (%(issuer)s::text IS NULL OR r.issuer = %(issuer)s)
      AND (%(keyword_exact)s::text IS NULL OR r.keywords ? %(keyword_exact)s)
      AND (
          (%(data_periods)s::text[] IS NULL AND %(period_types)s::text[] IS NULL)
          OR (c.kind = 'paragraph' AND NOT EXISTS (
              SELECT 1 FROM report_agent.chunk_periods tag WHERE tag.chunk_id = c.chunk_id
          ))
          OR EXISTS (
              SELECT 1 FROM report_agent.chunk_periods tag
              WHERE tag.chunk_id = c.chunk_id
                AND (%(data_periods)s::text[] IS NULL OR tag.data_period = ANY(%(data_periods)s::text[]))
                AND (%(period_types)s::text[] IS NULL OR tag.period_type = ANY(%(period_types)s::text[]))
          )
      )
)
"""


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    report_ids: list[str] | None = None
    report_periods: list[str] | None = None
    data_periods: list[str] | None = None
    period_types: list[Literal["quarter", "annual", "ytd"]] | None = None
    issuer: str | None = None
    keyword_exact: str | None = None
    limit: int = Field(default=3, ge=1, le=20)


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _keyword_score(terms: set[str], text: str) -> int:
    words = _tokens(text)
    return sum(2 if term in words else int(any(term in word for word in words)) for term in terms)


def _rank(rows: list[dict], semantic_ids: list[str], request: SearchRequest) -> list[tuple[dict, float]]:
    terms = _tokens(request.query)
    scores = [(r["chunk_id"], _keyword_score(terms, r["text"])) for r in rows]
    keyword_ids = [cid for cid, score in sorted(scores, key=lambda s: (-s[1], s[0]))[:CANDIDATES] if score]
    combined = defaultdict(float)
    for ranking in (keyword_ids, semantic_ids):
        for rank, cid in enumerate(ranking, 1):
            combined[cid] += 1 / (RRF_K + rank)

    # Exact metadata matches are useful even when the keyword is absent from body text.
    if request.keyword_exact and not combined:
        for row in rows:
            combined[row["chunk_id"]] = 1 / (RRF_K + 1)
    narrative = any(term in request.query for term in ("요인", "이유", "설명", "배경"))
    numeric = not narrative and (
        bool(request.data_periods or request.period_types)
        or bool(re.search(r"\d|얼마|증감|수치|비교", request.query))
    )
    ranked = []
    for row in rows:
        score = combined.get(row["chunk_id"], 0)
        if score:
            if numeric and row["kind"] == "paragraph" and not row["tagged"]:
                score *= 0.65
            ranked.append((row, score))
    return sorted(ranked, key=lambda pair: (-pair[1], pair[0]["report_id"], pair[0]["page"], pair[0]["chunk_id"]))


def search(request: SearchRequest, *, include_chunks: bool = False) -> dict:
    params = request.model_dump(exclude={"query", "limit"})
    query_vector = None
    if request.report_ids != []:
        try:
            query_vector = Vector(embed([request.query], query=True)[0])
        except EmbeddingUnavailable:
            pass
    with connect_database() as conn:
        if query_vector is not None:
            register_vector(conn)
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(SCOPED + """
                , nearest AS (
                    SELECT chunk_id, row_number() OVER (
                        ORDER BY embedding <=> %(query_vector)s::vector, chunk_id
                    ) AS semantic_rank
                    FROM scoped
                    WHERE %(query_vector)s::vector IS NOT NULL
                      AND embedding IS NOT NULL AND embedding_version = %(embedding_version)s
                    ORDER BY semantic_rank LIMIT %(candidate_limit)s
                )
                SELECT c.chunk_id, c.report_id, c.revision, c.page, c.kind, c.text, c.source_refs, c.tagged,
                       c.title, c.issuer, c.report_period, n.semantic_rank,
                       COALESCE(c.embedding_version = %(embedding_version)s, false) AS current_embedding
                FROM scoped c LEFT JOIN nearest n USING (chunk_id)
                """, {**params, "embedding_version": EMBEDDING_VERSION,
                      "query_vector": query_vector, "candidate_limit": CANDIDATES})
            rows = cursor.fetchall()
    semantic_ids = [
        row["chunk_id"] for row in sorted(
            (row for row in rows if row["semantic_rank"] is not None), key=lambda row: row["semantic_rank"]
        )
    ]

    pages: dict[tuple, dict] = {}
    reports: dict[str, dict] = {}
    chunks: dict[tuple, list[dict]] = {}
    for row, score in _rank(rows, semantic_ids, request):
        report_id, page = row["report_id"], row["page"]
        hit = {
            "report_id": report_id, "page": page, "revision": row["revision"], "score": score,
            "excerpt": row["text"][:800], "source": row["source_refs"], "chunk_id": row["chunk_id"],
            "pdf_url": f"/api/reports/{report_id}/pdf#page={page}",
        }
        key = (report_id, page)
        pages.setdefault(key, hit)
        if include_chunks:
            excerpts = chunks.setdefault(key, [])
            if len(excerpts) < 3:
                excerpts.append(hit)
        reports.setdefault(report_id, {
            "report_id": report_id, "title": row["title"], "issuer": row["issuer"],
            "report_period": row["report_period"], "revision": row["revision"], "score": score,
        })

    return {
        "applied_filters": params,
        "search_mode": "hybrid" if semantic_ids else "keyword",
        "degraded": bool(rows) and (query_vector is None or any(not row["current_embedding"] for row in rows)),
        "reports": list(reports.values())[:request.limit],
        "pages": list(pages.values())[:request.limit],
        **({"chunks": [hit for key in list(pages)[:request.limit] for hit in chunks[key]]}
           if include_chunks else {}),
    }
