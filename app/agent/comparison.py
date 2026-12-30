"""Select comparable cells in PostgreSQL and calculate from active server-owned references."""
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP, localcontext
from uuid import NAMESPACE_URL, uuid5

from psycopg.rows import dict_row

from app.agent.question import ReportQuestion, SelectedReport
from app.storage.database import connect_database

LABELS = {
    "revenue": "매출액", "operating_profit": "영업이익", "net_income": "당기순손익",
    "net_income_parent": "지배주주 귀속 순손익", "net_income_noncontrolling": "비지배지분 귀속 순손익",
    "operating_margin": "영업이익률", "online_sales_ratio": "온라인 매출 비중", "store_count": "점포 수",
}
TRANSITIONS = {
    "turnaround_profit": "흑자 전환", "turnaround_loss": "적자 전환", "break_even": "손익분기 도달",
    "loss_narrowed": "손실 축소", "loss_widened": "손실 확대", "loss_unchanged": "손실 동일",
}
SCOPE_LABELS = {"consolidated": "연결 기준", "separate": "별도 기준"}
RATE_ROLES = {"yoy": "yoy_rate", "qoq": "qoq_rate"}
AMOUNT_ROLES = {"current", "prior_year", "prior_quarter", "other"}


@dataclass
class MetricResult:
    status: str
    answer: str
    sources: list[dict] = field(default_factory=list)
    calculations: list[dict] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=lambda: ["compare_reports"])
    scope_choices: list[dict] = field(default_factory=list)


def _cell_id(cell):
    return tuple(cell[k] for k in ("report_id", "revision", "page", "table_id", "cell_id"))


def _table_id(cell):
    return _cell_id(cell)[:-1]


def _source(cell):
    rid, revision, page, table, key = _cell_id(cell)
    return {
        "id": uuid5(NAMESPACE_URL, "/".join(map(str, _cell_id(cell)))).hex,
        "report_id": rid, "revision": revision, "title": cell["title"], "page": page,
        "excerpt": f'{cell["row_label"]} · {cell["column_label"]} · {cell["display_value"]} ({cell["unit"]})',
        "source_refs": {"table_id": table, "cell_id": key}, "corrected": False,
        "pdf_url": f"/api/reports/{rid}/pdf#page={page}",
    }


def _display(cell):
    return f'{cell["display_value"]}{cell["unit"] or ""}' if cell["status"] == "valid" else {
        "not_provided": "미제공", "needs_review": "검토 필요",
    }.get(cell["status"], "검토 필요")


def _identity(cell):
    return tuple(cell[k] for k in ("company", "segment", "scope", "period_type", "unit")) + (
        None if cell["excluded_entities"] is None else tuple(cell["excluded_entities"]),
    )


def _usable(cell):
    n = cell["normalized_value"]
    return (cell["status"] == "valid" and n is not None and n.is_finite()
            and cell["scope"] in {"consolidated", "separate"}
            and cell["unit"] in {"억원", "%", "개"} and cell["excluded_entities"] is not None)


def _rows(conn, plan, report_ids):
    metrics = plan.metric_keys if plan.intent != "calculate" else ["operating_profit", "revenue"]
    periods = [p for p in (plan.target_period, plan.baseline_period) if p]
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT c.*, r.title, r.published_at
            FROM report_agent.metric_cells c
            JOIN report_agent.reports r ON r.report_id=c.report_id AND r.active_revision=c.revision
            WHERE r.state <> 'deleting'
              AND (%(ids)s::text[] IS NULL OR c.report_id=ANY(%(ids)s::text[]))
              AND (%(reports)s::text[] IS NULL OR c.report_period=ANY(%(reports)s::text[]))
              AND (%(issuer)s::text IS NULL OR r.issuer=%(issuer)s)
              AND c.company=COALESCE(%(company)s, r.issuer) AND c.segment IS NOT DISTINCT FROM %(segment)s
              AND (%(scope)s::text IS NULL OR c.scope=%(scope)s)
              AND c.metric_key=ANY(%(metrics)s::text[])
              AND c.data_period=ANY(%(periods)s::text[])
              AND c.period_type=%(kind)s
            ORDER BY r.published_at NULLS LAST, c.report_id, c.page, c.table_id, c.cell_id
            """, dict(ids=report_ids, reports=plan.report_periods or None, issuer=plan.issuer,
                      company=plan.company, segment=plan.segment, scope=plan.scope, metrics=metrics,
                      periods=periods, kind=plan.period_type or (
                          "quarter" if "-Q" in plan.target_period else "annual"
                      ))).fetchall()


def lookup_metric(
    plan: ReportQuestion, report_ids: list[str] | None, selected_reports: list[SelectedReport],
) -> MetricResult:
    """Answer a scalar lookup only from an active, compatible metric cell."""
    calls = ["lookup_metric"]
    periods = set(plan.data_periods)
    if plan.target_period:
        periods.add(plan.target_period)
    if not periods and plan.period_type in {None, "quarter"}:
        periods.update(plan.report_periods or [r.period for r in selected_reports if r.period])
    if not plan.metric_keys:
        return MetricResult("insufficient_evidence", "이 지표를 확인할 수 있는 재무 셀이 없습니다.", tool_calls=[])
    if len(periods) != 1 or len(plan.metric_keys) != 1:
        return MetricResult("needs_clarification", "확인할 지표와 실적 기간을 하나씩 알려 주세요.", tool_calls=[])

    period = next(iter(periods))
    lookup = plan.model_copy(update={"target_period": period, "baseline_period": None})
    with connect_database() as conn:
        amounts = [row for row in _rows(conn, lookup, report_ids) if row["column_role"] in AMOUNT_ROLES]
    if plan.baseline_policy == "first_release":
        amounts = _first_release([row for row in amounts if _current(row)])
    rows = [
        row for row in amounts if _usable(row) or (
            row["status"] == "not_provided" and row["scope"] in SCOPE_LABELS
            and row["excluded_entities"] is not None and row["unit"] is not None
        )
    ]
    if not rows:
        company = f"{plan.company} " if plan.company else ""
        label = LABELS[plan.metric_keys[0]]
        return MetricResult(
            "insufficient_evidence", f"{company}{_period_label(period)} {label}을 확인할 수 있는 재무 셀이 없습니다.",
            tool_calls=calls,
        )

    # Identical values on repeated pages and in matching report columns represent one candidate.
    grouped = {}
    for row in sorted(rows, key=lambda item: (not _current(item), item["page"])):
        key = (_identity(row), row["status"], row["normalized_value"])
        grouped.setdefault(key, row)
    if len(grouped) > 1:
        candidates = list(grouped.values())[:8]
        lines, sources = _describe_candidates(candidates)
        answer = "확인 가능한 값이 여러 개입니다. 사용할 회사, 집계 기준 또는 기준 보고서를 알려 주세요."
        options = [f'{row["company"]} · {text}' for row, text in zip(candidates, lines, strict=True)]
        return MetricResult("needs_clarification", "\n".join([answer, *options]), sources, tool_calls=calls)

    row = next(iter(grouped.values()))
    source = _source(row)
    exclusions = row["excluded_entities"]
    basis = SCOPE_LABELS[row["scope"]] + (", " + ", ".join(exclusions) + " 제외" if exclusions else "")
    segment = f' {row["segment"]}' if row["segment"] else ""
    period = _period_label(row["data_period"]) + (" 누계" if row["period_type"] == "ytd" else "")
    label = LABELS[row["metric_key"]]
    value = ("보고서에 미제공(-)" if row["status"] == "not_provided"
             else f'{row["normalized_value"]:,f}{row["unit"]}')
    answer = f'{row["company"]}{segment} {period} {label}은 {value}입니다. ({basis}) {_cite(source)}'
    return MetricResult("answered", answer, [source], tool_calls=calls)


def _current(cell):
    same = cell["report_period"] == cell["data_period"]
    if cell["period_type"] == "annual":
        same = cell["report_period"] == cell["data_period"] + "-Q4"
    return same and cell["column_role"] == "current"


def _first_release(rows):
    dates = [r["published_at"] for r in rows if r["published_at"]]
    if not dates or any(not r["published_at"] for r in rows):
        return []
    return [r for r in rows if r["published_at"] == min(dates)]


def _pairs(rows, plan):
    amounts = [r for r in rows if r["column_role"] in AMOUNT_ROLES]
    targets = [r for r in amounts if r["data_period"] == plan.target_period]
    if plan.intent == "calculate":
        return [(a, b) for a in targets if a["metric_key"] == "revenue"
                for b in targets if b["metric_key"] == "operating_profit"
                and _table_id(a) == _table_id(b) and a["column_role"] == b["column_role"]
                and a["column_label"] == b["column_label"]]
    baselines = [r for r in amounts if r["data_period"] == plan.baseline_period]
    if plan.baseline_policy == "report":
        documents = {r["report_id"] for r in targets if _current(r)}
        requested = set(plan.report_periods)
        if len(requested) == 1:
            documents = {r["report_id"] for r in targets}
        if len(documents) != 1:
            return []
        targets = [r for r in targets if r["report_id"] in documents]
        required_role = {"yoy": "prior_year", "qoq": "prior_quarter"}.get(plan.comparison_period)
        return [(a, b) for a in baselines for b in targets if _table_id(a) == _table_id(b)
                and (required_role is None or (a["column_role"] == required_role and _current(b)))]
    if plan.baseline_policy == "first_release":
        baselines = _first_release([r for r in baselines if _current(r)])
        targets = _first_release([r for r in targets if _current(r)])
    elif plan.comparison_period == "qoq":
        baselines = [r for r in baselines if _current(r)]
        targets = [r for r in targets if _current(r)]
    elif plan.comparison_period == "yoy":
        targets = [r for r in targets if _current(r)]
        target_tables = {_table_id(r) for r in targets}
        baselines = [r for r in baselines if _current(r) or
                     (r["column_role"] == "prior_year" and _table_id(r) in target_tables)]
    return [(a, b) for a in baselines for b in targets]


def _percentage(value):
    return str(value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


def _arithmetic(a, b, unit, metric, margin=False):
    with localcontext() as ctx:
        ctx.prec = max(40, len(a.as_tuple().digits) + len(b.as_tuple().digits) + 16)
        return _decimal_result(a, b, unit, metric, margin)


def _decimal_result(a, b, unit, metric, margin):
    x, y = format(a, "f"), format(b, "f")
    formulas = []
    computed = dict(delta=None, delta_unit=None, rate=None, rate_unit=None, percentage_point_delta=None)
    transition = omission = None
    if margin:
        if a <= 0:
            omission = "nonpositive_revenue"
        else:
            computed.update(rate=_percentage(b / a * 100), rate_unit="%")
            formulas.append(dict(operation="operating_margin", expression=f"({y}) / ({x}) * 100"))
    else:
        delta = format(b - a, "f")
        formulas.append(dict(operation="delta", expression=f"({y}) - ({x})"))
        if unit == "%":
            computed.update(percentage_point_delta=delta, delta_unit="%p")
        else:
            computed.update(delta=delta, delta_unit=unit)
            if a == 0:
                omission = "zero_baseline"
            elif a < 0:
                omission = "negative_baseline"
            elif b < 0:
                omission = "negative_comparison"
            else:
                computed.update(rate=_percentage((b-a) / a * 100), rate_unit="%")
                formulas.append(dict(operation="rate", expression=f"(({y}) - ({x})) / ({x}) * 100"))
            if metric.startswith("net_income") or metric == "operating_profit":
                if a < 0 and b < 0:
                    transition = "loss_narrowed" if b > a else "loss_widened" if b < a else "loss_unchanged"
                elif a < 0 < b:
                    transition = "turnaround_profit"
                elif a > 0 > b:
                    transition = "turnaround_loss"
                elif a != 0 and b == 0:
                    transition = "break_even"
    return dict(computed=computed, formulae=formulas, transition=transition, omission_reason=omission)


def calculate_metrics(conn, plan, report_ids, pair):
    """Re-read the selected cell identities using the current scope and active revision."""
    rows = {_cell_id(r): r for r in _rows(conn, plan, report_ids)}
    a, b = (rows.get(key) for key in pair)
    margin = plan.intent == "calculate"
    if (not a or not b or not _usable(a) or not _usable(b) or _identity(a) != _identity(b)
            or (margin and (a["metric_key"], b["metric_key"], a["unit"]) !=
                ("revenue", "operating_profit", "억원"))
            or (not margin and a["metric_key"] != b["metric_key"])):
        return None, []
    sources = [_source(a), _source(b)]

    def operand(cell, source):
        return dict(value=format(cell["normalized_value"], "f"), unit=cell["unit"],
                    data_period=cell["data_period"], source_id=source["id"])

    disclosed = None
    if plan.baseline_policy == "report" and plan.comparison_period in RATE_ROLES:
        rate_rows = [r for r in rows.values() if _table_id(r) == _table_id(b)
                     and r["row_label"] == b["row_label"] and r["data_period"] == b["data_period"]
                     and r["column_role"] == RATE_ROLES[plan.comparison_period]
                     and r["status"] == "valid" and r["display_value"]]
        if len(rate_rows) == 1:
            rate = rate_rows[0]
            sources.append(_source(rate))
            disclosed = dict(display_value=rate["display_value"], source_id=sources[-1]["id"])
    metric = "operating_margin" if margin else a["metric_key"]
    result = _arithmetic(a["normalized_value"], b["normalized_value"], a["unit"], metric, margin)
    return dict(metric_key=metric, scope=a["scope"], comparison_period=None if margin else plan.comparison_period,
                baseline_policy=None if margin else plan.baseline_policy,
                baseline=operand(a, sources[0]), comparison=operand(b, sources[1]),
                disclosed_rate=disclosed, deferred_reason=None, **result), sources


def _cite(source):
    return f'[[source:{source["id"]}]]'


def _period_label(period):
    year, _, quarter = period.partition("-Q")
    return f"{year}년 {quarter}분기" if quarter else f"{year}년"


def _describe(calc, sources):
    value = calc["computed"]
    metric = LABELS[calc["metric_key"]]
    basis = SCOPE_LABELS[calc["scope"]]
    if calc["comparison_period"] is None:
        return (f'{basis} {metric} {Decimal(value["rate"]):,f}% (영업이익 ÷ 매출액). ' if value["rate"] is not None
                else f'{basis} {metric} 보류. 매출액이 0 이하입니다. ') + "".join(map(_cite, sources))
    a, b = calc["baseline"], calc["comparison"]
    result = (f'{basis} {metric}은 {_period_label(a["data_period"])} {Decimal(a["value"]):,f}{a["unit"]} {_cite(sources[0])}에서 '
              f'{_period_label(b["data_period"])} {Decimal(b["value"]):,f}{b["unit"]} {_cite(sources[1])}로 변했습니다.')
    delta = value["percentage_point_delta"] if value["delta_unit"] == "%p" else value["delta"]
    result += f' 증감 {Decimal(delta):+,f}{value["delta_unit"]}.'
    if value["rate"] is not None:
        result += f' 재계산 증감률 {Decimal(value["rate"]):,f}%.'
    if calc["transition"]:
        result += f' {TRANSITIONS[calc["transition"]]}.'
    reasons = {
        "zero_baseline": "기준값이 0이어서 증감률을 계산할 수 없습니다.",
        "negative_baseline": "기준값이 음수여서 증감률을 생략했습니다.",
        "negative_comparison": "양수에서 음수로 바뀌어 증감률을 생략했습니다.",
    }
    if calc["transition"] == "turnaround_loss":
        result += " 흑자에서 적자로 전환되어 증감률을 생략했습니다."
    elif calc["omission_reason"] in reasons:
        result += " " + reasons[calc["omission_reason"]]
    if calc["disclosed_rate"]:
        result += f' 원문 공시율 {calc["disclosed_rate"]["display_value"]} {_cite(sources[-1])}.'
    return result


def _describe_candidates(rows):
    sources = [_source(r) for r in rows]
    lines = []
    for row, source in zip(rows, sources):
        scope = {"consolidated": "연결", "separate": "별도"}.get(row["scope"], "범위 미확인")
        excluded = row["excluded_entities"]
        basis = "제외 기준 미확인" if excluded is None else ", ".join(excluded) + " 제외" if excluded else "추가 제외 없음"
        lines.append(f'{row["report_period"]} 보고서 {row["page"]}쪽 {row["column_label"]} 열 '
                     f'{_display(row)} ({scope}, {basis}) {_cite(source)}')
    return lines, sources


def _scope_choices(pairs, groups):
    by_scope = {group[0][2] for group in groups}
    bases = {identity[:2] + identity[3:] for identity, _, _ in groups}
    if len(groups) != 2 or len(bases) != 1 or by_scope != set(SCOPE_LABELS):
        return [], []
    options, sources = [], []
    for scope, label in SCOPE_LABELS.items():
        a, b = max(
            (pair for pair in pairs if pair[0]["scope"] == scope),
            key=lambda pair: sum(_current(cell) for cell in pair),
        )
        evidence = [_source(a), _source(b)]
        options.append({
            "scope": scope, "label": label,
            "preview": " → ".join(
                f'{_period_label(c["data_period"])} {Decimal(c["normalized_value"]):,f}{c["unit"]}'
                for c in (a, b)
            ),
            "source_ids": [source["id"] for source in evidence],
        })
        sources.extend(evidence)
    return options, sources


def _basis_notes(plan, rows, baseline, target, explain_period_basis):
    same_row = [row for row in rows if _table_id(row) == _table_id(target)
                and row["row_label"] == target["row_label"]]
    if plan.baseline_policy == "first_release":
        candidates = [row for row in same_row if row["data_period"] == baseline["data_period"]
                      and row["column_role"] in {"prior_year", "prior_quarter", "other"}
                      and _usable(row) and _identity(row) == _identity(baseline)]
        values = {row["normalized_value"] for row in candidates}
        if len(values) == 1 and baseline["normalized_value"] not in values:
            followup = candidates[0]
            source = _source(followup)
            delta = abs(baseline["normalized_value"] - followup["normalized_value"])
            return (f'후속 보고서의 같은 기간 비교값은 {_display(followup)}이며, '
                    f'최초 발표값과 {delta:,f}{baseline["unit"]} 차이입니다. {_cite(source)}', source)
    if explain_period_basis and plan.comparison_period in {"qoq", "custom"}:
        base, end = baseline["data_period"], target["data_period"]
        if baseline["period_type"] == target["period_type"] == "quarter" and (
            4 * (int(end[:4]) - int(base[:4])) + int(end[-1]) - int(base[-1]) == 1
        ):
            rates = [row for row in same_row if row["column_role"] == "yoy_rate"
                     and row["data_period"] == target["data_period"] and _usable(row)]
            if len(rates) == 1:
                source = _source(rates[0])
                return (f'원문 공시율 {rates[0]["display_value"]}는 전년 동기 대비입니다. {_cite(source)}', source)
    return None


def compare_reports(
    plan: ReportQuestion, report_ids: list[str] | None, *, explain_period_basis: bool = False,
) -> MetricResult:
    """Run deterministic read-only selection and, when unambiguous, calculation."""
    plan = plan.model_copy()
    status, message = plan.resolve()
    if status:
        return MetricResult(status, message, tool_calls=[])
    with connect_database() as conn:
        rows = _rows(conn, plan, report_ids)
        if plan.intent == "reconcile":
            return _reconcile(rows)
        keys = ["operating_margin"] if plan.intent == "calculate" else list(dict.fromkeys(plan.metric_keys))
        answer, sources, calculations = [], [], []
        needs_choice = False
        calls = ["compare_reports"]
        for key in keys:
            candidates = rows if plan.intent == "calculate" else [r for r in rows if r["metric_key"] == key]
            pairs = _pairs(candidates, plan)
            admitted = [(a, b) for a, b in pairs if _usable(a) and _usable(b) and _identity(a) == _identity(b)]
            groups = {(_identity(a), a["normalized_value"], b["normalized_value"]) for a, b in admitted}
            if plan.intent == "compare" and plan.scope is None and len(keys) == 1:
                options, evidence = _scope_choices(admitted, groups)
                if options:
                    return MetricResult(
                        "needs_clarification", "연결 기준과 별도 기준 중 어느 쪽으로 비교할까요?",
                        sources=evidence, scope_choices=options,
                    )
            if len(groups) != 1:
                choices = list({_cell_id(r): r for pair in (admitted or pairs) for r in pair}.values())
                if not choices:
                    choices = [r for r in candidates if r["column_role"] not in {"yoy_rate", "qoq_rate", "unknown"}]
                lines, evidence = _describe_candidates(choices[:12])
                sources.extend(evidence)
                if len(groups) > 1:
                    needs_choice = True
                    answer.append(f'{LABELS[key]} 비교 후보가 여러 개입니다. 사용할 집계 범위나 기준 자료를 지정해 주세요.')
                    amounts = {a["normalized_value"] for a, _ in admitted}
                    if len(amounts) > 1 and len({_identity(a) for a, _ in admitted}) == 1:
                        answer.append(f'기준값 간 최대 차이 {max(amounts)-min(amounts):,f}{admitted[0][0]["unit"]}.')
                else:
                    answer.append(f'{LABELS[key]}에서 같은 기간 유형·집계 기준·단위의 유효 셀 쌍을 확인하지 못했습니다.')
                answer.extend(lines)
                calculations.append(dict(metric_key=key, deferred_reason="ambiguous" if len(groups) > 1 else "no_compatible_pair"))
                continue
            # If sources agree, prefer the current column of each period's own report.
            # A report-bound request only admitted pairs from the designated table.
            a, b = max(admitted, key=lambda pair: sum(_current(cell) for cell in pair))
            calls.append("calculate_metrics")
            calc, evidence = calculate_metrics(conn, plan, report_ids, (_cell_id(a), _cell_id(b)))
            if calc is None:
                answer.append(f'{LABELS[key]}의 활성 원문 셀을 다시 확인하지 못했습니다.')
                calculations.append(dict(metric_key=key, deferred_reason="cell_changed"))
                continue
            answer.append(_describe(calc, evidence))
            calculations.append(calc)
            sources.extend(evidence)
            if note := _basis_notes(plan, candidates, a, b, explain_period_basis):
                answer.append(note[0])
                sources.append(note[1])
        successes = sum(item.get("deferred_reason") is None for item in calculations)
        if successes:
            status = "answered" if successes == len(keys) else "partial"
        else:
            status = "needs_clarification" if needs_choice else "insufficient_evidence"
        return MetricResult(status, "\n".join(answer), sources, calculations, calls)


def _reconcile(rows):
    candidates = [r for r in rows if _usable(r) and r["column_role"] in AMOUNT_ROLES]
    groups = {}
    for row in candidates:
        groups.setdefault((row["metric_key"], _identity(row)), []).append(row)
    lines, sources = _describe_candidates(candidates[:12])
    found = False
    for (metric, identity), group in groups.items():
        if len({row["report_id"] for row in group}) < 2:
            continue
        values = [row["normalized_value"] for row in group]
        found = True
        lines.append(f'{LABELS[metric]}의 출처별 최대 차이는 {max(values)-min(values):,f}{identity[4]}입니다.')
    if not found:
        lines.insert(0, "같은 집계 기준의 수치를 두 편 이상에서 확인하지 못했습니다.")
    return MetricResult("answered" if found else "insufficient_evidence", "\n".join(lines), sources)
