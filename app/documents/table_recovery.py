"""Recover missing labels only when the text and grid agree on the period values."""
import re

HEADER = re.compile(r"(?:\d{4}|\d{2}\.[1-4]Q(?:\(누적\))?)", re.I)
VALUE = re.compile(r"[+−-]?[\d,]+(?:\.\d+)?(?:%p?)?|[-−–—]|흑자전환|적자전환|적자지속", re.I)


def _blocks(text):
    lines = text.splitlines()
    for number, line in enumerate(lines):
        labels = re.sub(r"^구\s*분\s+", "", line.strip()).split()
        if len(labels) < 2:
            continue
        if labels[-1].lower() == "yoy":
            labels.pop()
        if len(labels) < 2 or not all(HEADER.fullmatch(h) for h in labels):
            continue
        rows = []
        for index in range(number + 1, len(lines)):
            tokens = lines[index].split()
            split = next((i for i, word in enumerate(tokens) if VALUE.fullmatch(word)), len(tokens))
            values = tokens[split:]
            if not split or len(values) < len(labels) or not all(VALUE.fullmatch(v) for v in values):
                break
            rows.append((index + 1, " ".join(tokens[:split]), values))
        if rows:
            yield labels, rows


def recover_rows(page):
    blocks = list(_blocks(page["text"]))
    for table in page["tables"]:
        header, *rows = table["rows"]
        if not rows or len(header) < 2:
            continue
        # Some grids start at the first numeric column, others have a blank stub.
        offset = 0 if HEADER.fullmatch(header[0] or "") else 1
        if offset and any(row[0] for row in rows):
            continue
        labels = header[offset:]
        if labels and (labels[-1] or "").lower() == "yoy":
            labels = labels[:-1]
        if len(labels) < 2:
            continue
        columns = [[v for row in rows for v in (row[col] or "").splitlines()]
                   for col in range(offset, offset + len(labels))]
        matches = [block for heads, block in blocks if heads == labels and
                   all(col == [vals[i] for _, _, vals in block] for i, col in enumerate(columns))]
        if len(matches) == 1:
            _replace(table, page["page"], ["구분", *header[offset:]], matches[0])

    # No ruling lines around the store table in older presentations.
    stores = [(labels, rows) for labels, rows in blocks if rows[0][1] == "점포수"
              and all(len(values) == len(labels) for _, _, values in rows)]
    if len(stores) == 1 and not any(c["row_label"] == "점포수" for t in page["tables"] for c in t["cells"]):
        labels, rows = stores[0]
        table = {"table_id": f"p{page['page']}-stores", "bbox": None, "rows": [], "cells": []}
        _replace(table, page["page"], ["구분", *labels], rows)
        page["tables"].append(table)


def _replace(table, page, header, block):
    table["original_rows"] = table["rows"]
    table["original_cells"] = table["cells"]
    table["rows"] = [header]
    table["cells"] = []
    for row, (line, label, values) in enumerate(block, 2):
        data = [label, *values[:len(header) - 1]]
        data.extend([None] * (len(header) - len(data)))
        table["rows"].append(data)
        for col, value in enumerate(data, 1):
            ref = {"page": page, "table_id": table["table_id"], "cell_id": f"r{row}c{col}"}
            table["cells"].append({
                **ref, "row": row, "column": col, "row_label": label, "column_label": header[col - 1],
                "raw_value": value, "display_value": value, "status": "valid" if value else "needs_review",
                "source": {**ref, "method": "text_row", "line": line, "bbox": table["bbox"]},
            })
