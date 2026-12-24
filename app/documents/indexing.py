import re
from collections import defaultdict
from decimal import Decimal
from uuid import uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.documents.metrics import normalized

INDEX_VERSION = "pdf-text-v2"


def build_index(conn: Connection, report_id: str, revision: int, document: dict) -> dict:
    chunks = []
    periods = []
    metrics = []
    report_period = document["metadata"]["report_period"]

    def add_chunk(page: int, kind: str, text: str, refs: dict, tags=()) -> None:
        chunk_id = uuid4().hex
        chunks.append((chunk_id, report_id, revision, page, kind, text, Jsonb(refs), INDEX_VERSION))
        periods.extend((chunk_id, *period) for period in sorted(set(tags)))

    for page in document["pages"]:
        number = page["page"]
        # Preserve paragraph boundaries where the PDF provides blank lines.
        for index, paragraph in enumerate(re.split(r"\n\s*\n", page["text"]), 1):
            if paragraph.strip():
                add_chunk(number, "paragraph", paragraph.strip(), {"page": number, "paragraph": index})
        for table in page["tables"]:
            rows = defaultdict(list)
            for cell in table["cells"]:
                if cell["row"] > 1 and cell["column"] > 1 and "column_role" in cell:
                    rows[cell["row"]].append(cell)
            for row, cells in rows.items():
                values, refs, tags = [], [], []
                for cell in cells:
                    if cell["data_period"]:
                        tags.append((cell["data_period"], cell["period_type"]))
                    raw = cell["display_value"]
                    if raw is not None:
                        values.append(f'{cell["column_label"] or ""} {raw}'.strip())
                    refs.append(cell["cell_id"])
                    exclusions = cell["excluded_entities"]
                    if isinstance(exclusions, list) and all(isinstance(e, str) and e.strip() for e in exclusions):
                        exclusions = sorted({e.strip() for e in exclusions})
                    else:
                        exclusions = None
                    status, value = normalized({**cell, "excluded_entities": exclusions})
                    if value != cell.get("normalized_value"):
                        status, value = "needs_review", None
                    metrics.append((
                        report_id, revision, number, table["table_id"], cell["cell_id"],
                        cell["company"], cell["segment"], cell["scope"],
                        Jsonb(exclusions) if exclusions is not None else None,
                        cell["metric_key"], report_period, cell["data_period"], cell["period_type"],
                        cell["column_role"], cell["row_label"], cell["column_label"], cell["unit"],
                        cell["raw_value"], raw, Decimal(value) if value is not None else None, status,
                    ))
                if values:
                    text = " ".join([cells[0]["row_label"] or "", *values]).strip()
                    add_chunk(number, "table_row", text,
                              {"page": number, "table_id": table["table_id"], "row": row, "cell_ids": refs}, tags)

    with conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO report_agent.chunks
            (chunk_id, report_id, revision, page, kind, text, source_refs, index_version)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """, chunks)
        cursor.executemany("""
            INSERT INTO report_agent.chunk_periods (chunk_id, data_period, period_type) VALUES (%s,%s,%s)
            """, periods)
        cursor.executemany("""
            INSERT INTO report_agent.metric_cells
            (report_id, revision, page, table_id, cell_id, company, segment, scope, excluded_entities,
             metric_key, report_period, data_period, period_type, column_role, row_label, column_label,
             unit, raw_value, display_value, normalized_value, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, metrics)
    return {"chunks": len(chunks), "chunk_periods": len(periods), "metric_cells": len(metrics)}
