"""Validated intent and deterministic routing for report conversations."""
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Quarter = Annotated[str, Field(pattern=r"^[1-9]\d{3}-Q[1-4]$")]
Period = Annotated[str, Field(pattern=r"^[1-9]\d{3}(-Q[1-4])?$")]
PeriodType = Literal["quarter", "annual", "ytd"]
Metric = Literal[
    "revenue", "operating_profit", "net_income", "net_income_parent",
    "net_income_noncontrolling", "operating_margin", "online_sales_ratio", "store_count",
]


@dataclass(frozen=True)
class SelectedReport:
    issuer: str | None
    period: str | None


class ReportQuestion(BaseModel):
    """Identify a report request and extract only conditions supported by the conversation."""

    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["search_reports", "search_contents", "summarize_report", "compare",
                    "calculate", "reconcile", "get_source", "clarify", "unsupported"]
    query: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    issuer: str | None = Field(default=None, max_length=100)
    company: str | None = Field(default=None, max_length=100, description="실적 주체. 비교 시 필수이며 발행사와 같아도 입력한다.")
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
        if self.intent != "compare":
            return None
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

        explicit_periods = set(self.data_periods)
        explicit_periods.update(p for p in (self.target_period, self.baseline_period) if p)
        if len(explicit_periods) > 2:
            return "선택한 기간 중 어느 두 기간을 비교할까요?"
        selected_periods = {
            report.period for report in selected_reports
            if report.period and re.fullmatch(r"[1-9]\d{3}-Q[1-4]", report.period)
        }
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
        if self.scope is None and not self.segment and shared_issuer and (
            self.company == shared_issuer and set(self.metric_keys) <= {"revenue", "operating_profit"}
        ):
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
            if field == "company" and value and value.strip() == "올리브영":
                self.company = "CJ올리브영"
                continue
            if value and re.sub(r"\s+", "", value).casefold() in {"cj", "cj그룹", "cj주식회사", "(주)cj"}:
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
