"""Recover missing labels only when the text and grid agree on the period values."""
import re

HEADER = re.compile(r"(?:\d{4}|\d{2}\.[1-4]Q(?:\(누적\))?)", re.I)
AFFILIATES = {"제일제당": "CJ제일제당", "대한통운": "CJ대한통운", "ENM": "CJ ENM",
              "CGV": "CJ CGV", "프레시웨이": "CJ프레시웨이"}
AFFILIATE_HEADER = re.compile(r"회사명\s+구분\s+(\d{2}\.[1-4]Q)\s+(\d{2}\.[1-4]Q)\s+YoY\s+주요\s*내용", re.I)
AFFILIATE_AMOUNT = re.compile(r"[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)|[-−–—]")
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
    if not page["tables"]:
        _recover_affiliates(page)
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


def _recover_affiliates(page):
    """Read complete company blocks from a highlights table without a detectable grid."""
    lines = page["text"].splitlines()
    headers = [(i, match) for i, line in enumerate(lines)
               if (match := AFFILIATE_HEADER.fullmatch(line.strip()))]
    if len(headers) != 1 or not re.search(r"주요\s+상장사\s+실적\s+요약", page["text"]):
        return
    start, header = headers[0]
    block = []
    seen = set()
    index = start + 1
    while index + 2 < len(lines):
        name = lines[index].strip()
        company = name.rstrip("*")
        if company not in AFFILIATES or company in seen:
            break
        entries = []
        for offset, metric in enumerate(("매출", "영업이익"), 1):
            tokens = lines[index + offset].split(maxsplit=4)
            if (len(tokens) < 4 or tokens[0] != metric
                    or not all(AFFILIATE_AMOUNT.fullmatch(value) for value in tokens[1:3])
                    or not VALUE.fullmatch(tokens[3])):
                return
            entries.append((index + offset + 1, [name if offset == 1 else None, metric], tokens[1:4]))
        block.extend(entries)
        seen.add(company)
        index += 3
    if len(seen) < 2 or (index < len(lines) and not lines[index].lstrip().startswith(("*", "(단위"))):
        return
    table = {"table_id": f"p{page['page']}-affiliates", "bbox": None, "rows": [], "cells": []}
    _replace(table, page["page"], ["회사명", "구분", *header.groups(), "YoY"], block)
    page["tables"].append(table)


def _replace(table, page, header, block):
    table["original_rows"] = table["rows"]
    table["original_cells"] = table["cells"]
    table["rows"] = [header]
    table["cells"] = []
    for row, (line, label, values) in enumerate(block, 2):
        stub = label if isinstance(label, list) else [label]
        data = [*stub, *values[:len(header) - len(stub)]]
        data.extend([None] * (len(header) - len(data)))
        table["rows"].append(data)
        for col, value in enumerate(data, 1):
            ref = {"page": page, "table_id": table["table_id"], "cell_id": f"r{row}c{col}"}
            table["cells"].append({
                **ref, "row": row, "column": col, "row_label": stub[-1], "column_label": header[col - 1],
                "raw_value": value, "display_value": value, "status": "valid" if value else "needs_review",
                "source": {**ref, "method": "text_row", "line": line, "bbox": table["bbox"]},
            })
