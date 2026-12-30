"""Validated intent and deterministic routing for report conversations."""
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.documents.table_recovery import AFFILIATES

Quarter = Annotated[str, Field(pattern=r"^[1-9]\d{3}-Q[1-4]$")]
Period = Annotated[str, Field(pattern=r"^[1-9]\d{3}(-Q[1-4])?$")]
PeriodType = Literal["quarter", "annual", "ytd"]
Metric = Literal[
    "revenue", "operating_profit", "net_income", "net_income_parent",
    "net_income_noncontrolling", "operating_margin", "online_sales_ratio", "store_count",
]

COMPANY_ALIASES = {
    alias.replace(" ", "").casefold(): canonical
    for short, canonical in {**AFFILIATES, "올리브영": "CJ올리브영", "푸드빌": "CJ푸드빌"}.items()
    for alias in (short, canonical)
}


@dataclass(frozen=True)
class SelectedReport:
    issuer: str | None
    period: str | None


class ReportQuestion(BaseModel):
    """Identify a report request and extract only conditions supported by the conversation."""

    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["search_reports", "search_contents", "summarize_report", "lookup_metric", "compare",
                    "calculate", "reconcile", "get_source", "clarify", "unsupported"]
    query: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    issuer: str | None = Field(default=None, max_length=100)
    company: str | None = Field(default=None, max_length=100, description="실적 주체. 회사가 명시됐다면 보고서 발행사와 구분해 입력한다.")
    metric_keys: list[Metric] = Field(default_factory=list, max_length=8, description="질문이 지정한 모든 표준 지표. 비교 시 필수.")
    report_periods: list[Quarter] = Field(default_factory=list, max_length=10)
    data_periods: list[Period] = Field(default_factory=list, max_length=10)
    period_type: PeriodType | None = None
    target_period: Period | None = Field(default=None, description="비교 대상 기간. 예를 들어 2025년 3분기와 직전 분기 비교의 대상은 2025-Q3.")
    baseline_period: Period | None = Field(default=None, description="비교 기준 기간. 명시되지 않은 전 분기나 전년 동기는 Python에서 계산한다.")
    comparison_period: Literal["yoy", "qoq", "custom", "unspecified"] = "unspecified"
    baseline_policy: Literal["report", "first_release", "unspecified"] = "unspecified"
    scope: Literal["consolidated", "separate"] | None = None
    segment: str | None = Field(default=None, max_length=100)
    source_numbers: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list, max_length=10,
        description="get_source 요청에서 사용자가 가리킨 직전 답변의 인용 번호",
    )

    def apply_selected_comparison(
        self, question: str, selected_reports: list[SelectedReport],
    ) -> str | None:
        """Fill comparison conditions from the active selection when the question leaves them open."""
        if self.intent == "clarify" and selected_reports and (
            re.search(r"차이|비교|얼마나\s*(?:늘|줄|달라|변)", question)
            and not re.search(r"이유|원인|요인|왜|배경|공시|출처|근거|요약", question)
            and (self.metric_keys or re.search(r"실적\s*(?:차이|비교)", question))
        ):
            self.intent = "compare"
        # A year-over-year performance question can ask for the change without using "비교".
        if (self.intent == "search_contents" and self.comparison_period in {"yoy", "unspecified"}
                and re.search(r"전년\s*동기\s*대비", question)
                and re.search(r"어땠|어떻게\s*(?:변했|달라졌)", question)
                and not re.search(r"증감률|공시|이유|원인|요인|왜", question)):
            self.intent = "compare"
            self.comparison_period = "yoy"
        if self.intent not in {"compare", "reconcile"}:
            return None
        if self.intent == "compare":
            in_report = re.search(r"(?:(?:이|해당|선택한)\s*보고서|같은\s*(?:보고서|표))\s*기준", question)
            first_release = re.search(r"(?:최초|당시)\s*발표", question)
            if in_report and not first_release:
                self.baseline_policy = "report"
            elif first_release and not in_report:
                self.baseline_policy = "first_release"
            if not self.metric_keys and re.search(r"실적\s*(?:차이|비교)", question):
                self.metric_keys = ["revenue", "operating_profit"]
        if not selected_reports:
            return None

        issuers = {report.issuer for report in selected_reports}
        shared_issuer = next(iter(issuers)) if len(issuers) == 1 else None
        if not self.company and shared_issuer and len(selected_reports) == 2:
            self.company = shared_issuer
        if not self.company and len(selected_reports) == 2:
            return "어느 회사의 실적을 비교할까요?"
        company_totals = (len(selected_reports) == 2 and self.company == shared_issuer and shared_issuer
                          and not self.segment and set(self.metric_keys) <= {"revenue", "operating_profit"})
        if self.scope is None and company_totals and (
            self.intent == "reconcile" or self.baseline_policy == "first_release"
        ):
            self.scope = "consolidated"
        if self.intent == "reconcile":
            if not self.target_period and len(self.data_periods) == 1:
                self.target_period = self.data_periods[0]
            return None

        selected_periods = {
            report.period for report in selected_reports
            if report.period and re.fullmatch(r"[1-9]\d{3}-Q[1-4]", report.period)
        }
        quarters = re.findall(r"(?<!\d)([1-4])\s*분기", question)
        named_year = re.search(r"(?<!\d)\d{4}|(?<!\d)\d{2}\s*년|올해|금년|작년|재작년|지난해|내년|그해", question)
        # A bare quarter is anchored only by a unique matching selected report.
        if (not named_year and len(selected_reports) == len(selected_periods) == len(quarters) == 2
                and self.period_type not in {"annual", "ytd"}):
            by_quarter = {period[-1]: period for period in selected_periods}
            if len(set(quarters)) == 2 and set(quarters) == set(by_quarter):
                inferred = [by_quarter[quarter] for quarter in quarters]
                self.data_periods = sorted(inferred)
                if not re.search(r"발표|공시|비교\s*열|(?:보고서|자료|표)\s*기준|같은\s*(?:표|보고서)", question):
                    self.baseline_policy = "unspecified"
                if company_totals and not re.search(r"연결|별도|개별", question):
                    self.scope = "consolidated"
                if re.search(r"분기\s*에서.*분기\s*(?:으)?로", question):
                    self.baseline_period, self.target_period = inferred
                else:
                    self.baseline_period, self.target_period = self.data_periods

        explicit_periods = set(self.data_periods)
        explicit_periods.update(p for p in (self.target_period, self.baseline_period) if p)
        if len(explicit_periods) > 2:
            return "선택한 기간 중 어느 두 기간을 비교할까요?"
        if self.comparison_period in {"yoy", "qoq"}:
            if len(explicit_periods) == 2:
                if not self.target_period:
                    self.target_period = max(explicit_periods - {self.baseline_period})
                if not self.baseline_period:
                    self.baseline_period = min(explicit_periods - {self.target_period})
            if not self.target_period and not self.baseline_period and len(explicit_periods) == 1:
                self.target_period = next(iter(explicit_periods))
            if (not self.target_period and not explicit_periods and self.period_type not in {"annual", "ytd"}
                    and len(selected_reports) == len(selected_periods) == 2):
                self.target_period = max(selected_periods)
            return None
        if len(explicit_periods) == 2:
            if self.scope is None and company_totals and explicit_periods == selected_periods:
                self.scope = "consolidated"
            self.data_periods = sorted(explicit_periods)
            return None
        if (len(selected_reports) != 2 or len(selected_periods) != 2
                or not explicit_periods <= selected_periods or self.period_type in {"annual", "ytd"}):
            return "어느 두 기간을 비교할까요? 비교할 기간을 알려 주시거나 서로 다른 분기 보고서 두 편을 선택해 주세요."

        earlier, later = sorted(selected_periods)
        if not self.target_period:
            self.target_period = earlier if self.baseline_period == later else later
        if not self.baseline_period:
            self.baseline_period = later if self.target_period == earlier else earlier
        # The company-wide comparison of two selected quarterly reports starts at consolidated figures.
        if self.scope is None and company_totals:
            self.scope = "consolidated"
        self.comparison_period = "custom"
        if self.baseline_period == earlier and self.target_period == later:
            gap = 4 * (int(later[:4]) - int(earlier[:4])) + int(later[-1]) - int(earlier[-1])
            if gap == 1:
                self.comparison_period = "qoq"
            elif gap == 4:
                self.comparison_period = "yoy"
        return None

    def resolve(self) -> tuple[str | None, str | None]:
        """Return a server-owned stop message when inputs are missing or inconsistent."""
        for field in ("issuer", "company"):
            value = getattr(self, field)
            key = re.sub(r"\s+", "", value or "").casefold()
            if field == "company" and key in COMPANY_ALIASES:
                self.company = COMPANY_ALIASES[key]
            elif key in {"cj", "cj그룹", "cj주식회사", "(주)cj"}:
                setattr(self, field, "CJ")
        if self.intent == "clarify":
            return "needs_clarification", "어느 회사의 어떤 지표와 실적 기간을 확인할까요?"
        if self.intent == "unsupported":
            return "insufficient_evidence", "확정 보고서의 검색과 근거 확인을 도와드릴 수 있습니다."
        if self.period_type and any(
            ("-Q" in period) == (self.period_type == "annual")
            for period in [*self.data_periods, self.target_period, self.baseline_period] if period
        ):
            return "needs_clarification", "연간, 분기, 누계 중 어느 기간의 수치를 사용할까요?"
        if self.intent in {"calculate", "reconcile"}:
            if not self.company or not self.target_period or not self.metric_keys:
                return "needs_clarification", "회사, 지표와 대상 기간을 알려 주세요."
            if self.intent == "calculate" and set(self.metric_keys) != {"operating_margin"}:
                return "needs_clarification", "단일 기간에서 계산할 영업이익률과 집계 범위를 확인해 주세요."
        if self.intent != "compare":
            return None, None
        # The model may represent two explicit periods as a filter list.
        # Use chronological order only when it did not specify a direction.
        periods = sorted(set(self.data_periods))
        if self.comparison_period in {"custom", "unspecified"} and len(periods) == 2:
            if not self.target_period and not self.baseline_period:
                self.baseline_period, self.target_period = periods
            elif not self.baseline_period and self.target_period in periods:
                self.baseline_period = next(p for p in periods if p != self.target_period)
            elif not self.target_period and self.baseline_period in periods:
                self.target_period = next(p for p in periods if p != self.baseline_period)
            if {self.baseline_period, self.target_period} == set(periods):
                self.comparison_period = "custom"
        if not self.company or not self.metric_keys or not self.target_period:
            return "needs_clarification", "비교할 회사, 지표와 대상 기간을 알려 주세요."
        if self.baseline_period and ("-Q" in self.baseline_period) != ("-Q" in self.target_period):
            return "needs_clarification", "같은 기간 유형의 수치를 비교할 수 있도록 분기 또는 연간을 지정해 주세요."
        target = self.target_period
        expected = None
        if self.comparison_period == "yoy":
            expected = f"{int(target[:4])-1:04d}{target[4:]}"
        elif self.comparison_period == "qoq":
            if not re.fullmatch(r"\d{4}-Q[1-4]", target) or self.period_type in {"annual", "ytd"}:
                return "needs_clarification", "전 분기 비교에 사용할 단일 분기를 알려 주세요."
            year, quarter = int(target[:4]), int(target[-1])
            expected = f"{year if quarter > 1 else year-1:04d}-Q{quarter-1 if quarter > 1 else 4}"
        if expected:
            if self.baseline_period and self.baseline_period != expected:
                return "needs_clarification", "비교 기준 기간과 전년 동기·전 분기 조건 중 어느 쪽을 적용할까요?"
            self.baseline_period = expected
        if (self.comparison_period == "unspecified" or not self.baseline_period
                or self.baseline_period == target):
            return "needs_clarification", "대상 기간과 비교할 기준 기간을 따로 알려 주세요."
        return None, None
