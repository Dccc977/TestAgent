"""从迭代需求与固定提交构造协作 Review 输入。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from config import Settings, get_settings
from manager.catalog import BusinessCatalog
from manager.collaborative_review import Finding, ReviewPacket, SourceLink, run_collaborative_review
from manager.evidence_chain import build_evidence_chain, split_requirement_items
from manager.iteration_review import _git, requirement_sections, run_iteration_review
from manager.review_models import make_review_models
from manager.review_notification import send_review
from manager.repositories import repository_path
from tools.common import is_sensitive_path
from tools.feishu import read_feishu_doc_value
from utils.artifacts import write_text_atomic
from utils.context import AgentContext


def _section_text(content: str, title: str) -> tuple[str, int]:
    lines = content.splitlines()
    headings = {section["title"] for section in requirement_sections(content)}
    starts = [index for index, line in enumerate(lines) if line.strip() in headings]
    candidates = [("\n".join(lines[start:end]).strip(), start + 1)
                  for start, end in zip(starts, starts[1:] + [len(lines)])
                  if lines[start].strip() == title]
    if not candidates:
        raise ValueError("需求章节已变化，请重新核对迭代")
    return max(candidates, key=lambda candidate: len(candidate[0]))


def _review_patch(path: Path, commits: list[dict], changed_files: list[str]) -> str:
    for context_lines in (5, 2, 0):
        patches = []
        for commit in commits:
            patch = _git(path, "-c", "core.quotePath=false", "show", "--format=",
                         "--diff-merges=first-parent", "--no-ext-diff", "--no-textconv",
                         f"--unified={context_lines}", commit["sha"], "--", *changed_files)
            if patch.strip():
                patches.append(f"COMMIT {commit['sha']}\n{patch}")
        combined = "\n\n".join(patches)
        if not combined:
            raise ValueError("对应提交未包含可审查的补丁")
        if len(combined) <= 200000:
            return combined
    raise ValueError("仅保留改动行后，提交补丁仍超过审查输入上限")


def build_review_packet(report: dict, requirement_title: str, *,
                        catalog: BusinessCatalog, settings: Settings,
                        design_urls: list[str] | None = None) -> ReviewPacket:
    if report["branch_selection"]["status"] != "selected":
        raise ValueError("所选迭代没有唯一分支")
    candidates = [row for row in report["requirements"]
                  if row["title"] == requirement_title
                  or row.get("match_title") == requirement_title]
    if len(candidates) != 1 or candidates[0]["status"] != "matched":
        raise ValueError("所选需求没有精确匹配的提交")
    requirement = candidates[0]
    canonical_title = requirement["title"]
    commits = requirement["commits"]
    if len(commits) > 5:
        raise ValueError("对应提交超过 5 个，请缩小审查范围")
    line = next(row for row in catalog.list() if row["key"] == report["business_line"])
    repo = next(row for row in line["repositories"] if row["name"] == report["repository"])
    path = repository_path(repo, catalog.path.parent)
    context = AgentContext(config=settings)
    content = read_feishu_doc_value(report["requirement_url"], context=context)
    if "[... 内容已截断，原文共 " in content:
        raise ValueError("飞书需求正文已截断，不能确认章节完整性")
    if context.document_hashes[report["requirement_url"]] != report["content_sha256"]:
        raise ValueError("需求正文已变化，请重新核对迭代")
    requirement_text, source_line = _section_text(content, canonical_title)
    if len(requirement_text) > 20000:
        raise ValueError("需求章节超过审查输入上限")
    items = split_requirement_items(requirement_text, canonical_title,
                                    report["requirement_url"], source_line)
    if not items:
        raise ValueError("需求章节没有可拆分的内容")
    if any(item["source_quote"] not in requirement_text for item in items):
        raise ValueError("需求拆项摘录未在原文中找到")
    urls = list(dict.fromkeys(design_urls or []))
    if len(urls) > 5:
        raise ValueError("一次最多读取 5 份设计文档")
    documents = []
    for url in urls:
        if not url.strip():
            raise ValueError("设计文档地址不能为空")
        design_text = read_feishu_doc_value(url, context=context)
        if not design_text.strip() or "[... 内容已截断，原文共 " in design_text:
            raise ValueError("设计文档为空或已截断")
        if len(design_text) > 20000:
            raise ValueError("单份设计文档超过审查输入上限")
        documents.append({"url": url, "sha256": context.document_hashes[url],
                          "text": design_text})
    if sum(len(row["text"]) for row in documents) > 50000:
        raise ValueError("设计文档总长度超过审查输入上限")
    changed_files = sorted({name for commit in commits for name in commit["changed_files"]
                            if not is_sensitive_path(name)})
    if not changed_files:
        raise ValueError("对应提交没有可读取的代码文件")
    combined = _review_patch(path, commits, changed_files)
    commit_shas = tuple(commit["sha"] for commit in commits)
    chain = build_evidence_chain(items, documents, combined, tuple(changed_files), commit_shas)
    return ReviewPacket(
        business_line=report["business_line"], repository=report["repository"],
        iteration=report["iteration"], branch=report["branch_selection"]["branch"],
        branch_iteration=report.get("branch_iteration", report["iteration"]),
        branch_sha=report["branch_sha"], requirement_title=canonical_title,
        requirement_text=requirement_text,
        commit_shas=commit_shas,
        changed_files=tuple(changed_files), patch=combined,
        requirement_items=tuple(items), design_documents=tuple(documents),
        evidence_chain=tuple(chain),
    )


def run_live_collaborative_review(line_key: str, repository: str, iteration: str,
                                  requirement_title: str, providers: list[str],
                                  *, catalog: BusinessCatalog | None = None,
                                  settings: Settings | None = None,
                                  design_urls: list[str] | None = None,
                                  branch_iteration: str | None = None,
                                  tms_iteration_id: int | None = None) -> dict:
    settings = settings or get_settings()
    catalog = catalog or BusinessCatalog()
    models = make_review_models(settings, providers)  # 授权与全部密钥先检查，失败时不读取私有材料。
    source = run_iteration_review(line_key, repository, iteration, branch_iteration,
                                  catalog=catalog, settings=settings)
    packet = build_review_packet(source, requirement_title, catalog=catalog,
                                 settings=settings, design_urls=design_urls)
    result = run_collaborative_review(packet, models, allow_single=True)
    report_id = uuid.uuid4().hex
    target = Path(__file__).resolve().parents[1] / "results" / "collaborative_reviews" / f"{report_id}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(str(target), json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    findings = [item["finding"] for item in result["findings"] if item["evidence_valid"]]
    line = next((row for row in catalog.list() if row["key"] == line_key), {})
    contexts = {}
    if tms_iteration_id:
        from manager.qa_scan import iteration_stories

        try:
            matches = [row['story_id'] for row in iteration_stories(settings, tms_iteration_id)
                       if row.get('story_name') == packet.requirement_title]
        except Exception:
            matches = []
        if len(matches) == 1:
            contexts[repository] = {'line': line_key, 'repository': repository, 'branch': packet.branch,
                                    'base': packet.branch_sha, 'title': packet.requirement_title,
                                    'story_id': matches[0], 'requirement_url': source['requirement_url'],
                                    'files': list(packet.changed_files), 'findings': findings}
    result["notifications"] = send_review(settings, line.get("repositories", []), report_id,
                                          packet.requirement_title, {repository: findings}, contexts=contexts)
    write_text_atomic(str(target), json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return {"report_id": report_id, "report_path": str(target), **result}


def run_local_evidence_chain(line_key: str, repository: str, iteration: str,
                             requirement_title: str, *, catalog: BusinessCatalog | None = None,
                             settings: Settings | None = None,
                             design_urls: list[str] | None = None,
                             branch_iteration: str | None = None) -> dict:
    """Read fixed sources and return candidate links without model calls or TmsClient writes."""
    settings = settings or get_settings()
    catalog = catalog or BusinessCatalog()
    source = run_iteration_review(line_key, repository, iteration, branch_iteration,
                                  catalog=catalog, settings=settings)
    packet = build_review_packet(source, requirement_title, catalog=catalog,
                                 settings=settings, design_urls=design_urls)
    return {"business_line": packet.business_line, "repository": packet.repository,
            "iteration": packet.iteration, "branch_iteration": source["branch_iteration"],
            "branch": packet.branch,
            "branch_sha": packet.branch_sha, "requirement_title": packet.requirement_title,
            "requirement_url": source["requirement_url"],
            "content_sha256": source["content_sha256"],
            "commit_shas": list(packet.commit_shas),
            "design_documents": [{"url": row["url"], "sha256": row["sha256"]}
                                 for row in packet.design_documents],
            "requirement_items": list(packet.evidence_chain),
            "link_status": "候选关联，需人工或模型复核", "tms_write_enabled": False,
            "model_calls": 0}


def demo_collaborative_review() -> dict:
    """合成样例，只用于展示双模型复核输出；没有真实业务数据或模型请求。"""
    class DemoModel:
        def __init__(self, name, proposes, checks):
            self.name, self._proposes, self._checks = name, proposes, checks

        def propose(self, packet):
            return self._proposes

        def map_sources(self, packet):
            return [SourceLink(requirement_item_id=row.requirement_item_id,
                               requirement_quote=row.requirement_quote,
                               commit_sha=row.commit_sha, code_path=row.code_path,
                               code_quote=row.code_quote, explanation="示例代码分支与需求零值规则相关",
                               design_url=row.design_url, design_quote=row.design_quote)
                    for row in self._proposes]

        def verify(self, packet, peer_findings):
            return [{"finding_id": row["finding_id"], "verdict": self._checks,
                     "reason": "复核了边界条件与补丁中的判断分支",
                     "code_quote": "if (days > 0)"} for row in peer_findings]

    title = "【示例】提醒间隔须大于零"
    requirement_text = title + "\n提醒间隔 days 须大于零；配置为零时拒绝启动任务。"
    commit_sha = "b" * 40
    patch = "COMMIT " + commit_sha + "\ndiff --git a/src/Reminder.java b/src/Reminder.java\n@@ -1 +1 @@\n+if (days > 0) { run(); }"
    items = split_requirement_items(requirement_text, title, "https://example.com/demo")
    design = {"url": "https://example.com/demo-design", "sha256": "c" * 64,
              "text": "提醒间隔 days 为零时，入口拒绝启动任务。"}
    packet = ReviewPacket(
        business_line="DEMO", repository="sample-service", iteration="20270116",
        branch="iter-sample-I20270116", branch_sha="a" * 40,
        requirement_title=title, requirement_text=requirement_text,
        commit_shas=(commit_sha,), changed_files=("src/Reminder.java",), patch=patch,
        requirement_items=tuple(items), design_documents=(design,),
        evidence_chain=tuple(build_evidence_chain(items, [design], patch,
                                                  ("src/Reminder.java",), (commit_sha,))),
    )
    finding = Finding(
        severity="P1", title="零天配置仍会进入默认路径",
        trigger="提醒间隔配置为零", impact="任务可能按错误间隔执行",
        fix="在任务入口拒绝零值，并补充边界测试",
        code_path="src/Reminder.java", requirement_quote="配置为零时拒绝启动任务",
        code_quote="if (days > 0)", requirement_item_id=items[-1]["item_key"],
        commit_sha=commit_sha, design_url=design["url"],
        design_quote="入口拒绝启动任务",
    )
    models = [DemoModel("模拟模型 A", [finding], "支持"),
              DemoModel("模拟模型 B", [], "支持")]
    return {"simulation": True, **run_collaborative_review(packet, models)}
