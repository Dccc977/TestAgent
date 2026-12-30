"""测试用例与代码变更分析的数据模型。"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TestCase(StrictModel):
    """测试用例数据模型"""

    case_id: NonBlank     # 唯一编号, 如 "TC-LOGIN-001"
    module: NonBlank     # 模块名
    title: NonBlank      # 标题
    precondition: NonBlank  # 前置条件
    steps: list[NonBlank] = Field(min_length=1)
    expected: NonBlank   # 预期结果
    priority: Literal["P0", "P1", "P2"]
    smoke: bool          # 是否纳入研发冒烟；P0 与研发冒烟保持一致
    type: Literal["功能", "接口", "异常", "边界", "性能", "安全"]
    related_req: str = "" # 关联需求（可选）
    related_code: list[NonBlank] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_smoke_priority(self) -> "TestCase":
        if self.smoke != (self.priority == "P0"):
            raise ValueError("P0 用例必须设置 smoke=true 并纳入研发冒烟，非 P0 用例必须设置 smoke=false")
        if self.type == "性能" and self.priority != "P2":
            raise ValueError("性能与极端场景必须使用 P2，对应平台 L2")
        return self


def validate_unique_cases(cases: list[TestCase]) -> list[TestCase]:
    ids: set[str] = set()
    scenarios: set[tuple] = set()
    for case in cases:
        if case.case_id in ids:
            raise ValueError(f"重复 case_id：{case.case_id}")
        ids.add(case.case_id)
        scenario = (case.module, case.precondition, tuple(case.steps), case.expected)
        if scenario in scenarios:
            raise ValueError(f"重复测试场景：{case.case_id}")
        scenarios.add(scenario)
    return cases


class TestCaseList(StrictModel):
    """测试用例列表，用作 Agent output_type"""

    cases: list[TestCase]
    unverified_items: list[NonBlank] = Field(default_factory=list)  # 关键歧义、冲突与缺失规则

    @model_validator(mode="after")
    def check_duplicates(self) -> "TestCaseList":
        validate_unique_cases(self.cases)
        if self.cases and not any(case.smoke for case in self.cases):
            raise ValueError("至少需要一条能验证主流程通畅的研发冒烟用例")
        return self


class AnalysisReport(StrictModel):
    """代码变更分析报告"""

    summary: NonBlank                     # 分析总结
    changed_files: list[NonBlank]          # 变更文件列表
    coverage_gaps: list[NonBlank]          # 覆盖缺口
    risks: list[NonBlank]                  # 风险点
    suggested_cases: list[TestCase] = Field(default_factory=list)  # 建议补充用例

    @model_validator(mode="after")
    def check_duplicates(self) -> "AnalysisReport":
        validate_unique_cases(self.suggested_cases)
        return self


class ReviewEvidence(StrictModel):
    """评审发现引用的已读取来源。"""

    source_type: Literal["requirement", "design", "code"]
    source_id: NonBlank
    locator: NonBlank


class ReviewFinding(StrictModel):
    """需求和设计评审发现；证据不足只能待核实。"""

    rule_id: NonBlank
    severity: Literal["P0", "P1", "P2"]
    status: Literal["已证实", "待核实"]
    title: NonBlank
    detail: NonBlank
    question: NonBlank
    evidence: list[ReviewEvidence] = Field(min_length=1)


class ReviewReport(StrictModel):
    """结构化评审输出。"""

    summary: NonBlank
    findings: list[ReviewFinding]
    unverified_items: list[NonBlank] = Field(default_factory=list)


class ToolErrorInfo(BaseModel):
    code: str
    message: str


class ToolResult(BaseModel):
    """错误不会混入正常数据；meta 只保存脱敏来源和耗时。"""

    ok: bool
    data: Any = None
    error: ToolErrorInfo | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
