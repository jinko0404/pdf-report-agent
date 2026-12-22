import re
from collections import defaultdict
from uuid import uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

INDEX_VERSION = "pdf-text-v1"
QUARTER = re.compile(r"(\d{2}|\d{4})\.([1-4])q", re.IGNORECASE)
REVERSED_QUARTER = re.compile(r"([1-4])q(\d{2}|\d{4})", re.IGNORECASE)


def read_period(header: str | None, report_period: str | None) -> tuple[str, str] | None:
    text = (header or "").strip()
    if quarter := QUARTER.fullmatch(text):
        year, number = quarter.groups()
    elif quarter := REVERSED_QUARTER.fullmatch(text):
        number, year = quarter.groups()
    else:
        # A bare year in the current year may be YTD. Leave it untagged.
        if re.fullmatch(r"\d{4}", text) and report_period and int(text) < int(report_period[:4]):
            return text, "annual"
        return None
    return f"{int(year) + (2000 if len(year) == 2 else 0)}-Q{number}", "quarter"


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
                if cell["row"] > 1 and cell["column"] > 1:
                    rows[cell["row"]].append(cell)
            for row, cells in rows.items():
                values, refs, tags = [], [], []
                for cell in cells:
                    period = read_period(cell["column_label"], report_period)
                    if period:
                        tags.append(period)
                    raw = cell["display_value"]
                    if raw is not None:
                        values.append(f'{cell["column_label"] or ""} {raw}'.strip())
                    refs.append(cell["cell_id"])
                    # Until unit and scope are confirmed, keep source values available for review.
                    status = "not_provided" if cell["status"] == "not_provided" else "needs_review"
                    metrics.append((
                        report_id, revision, number, table["table_id"], cell["cell_id"], report_period,
                        *(period or (None, None)), cell["row_label"], cell["column_label"], cell["raw_value"], raw, status,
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
            (report_id, revision, page, table_id, cell_id, report_period, data_period, period_type,
             row_label, column_label, raw_value, display_value, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, metrics)
    return {"chunks": len(chunks), "chunk_periods": len(periods), "metric_cells": len(metrics)}
