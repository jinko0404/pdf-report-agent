import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

INDEX_VERSION = "pdf-text-v1"
QUARTER = re.compile(r"(\d{2}|\d{4})\.([1-4])q", re.IGNORECASE)
REVERSED_QUARTER = re.compile(r"([1-4])q(\d{2}|\d{4})", re.IGNORECASE)
REPORT_PERIOD = re.compile(r"(?P<year>\d{4})-Q(?P<quarter>[1-4])", re.IGNORECASE)
STATEMENT_SCOPE = re.compile(r"연결\s*(?:손익계산서|재무제표)|연결\s*실적")
SEPARATE_SCOPE = re.compile(r"별도\s*(?:손익계산서|재무제표)")
UNIT_CONTEXT = re.compile(r"\(\s*단위\s*[:：]\s*([^)]*)\)")


def read_period(header: str | None, report_period: str | None) -> tuple[str, str] | None:
    text = (header or "").strip()
    if quarter := QUARTER.fullmatch(text):
        year, number = quarter.groups()
    elif quarter := REVERSED_QUARTER.fullmatch(text):
        number, year = quarter.groups()
    else:
        if re.fullmatch(r"\d{4}", text) and (report := REPORT_PERIOD.fullmatch(report_period or "")):
            current_year = int(report.group("year"))
            current_quarter = int(report.group("quarter"))
            column_year = int(text)
            if column_year < current_year:
                return text, "annual"
            if column_year == current_year:
                return text, "annual" if current_quarter == 4 else "ytd"
        return None
    return f"{int(year) + (2000 if len(year) == 2 else 0)}-Q{number}", "quarter"


def read_column_role(header: str | None, period: tuple[str, str] | None,
                     report_period: str | None) -> str:
    label = re.sub(r"\s+", "", (header or "")).casefold()
    if re.search(r"(?:yoy|전년(?:동기)?(?:대비)?)", label):
        return "yoy_rate"
    if re.search(r"(?:qoq|전분기(?:대비)?)", label):
        return "qoq_rate"
    if period is None or (report := REPORT_PERIOD.fullmatch(report_period or "")) is None:
        return "unknown"

    data_period, period_type = period
    data_match = REPORT_PERIOD.fullmatch(data_period)
    if data_match is None or period_type != "quarter":
        return "other"
    report_year, report_quarter = int(report.group("year")), int(report.group("quarter"))
    data_year, data_quarter = int(data_match.group("year")), int(data_match.group("quarter"))
    if (data_year, data_quarter) == (report_year, report_quarter):
        return "current"
    if (data_year, data_quarter) == (report_year - 1, report_quarter):
        return "prior_year"
    previous = (report_year - 1, 4) if report_quarter == 1 else (report_year, report_quarter - 1)
    if (data_year, data_quarter) == previous:
        return "prior_quarter"
    return "other"


def read_metric_key(row_label: str | None) -> str | None:
    label = re.sub(r"\s+", "", (row_label or "")).lstrip("*")
    label = re.sub(r"^(?:[IVX]+|\d+)\.", "", label, flags=re.IGNORECASE)
    label = re.sub(r"\([^)]*\)$", "", label)
    if label in {"점포수", "매장수", "점포", "매장"}:
        return "store_count"
    if "온라인" in label and any(word in label for word in ("비중", "비율")):
        return "online_sales_ratio"
    if label in {"영업이익률", "영업이익율"}:
        return "operating_margin"
    if label in {"매출액", "매출"}:
        return "revenue"
    if label in {"영업이익", "영업손익", "영업손실"}:
        return "operating_profit"
    if label in {"당기순이익", "당기순손익", "당기순손실", "순이익", "순손익"}:
        return "net_income"
    return None


def read_unit(page_text: str, metric_key: str | None, display_value: str | None) -> str | None:
    if metric_key == "store_count":
        return "개"
    if metric_key in {"operating_margin", "online_sales_ratio"}:
        return "%"
    if display_value and re.search(r"%p?$", display_value.strip(), re.IGNORECASE):
        return "%"
    contexts = UNIT_CONTEXT.findall(page_text)
    if not contexts:
        return None
    units = {unit.strip() for context in contexts for unit in re.split(r"[,·/]", context) if unit.strip()}
    if metric_key in {"revenue", "operating_profit", "net_income"} and "억원" in units:
        return "억원"
    if len(units) == 1:
        return next(iter(units))
    return None


def read_scope(page_text: str) -> str | None:
    if SEPARATE_SCOPE.search(page_text):
        return "separate"
    if STATEMENT_SCOPE.search(page_text):
        return "consolidated"
    return None


def read_segment(page_text: str) -> str | None:
    heading = " ".join(line.strip() for line in page_text.splitlines()[:4])
    for segment in ("CJ올리브영", "CJ제일제당", "CJ대한통운", "CJ ENM", "CJ CGV"):
        if segment.casefold() in heading.casefold():
            return segment
    return None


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
        page_text = page["text"]
        company = document["metadata"].get("issuer")
        segment = read_segment(page_text)
        scope = read_scope(page_text)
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
                    period = (
                        (cell["data_period"], cell["period_type"])
                        if cell.get("data_period") and cell.get("period_type")
                        else read_period(cell["column_label"], report_period)
                    )
                    column_role = cell.get("column_role") or read_column_role(
                        cell["column_label"], period, report_period,
                    )
                    if period:
                        tags.append(period)
                    raw = cell["display_value"]
                    metric_key = cell.get("metric_key") or read_metric_key(cell["row_label"])
                    unit = cell.get("unit") or read_unit(page_text, metric_key, raw)
                    cell_company = cell.get("company") or company
                    cell_segment = cell.get("segment") or segment
                    cell_scope = cell.get("scope") or scope
                    excluded_entities = cell.get("excluded_entities")
                    if excluded_entities is not None:
                        if isinstance(excluded_entities, list) and all(
                            isinstance(entity, str) for entity in excluded_entities
                        ):
                            excluded_entities = sorted({entity.strip() for entity in excluded_entities if entity.strip()})
                        else:
                            excluded_entities = None
                    if raw is not None:
                        values.append(f'{cell["column_label"] or ""} {raw}'.strip())
                    refs.append(cell["cell_id"])
                    comparison_role = column_role in {"current", "prior_year", "prior_quarter"}
                    comparison_ready = all((
                        cell_company, metric_key, cell_scope, unit, excluded_entities is not None,
                        period is not None, comparison_role, raw is not None,
                    ))
                    status = (
                        "not_provided" if cell["status"] == "not_provided"
                        else "valid" if comparison_ready and cell["status"] == "valid"
                        else "needs_review"
                    )
                    normalized_value = None
                    if status == "valid":
                        number_text = re.sub(r"[%pP,\s]", "", raw).replace("−", "-")
                        try:
                            normalized_value = Decimal(str(cell.get("normalized_value", number_text)))
                        except (InvalidOperation, TypeError, ValueError):
                            status = "needs_review"
                    metrics.append((
                        report_id, revision, number, table["table_id"], cell["cell_id"], cell_company,
                        cell_segment, cell_scope,
                        Jsonb(excluded_entities) if excluded_entities is not None else None,
                        metric_key, report_period, *(period or (None, None)), column_role,
                        cell["row_label"], cell["column_label"], unit, cell["raw_value"], raw,
                        normalized_value, status,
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
