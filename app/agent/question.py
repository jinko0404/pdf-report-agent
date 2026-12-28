"""Validated intent and deterministic routing for report conversations."""
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Quarter = Annotated[str, Field(pattern=r"^[1-9]\d{3}-Q[1-4]$")]
Period = Annotated[str, Field(pattern=r"^[1-9]\d{3}(-Q[1-4])?$")]
PeriodType = Literal["quarter", "annual", "ytd"]
Metric = Literal[
    "revenue", "operating_profit", "net_income", "net_income_parent",
    "net_income_noncontrolling", "operating_margin", "online_sales_ratio", "store_count",
]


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
