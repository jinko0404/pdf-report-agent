import json
import os
import re
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import pdfplumber
from pypdf import PdfReader

from app.documents.metrics import enrich_document

PERIOD = re.compile(r"(?:\d{2,4}\.[1-4]Q|[1-4]Q\d{2,4}|\d{4})", re.IGNORECASE)
NUMBER_OR_DASH = re.compile(r"(?:[+\-−]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?(?:%p?|%P)?|[-–—−])")
DASHES = {"-", "–", "—", "−"}


class NoExtractableText(Exception):
    pass


ENGLISH_EARNINGS_PERIOD = re.compile(
    r"(?<!\w)(?:([1-4])Q\s*('?\d{2}|\d{4})|Q([1-4])\s*('?\d{2}|\d{4}))"
    r"\s+Earnings\s+Review(?![A-Za-z])",
    re.IGNORECASE,
)


def _english_earnings_period(front_pages: list[str]) -> str | None:
    periods = set()
    for text in front_pages:
        for match in ENGLISH_EARNINGS_PERIOD.finditer(text):
            quarter = match[1] or match[3]
            year = (match[2] or match[4]).lstrip("'")
            year = "20" + year if len(year) == 2 else year
            periods.add(f"{year}-Q{quarter}")
    return next(iter(periods)) if len(periods) == 1 else None


def _metadata(cover_text: str, front_pages: list[str] | None = None) -> dict:
    lines = cover_text.splitlines()
    title = next((
        line.strip() for line in lines
        if line.strip() and re.search(r"(\d{4})년\s*([1-4])분기", line)
    ), None)
    title = title or next((line.strip() for line in lines if line.strip()), None)
    quarter = re.search(r"(\d{4})년\s*([1-4])분기", "\n".join(lines))
    publication = re.search(r"(?m)^\s*(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*$", cover_text)
    published_at = None
    if publication:
        try:
            published_at = date(*map(int, publication.groups())).isoformat()
        except ValueError:
            pass
    return {
        "title": title,
        "issuer": None,
        "report_period": (
            f"{quarter[1]}-Q{quarter[2]}" if quarter
            else _english_earnings_period(front_pages or [cover_text])
        ),
        "published_at": published_at,
        "published_precision": "day" if published_at else None,
        "category": None,
        "keywords": [],
    }


def _recover_numeric_cell(page, bounds: tuple) -> str | None:
    words = page.crop(bounds).extract_words()
    if len(words) == 1 and NUMBER_OR_DASH.fullmatch(words[0]["text"]):
        return words[0]["text"]
    return None


def _extract_tables(page, page_number: int) -> list[dict]:
    output = []
    for table_number, table in enumerate(page.find_tables(), 1):
        rows = table.extract()
        if not rows:
            continue
        table_id = f"p{page_number}-t{table_number}"
        headers = rows[0]
        cells = []
        for row_index, values in enumerate(rows):
            row = table.rows[row_index]
            for col_index, raw in enumerate(values):
                bounds = row.cells[col_index]
                display = raw.strip() if raw and raw.strip() else None
                method = "table"
                header = headers[col_index]
                if display is None and row_index and col_index and values[0] and header and (PERIOD.fullmatch(header.strip()) or header.strip().lower() in {"yoy", "qoq"}):
                    header_box = table.rows[0].cells[col_index]
                    if header_box is not None:
                        candidate_bounds = (header_box[0], row.bbox[1], header_box[2], row.bbox[3])
                        display = _recover_numeric_cell(page, candidate_bounds)
                        if display is not None:
                            bounds = candidate_bounds
                            method = "coordinate"
                if display in DASHES:
                    status = "not_provided"
                elif display is None or (
                    row_index and col_index and header and PERIOD.fullmatch(header.strip())
                    and not NUMBER_OR_DASH.fullmatch(display)
                ):
                    status = "needs_review"
                else:
                    status = "valid"
                cell_id = f"r{row_index + 1}c{col_index + 1}"
                cells.append({
                    "page": page_number,
                    "table_id": table_id,
                    "cell_id": cell_id,
                    "row": row_index + 1,
                    "column": col_index + 1,
                    "row_label": values[0],
                    "column_label": header,
                    "raw_value": raw,
                    "display_value": display,
                    "status": status,
                    "source": {"page": page_number, "table_id": table_id, "cell_id": cell_id,
                               "bbox": bounds, "method": method},
                })
        output.append({"table_id": table_id, "bbox": table.bbox, "rows": rows, "cells": cells})
    return output


def extract_document(original: Path, report_id: str) -> dict:
    with original.open("rb") as source:
        reader = PdfReader(source, strict=True)
        texts = [page.extract_text() or "" for page in reader.pages]
    if not any(text.strip() for text in texts):
        raise NoExtractableText
    with pdfplumber.open(original) as pdf:
        pages = [
            {"page": number, "text": text, "tables": _extract_tables(page, number)}
            for number, (page, text) in enumerate(zip(pdf.pages, texts, strict=True), 1)
        ]
    metadata = _metadata(texts[0], texts[:5])
    enrich_document(metadata, pages)
    return {
        "schema_version": 2, "report_id": report_id, "metadata": metadata,
        "page_count": len(pages), "pages": pages, "summary": None,
    }


def save_extraction(original: Path, initial: dict) -> None:
    directory = original.parent
    draft = {**initial, "base_revision": None, "draft_revision": 1}
    with TemporaryDirectory(dir=directory, prefix=".extraction-") as staged:
        staging = Path(staged)
        for name, document in (("initial.json", initial), ("draft.json", draft)):
            (staging / name).write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        # Publish complete files only and never overwrite the first extraction.
        os.link(staging / "initial.json", directory / "initial.json")
        (staging / "draft.json").replace(directory / "draft.json")
