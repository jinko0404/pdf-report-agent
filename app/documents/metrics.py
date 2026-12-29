"""Interpret CJ report cells before saving the JSON used to rebuild the index."""
import re
from decimal import Decimal

from app.documents.table_recovery import AFFILIATES, recover_rows

DASHES = {"-", "–", "—", "−"}
AMOUNTS = {"revenue", "operating_profit", "net_income", "net_income_parent", "net_income_noncontrolling"}
RATIOS = {"operating_margin", "online_sales_ratio"}
SEGMENTS = {"식품&식품서비스", "생명공학", "물류&신유통", "엔터테인먼트&미디어", "기타"}
METRICS = {
    "매출액": "revenue", "매출": "revenue",
    "영업이익": "operating_profit", "영업손익": "operating_profit", "영업손실": "operating_profit",
    "순이익": "net_income", "순손익": "net_income", "당기순손익": "net_income",
    "당기순이익": "net_income", "당기순손실": "net_income",
    "영업이익률": "operating_margin", "영업이익율": "operating_margin",
    "온라인비중": "online_sales_ratio", "온라인매출비중": "online_sales_ratio",
    "온라인매출비율": "online_sales_ratio", "점포수": "store_count", "매장수": "store_count",
}
NUMBER = re.compile(r"([+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(%p?)?", re.I)
REPORT = re.compile(r"(\d{4})-Q([1-4])")


def compact(text):
    return re.sub(r"\s+", "", text or "")


def clean_row(text):
    label = re.sub(r"^(?:[IVX]+|\d+)\.", "", compact(text).lstrip("*"))
    return label.removesuffix("(%)") if label != "(%)" else label


def read_period(header, report_period, cumulative=False):
    text = compact(header).upper()
    cumulative = cumulative or text.endswith(("(누적)", "(누계)"))
    text = re.sub(r"\(누[적계]\)$", "", text)
    if match := re.fullmatch(r"(\d{2}|\d{4})\.([1-4])Q", text):
        year, quarter = match.groups()
    elif match := re.fullmatch(r"([1-4])Q(\d{2}|\d{4})", text):
        quarter, year = match.groups()
    elif re.fullmatch(r"\d{4}", text) and REPORT.fullmatch(report_period or ""):
        if text < report_period[:4] or report_period == text + "-Q4":
            return text, "annual"
        if cumulative and text == report_period[:4]:
            return report_period, "ytd"
        return None
    else:
        return None
    return f"{'20' if len(year) == 2 else ''}{year}-Q{quarter}", "ytd" if cumulative else "quarter"


def read_column_role(header, period, report_period):
    label = compact(header).lower()
    if label in {"yoy", "전년동기대비", "전년대비"}:
        return "yoy_rate"
    if label in {"qoq", "전분기대비"}:
        return "qoq_rate"
    if not period or not REPORT.fullmatch(report_period or ""):
        return "unknown"
    year, q = int(report_period[:4]), int(report_period[-1])
    data, kind = period
    if kind == "annual":
        return {str(year): "current", str(year - 1): "prior_year"}.get(data, "other")
    if data == report_period:
        return "current"
    if data == f"{year-1}-Q{q}":
        return "prior_year"
    if kind == "quarter" and data == (f"{year}-Q{q-1}" if q > 1 else f"{year-1}-Q4"):
        return "prior_quarter"
    return "other"


def normalized(cell):
    value = (cell["display_value"] or "").strip()
    if value in DASHES:
        return "not_provided", None
    key, unit = cell["metric_key"], cell["unit"]
    match = NUMBER.fullmatch(value)
    if (not match or cell["status"] != "valid" or not cell["company"]
            or cell["period_type"] not in {"quarter", "annual", "ytd"}
            or cell["scope"] not in {"consolidated", "separate"}
            or cell["excluded_entities"] is None or not cell["data_period"]
            or cell["column_role"] == "unknown" or not key or not unit):
        return "needs_review", None
    suffix = (match[2] or "").lower()
    if suffix != (unit.lower() if unit in {"%", "%p"} else ""):
        return "needs_review", None
    amount = Decimal(match[1].replace(",", "").replace("−", "-"))
    if unit == "개" and (amount < 0 or amount != amount.to_integral_value()):
        return "needs_review", None
    if unit == "억원" and clean_row(cell["row_label"]) in {"영업손실", "당기순손실"}:
        amount = -abs(amount)
    return "valid", format(amount, "f") if amount else "0"


def enrich_document(metadata, pages):
    # A company appearing in the holdings chart alone is not proof of authorship.
    sources = [{"page": p["page"], "text": line} for p in pages for line in p["text"].splitlines()
               if re.fullmatch(r"CJ주식회사(?:주주환원정책)?", compact(line))
               or compact(line).startswith("CJCorporationInvestorRelations")]
    if not metadata.get("issuer") and len({ref["page"] for ref in sources}) >= 2:
        metadata.update(issuer="CJ", issuer_source=sources[:2])
    default_scope = any("연결기준의영업실적" in compact(p["text"]) for p in pages)
    for page in pages:
        recover_rows(page)
        for table in page["tables"]:
            _annotate(metadata, page, table, default_scope)


def _annotate(metadata, page, table, default_scope):
    text = compact(page["text"])
    title = next((line.strip() for line in page["text"].splitlines()[:5]
                  if any(w in compact(line) for w in ("실적", "재무제표", "손익계산서", "재무상태표", "그룹개요"))), "")
    affiliate = re.search(r"(CJ올리브영|CJ푸드빌)\d{4}년", compact(title))
    header = table["rows"][0]
    if header[:2] == ["회사명", "구분"] and not title:
        title = next((line.strip() for line in page["text"].splitlines()
                      if "주요상장사실적요약" in compact(line)), "")
    listed = header[:2] == ["회사명", "구분"]
    cumulative = "누계" in compact(header[0]) or "누적" in compact(header[0])
    scopes = set(re.findall(r"(연결|별도)(?:재무제표|손익계산서|재무상태표|실적)", text))
    scope = None
    if len(scopes) == 1:
        scope = "separate" if "별도" in scopes else "consolidated"
    elif not scopes and default_scope and (listed or "그룹개요" in compact(title)):
        scope = "consolidated"
    money = set(re.findall(r"단위[:：]([가-힣]+원)", text)) == {"억원"}
    table["table_title"] = title
    company = affiliate[1] if affiliate else metadata.get("issuer")
    parent = previous = None
    for row, values in enumerate(table["rows"][1:], 2):
        if listed:
            if values[0]:
                name = compact(values[0]).rstrip("*")
                company = AFFILIATES.get(name)
            label = values[1]
        else:
            label = values[0]
        name = clean_row(label)
        key = METRICS.get(name)
        segment = None
        if name in SEGMENTS and parent in {"revenue", "operating_profit"}:
            key, segment = parent, name
        elif name == "(%)":
            key = "operating_margin" if previous == "operating_profit" else None
        elif parent == "net_income" and name in {"지배기업소유주지분", "지배주주귀속순손익", "비지배지분"}:
            key = "net_income_noncontrolling" if name == "비지배지분" else "net_income_parent"
        else:
            parent = key
        previous = key
        exclusions = None
        note = None
        if metadata.get("issuer") == "CJ" and scope and company and key and title:
            # Use the full stated basis only in recognized financial tables.
            # A restriction on one affiliate must not leak to the other rows.
            if listed and company == "CJ제일제당":
                note = next((line for line in page["text"].splitlines()
                             if "제일제당실적은대한통운제외기준" in compact(line)), None)
                if note and text.count("제외") == 1:
                    exclusions = ["CJ대한통운"]
            elif "제외" not in text or (listed and text.count("제외") == 1
                                      and "제일제당실적은대한통운제외기준" in text):
                exclusions = []
        period = None
        for cell in table["cells"]:
            if cell["row"] != row or cell["column"] <= (2 if listed else 1):
                continue
            h = cell["column_label"]
            header_period = read_period(h, metadata["report_period"], cumulative)
            role = read_column_role(h, header_period, metadata["report_period"])
            if role in {"yoy_rate", "qoq_rate"}:
                unit = "%p" if key in RATIOS else "%"
            else:
                period = header_period
                unit = ("개" if key == "store_count" else "%" if key in RATIOS
                        else "억원" if money and key in AMOUNTS else None)
            if role == "unknown":
                unit = None
            cell.update(company=company, segment=segment, scope=scope, excluded_entities=exclusions,
                        row_label=label, metric_key=key if role != "unknown" else None, unit=unit, column_role=role,
                        data_period=period[0] if period else None, period_type=period[1] if period else None)
            if note:
                cell["source"]["exclusion_note"] = note
            cell["status"], cell["normalized_value"] = normalized(cell)
