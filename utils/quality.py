"""使用运行时证据检查用例溯源，并提供确定性质量提示。"""

from pathlib import Path
import re

from models.schemas import AnalysisReport, ReviewReport, TestCase, TestCaseList
from runtimes.base import AnalysisRequest, GenerateRequest, ReviewRequest, RuntimeConfigurationError
from utils.context import AgentContext


def _check_cases(cases: list[TestCase], context: AgentContext) -> list[str]:
    issues: list[str] = []
    root = Path(context.config.CODE_ROOT).expanduser().resolve()
    for case in cases:
        if not re.fullmatch(r"TC-[A-Za-z0-9_-]+-[0-9]{3,}", case.case_id):
            issues.append(f"{case.case_id} 不符合 TC-模块-序号 编号格式")
        if not case.related_req.strip():
            issues.append(f"{case.case_id} 缺少 related_req")
        if not case.related_code:
            issues.append(f"{case.case_id} 缺少 related_code")
        for value in case.related_code:
            path = Path(value)
            if path.is_absolute():
                issues.append(f"{case.case_id} 关联路径必须相对 CODE_ROOT：{value}")
                continue
            resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
            if not resolved.is_relative_to(root):
                issues.append(f"{case.case_id} 关联路径超出 CODE_ROOT")
            elif (
                resolved.relative_to(root).as_posix() not in context.read_files
                or not context.read_file_ranges.get(resolved.relative_to(root).as_posix())
            ):
                issues.append(f"{case.case_id} 引用未读取文件：{value}")
    return issues


def validate_generation(output: TestCaseList, request: GenerateRequest, context: AgentContext) -> list[str]:
    issues: list[str] = []
    if context.source_changed:
        issues.append("来源文档在任务中发生变化")
    if request.document_id not in context.documents:
        issues.append("未成功读取指定需求文档")
    if request.document_id not in context.document_hashes:
        issues.append("需求正文缺少来源哈希")
    if request.commit_sha and context.code_revision != request.commit_sha:
        issues.append("代码读取版本与固定 Git 提交不一致")
    if request.commit_sha and any(revision != request.commit_sha for revision in context.read_file_revisions.values()):
        issues.append("存在非固定 Git 提交的代码读取")
    if request.code_path not in context.listed_paths:
        issues.append("未成功列出指定代码目录")
    if not context.read_files:
        issues.append("未成功读取任何代码文件")
    if not output.cases:
        issues.append("未生成测试用例")
    issues.extend(_check_cases(output.cases, context))
    if issues:
        raise RuntimeConfigurationError("用例质量检查失败：" + "；".join(issues[:12]))
    types = {case.type for case in output.cases}
    notices: list[str] = []
    if any(context.document_parse_gaps.values()):
        notices.append('文档存在图片或附件解析限制，须核对未解析内容；不得声称完整覆盖原型交互')
    missing = {"功能", "异常", "边界", "安全"} - types
    if missing:
        notices.append("覆盖待确认：未单独生成" + "、".join(sorted(missing)) + "用例；人工核对适用性")
    if output.unverified_items:
        notices.append(f"关键规则待确认：{len(output.unverified_items)} 项；未生成确定预期用例")
    smoke_count = sum(1 for case in output.cases if case.smoke)
    notices.append(
        f"质量检查通过：{len(output.cases)} 条用例，{smoke_count} 条研发冒烟；编号/场景无重复，代码引用可追溯"
    )
    if any(event.get('truncated') for event in context.tool_events):
        notices.append("输入存在截断，需人工核对未读取部分的覆盖")
    return notices


def validate_analysis(output: AnalysisReport, request: AnalysisRequest, context: AgentContext) -> list[str]:
    issues: list[str] = []
    if context.source_changed:
        issues.append("来源文档在任务中发生变化")
    if request.document_id not in context.documents:
        issues.append("未成功读取指定需求文档")
    if request.document_id not in context.document_hashes:
        issues.append("需求正文缺少来源哈希")
    evidence = context.git_ranges.get((request.base, request.ref))
    if evidence is None:
        issues.append("未成功获取指定 Git diff")
    elif set(output.changed_files) != set(evidence["files"]):
        issues.append("changed_files 与真实 Git 变更不一致")
    elif evidence.get('readable_files') and not (set(evidence['readable_files']) & context.read_files):
        issues.append("未成功读取任何变更代码文件")
    elif evidence.get('readable_files') and not any(context.read_file_revisions.get(file) == evidence['ref_sha'] for file in evidence['readable_files']):
        issues.append("变更代码读取版本与目标 Git 提交不一致")
    if request.project_id not in context.existing_cases:
        issues.append("未成功查询指定项目已有用例")
    issues.extend(_check_cases(output.suggested_cases, context))
    if evidence:
        root = Path(context.config.CODE_ROOT).expanduser().resolve()
        for case in output.suggested_cases:
            for file in case.related_code:
                path = Path(file)
                resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
                relative = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else file
                if context.read_file_revisions.get(relative) != evidence.get('ref_sha'):
                    issues.append(f"{case.case_id} 代码引用未读取目标 Git 版本：{file}")
    existing_ids = {case["case_id"] for case in context.existing_cases.get(request.project_id, [])}
    if any(case.case_id in existing_ids for case in output.suggested_cases):
        issues.append("补充用例编号与已有用例冲突")
    existing_scenarios = {
        (case['module'], case['precondition'], tuple(case['steps']), case['expected'])
        for case in context.existing_cases.get(request.project_id, [])
    }
    if any((case.module, case.precondition, tuple(case.steps), case.expected) in existing_scenarios for case in output.suggested_cases):
        issues.append("补充用例场景与已有用例重复")
    if issues:
        raise RuntimeConfigurationError("分析质量检查失败：" + "；".join(issues[:12]))
    return ["质量检查通过：变更文件与真实 diff 一致，补充用例代码引用可追溯"]


def validate_review(output: ReviewReport, request: ReviewRequest, context: AgentContext) -> list[str]:
    """核对评审来源和代码行范围；不替代人工判断结论正确性。"""
    issues: list[str] = []
    if context.source_changed:
        issues.append("来源文档在任务中发生变化")
    required_docs = {request.document_id, *request.design_documents}
    for document_id in required_docs:
        if document_id not in context.documents or document_id not in context.document_hashes:
            issues.append(f"未成功读取指定文档：{document_id}")
    if request.code_path not in context.listed_paths or not context.read_files:
        issues.append("未成功列出或读取代码")
    if context.code_revision != request.commit_sha or any(
        revision != request.commit_sha for revision in context.read_file_revisions.values()
    ):
        issues.append("代码证据与固定 Git 提交不一致")
    root = Path(context.config.CODE_ROOT).expanduser().resolve()
    for finding in output.findings:
        types = {item.source_type for item in finding.evidence}
        if finding.status == "已证实" and not ("requirement" in types and types & {"design", "code"}):
            issues.append(f"{finding.rule_id} 已证实结论缺少需求与设计/代码交叉证据")
        for evidence in finding.evidence:
            if evidence.source_type in {"requirement", "design"}:
                allowed = {request.document_id} if evidence.source_type == "requirement" else set(request.design_documents)
                if evidence.source_id not in allowed or evidence.source_id not in context.documents:
                    issues.append(f"{finding.rule_id} 引用了未读取文档")
                elif len(evidence.locator) < 8 or evidence.locator not in context.document_visible_text.get(evidence.source_id, ""):
                    issues.append(f"{finding.rule_id} 文档证据未在已读取内容中出现")
                continue
            path = Path(evidence.source_id)
            if path.is_absolute():
                issues.append(f"{finding.rule_id} 代码证据必须使用相对路径")
                continue
            resolved = (root / path).resolve()
            if not resolved.is_relative_to(root):
                issues.append(f"{finding.rule_id} 代码证据超出 CODE_ROOT")
                continue
            relative = resolved.relative_to(root).as_posix()
            match = re.fullmatch(r"L(\d+)(?:-L?(\d+))?", evidence.locator)
            if relative not in context.read_files or not match:
                issues.append(f"{finding.rule_id} 代码证据未读取或行号无效：{evidence.source_id}")
                continue
            start = int(match.group(1))
            end = int(match.group(2) or start)
            if start > end or not any(a <= start and end <= b for a, b in context.read_file_ranges.get(relative, [])):
                issues.append(f"{finding.rule_id} 代码证据行号未被读取：{evidence.source_id}")
    if issues:
        raise RuntimeConfigurationError("评审质量检查失败：" + "；".join(issues[:12]))
    return [f"评审来源检查通过：{len(output.findings)} 条发现；结论仍需人工审核"]
