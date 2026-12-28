"""Resolve server-issued citations against the current report JSON."""
import re
from os import environ
from pathlib import Path

from app.documents.confirmation import RevisionConflict
from app.documents.registration import get_report_view

DEFAULT_STORAGE = Path(__file__).resolve().parents[2] / "storage"


def report_view(report_id, kind="active", *, expected_revision=None):
    storage = Path(environ.get("REPORT_STORAGE_ROOT", str(DEFAULT_STORAGE)))
    return get_report_view(report_id, kind, storage, expected_revision=expected_revision)


def original_link(report_id, revision, page, *, kind="active"):
    return f"/api/reports/{report_id}/pdf?revision={revision}&target_kind={kind}#page={page}"


def get_source(source_id, previous_sources, report_ids):
    """Only a citation from this conversation and the current scope can be resolved."""
    ref = next((s for s in previous_sources if s["id"] == source_id), None)
    if ref is None or (report_ids is not None and ref["report_id"] not in report_ids):
        return None
    report = report_view(ref["report_id"], expected_revision=ref["revision"])
    if not report:
        raise RevisionConflict
    page = next((item for item in report["document"]["pages"] if item["page"] == ref["page"]), None)
    if page is None:
        return None
    location = ref["source_refs"]
    excerpt = page["text"]
    details = []
    if "table_id" in location:
        table = next((item for item in page["tables"] if item["table_id"] == location["table_id"]), None)
        if table is None:
            return None
        ids = set(location.get("cell_ids") or [location.get("cell_id")])
        for cell in table["cells"]:
            if cell["cell_id"] in ids:
                details.append({
                    "cell_id": cell["cell_id"], "table_title": table.get("table_title"),
                    **{k: cell.get(k) for k in ("row_label", "column_label", "unit", "raw_value",
                                               "display_value", "status", "data_period")},
                    "bbox": (cell.get("source") or {}).get("bbox"),
                    "corrected": bool(cell.get("corrected") or (cell.get("source") or {}).get("corrected")),
                })
        if not details:
            return None
        excerpt = "\n".join(
            f'{cell["row_label"]} · {cell["column_label"]} · {cell["display_value"] or "값 없음"}'
            + (f' ({cell["unit"]})' if cell["unit"] else "") for cell in details
        )
    elif "paragraph" in location:
        paragraphs = re.split(r"\n\s*\n", excerpt)
        number = location["paragraph"]
        if not 1 <= number <= len(paragraphs):
            return None
        excerpt = paragraphs[number - 1].strip()
    elif ref.get("excerpt"):
        excerpt = ref["excerpt"]
    return {**ref, "title": report["title"], "excerpt": excerpt, "table_cells": details,
            "corrected": ref.get("corrected", False) or any(c["corrected"] for c in details),
            "pdf_url": original_link(ref["report_id"], ref["revision"], ref["page"])}
