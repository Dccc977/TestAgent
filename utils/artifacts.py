"""保存可审核结果、Markdown 报告和脱敏调用记录。"""

import json
import hashlib
import os
import tempfile
from pathlib import Path

from models.schemas import AnalysisReport, ReviewReport, TestCase, TestCaseList


def write_text_atomic(path: str, content: str) -> None:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as handle:
            temporary = handle.name
            handle.write(content)
        os.replace(temporary, target)
    finally:
        if temporary and Path(temporary).exists():
            Path(temporary).unlink()


def _case_markdown(case: TestCase) -> str:
    lines = [
        f"### {case.case_id} · {case.title}", "",
        f"模块：{case.module}；优先级：{case.priority}；研发冒烟：{'是' if case.smoke else '否'}；类型：{case.type}", "",
        f"前置条件：{case.precondition}", "", "步骤：", "",
    ]
    lines.extend(f"{index}. {step}" for index, step in enumerate(case.steps, 1))
    lines.extend(["", f"预期结果：{case.expected}", "", f"关联需求：{case.related_req}", "", "关联代码：" + "、".join(case.related_code), ""])
    return '\n'.join(lines)


def render_markdown(output: TestCaseList | AnalysisReport | ReviewReport) -> str:
    if isinstance(output, TestCaseList):
        cases = f"# 测试用例\n\n共 {len(output.cases)} 条。\n\n" + '\n'.join(_case_markdown(case) for case in output.cases)
        pending = '\n'.join(f"- {item}" for item in output.unverified_items) or "无。"
        return cases + f"\n## 待确认规则\n\n{pending}\n"
    if isinstance(output, ReviewReport):
        parts = ["# 需求与设计评审", "", output.summary, ""]
        for finding in output.findings:
            parts.extend([
                f"## {finding.severity} {finding.title}", "",
                f"规则：{finding.rule_id}；状态：{finding.status}", "",
                finding.detail, "", f"待确认：{finding.question}", "",
                "证据：", "",
            ])
            parts.extend(f"- {item.source_type}: {item.source_id} {item.locator}" for item in finding.evidence)
            parts.append("")
        parts.extend(["## 尚未核实", "", '\n'.join(f"- {item}" for item in output.unverified_items) or "无。", ""])
        return '\n'.join(parts)
    parts = ["# 代码变更测试分析", "", output.summary, ""]
    for title, items in (("变更文件", output.changed_files), ("覆盖缺口", output.coverage_gaps), ("风险", output.risks)):
        parts.extend([f"## {title}", "", '\n'.join(f"- {item}" for item in items) or "无。", ""])
    parts.extend(["## 建议补充用例", "", '\n'.join(_case_markdown(case) for case in output.suggested_cases) or "无。", ""])
    return '\n'.join(parts)


def save_output(output: TestCaseList | AnalysisReport | ReviewReport, json_path: str | None, markdown_path: str | None) -> None:
    if json_path:
        write_text_atomic(json_path, output.model_dump_json(indent=2) + '\n')
    if markdown_path:
        write_text_atomic(markdown_path, render_markdown(output))


def save_audit(path: str, context, *, runtime: str, model_id: str) -> None:
    payload = {"runtime": runtime, "model_id": model_id, "mock": context.enable_mock, "tools": context.tool_events}
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + '\n')


def save_trace(path: str, context, output: TestCaseList | AnalysisReport | ReviewReport, *, runtime: str, model_id: str, project_id: str = "") -> None:
    """保存不含正文和密钥的来源、代码及结果指纹。"""
    result_json = output.model_dump_json()
    payload = {
        "schema_version": 1,
        "runtime": runtime,
        "model_id": model_id,
        "project_id": project_id,
        "mock": context.enable_mock,
        "code_root": str(Path(context.config.CODE_ROOT).expanduser().resolve()),
        "documents": dict(sorted(context.document_hashes.items())),
        "commit_sha": context.code_revision or None,
        "git_ranges": [
            {"base": base, "ref": ref, **details}
            for (base, ref), details in sorted(context.git_ranges.items())
        ],
        "read_files": dict(sorted(context.read_file_revisions.items())),
        "output_sha256": hashlib.sha256(result_json.encode("utf-8")).hexdigest(),
        "cases": [
            {"case_id": case.case_id, "related_req": case.related_req, "related_code": case.related_code}
            for case in (output.cases if isinstance(output, TestCaseList) else output.suggested_cases if isinstance(output, AnalysisReport) else [])
        ],
        "findings": [
            {"rule_id": finding.rule_id, "status": finding.status, "evidence": [item.model_dump() for item in finding.evidence]}
            for finding in output.findings
        ] if isinstance(output, ReviewReport) else [],
    }
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
