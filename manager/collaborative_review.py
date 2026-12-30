"""多模型独立审查、交叉复核与证据门禁。"""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from manager.evidence_chain import patch_lines


class Finding(BaseModel):
    severity: Literal["P0", "P1", "P2"]
    title: str = Field(min_length=1)
    trigger: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    fix: str = Field(min_length=1)
    code_path: str = Field(min_length=1)
    requirement_quote: str = Field(min_length=8)
    code_quote: str = Field(min_length=8)
    requirement_item_id: str = ""
    commit_sha: str = ""
    design_url: str = ""
    design_quote: str = ""


class FindingsOutput(BaseModel):
    findings: list[Finding]


class PeerCheck(BaseModel):
    finding_id: str
    verdict: Literal["支持", "反对", "无法核实"]
    reason: str = Field(min_length=1)
    code_quote: str = ""


class PeerChecksOutput(BaseModel):
    checks: list[PeerCheck]


class SourceLink(BaseModel):
    requirement_item_id: str = Field(min_length=1)
    requirement_quote: str = Field(min_length=8)
    commit_sha: str = Field(min_length=40, max_length=40)
    code_path: str = Field(min_length=1)
    code_quote: str = Field(min_length=8)
    explanation: str = Field(min_length=1)
    design_url: str = ""
    design_quote: str = ""


class SourceLinksOutput(BaseModel):
    links: list[SourceLink]


@dataclass(frozen=True)
class ReviewPacket:
    business_line: str
    repository: str
    iteration: str
    branch: str
    branch_sha: str
    requirement_title: str
    requirement_text: str
    commit_shas: tuple[str, ...]
    changed_files: tuple[str, ...]
    patch: str
    source_complete: bool = True
    requirement_items: tuple[dict, ...] = ()
    design_documents: tuple[dict, ...] = ()
    evidence_chain: tuple[dict, ...] = ()
    branch_iteration: str = ""


class ReviewModel(Protocol):
    name: str

    def propose(self, packet: ReviewPacket) -> list[Finding]: ...

    def verify(self, packet: ReviewPacket, peer_findings: list[dict]) -> list[PeerCheck]: ...

    def map_sources(self, packet: ReviewPacket) -> list[SourceLink]: ...


def _evidence_valid(packet: ReviewPacket, finding: Finding) -> bool:
    item = next((row for row in packet.requirement_items
                 if row["item_key"] == finding.requirement_item_id), None)
    requirement_text = item["statement"] if packet.requirement_items and item else packet.requirement_text
    if packet.requirement_items and (item is None or finding.commit_sha not in packet.commit_shas):
        return False
    if finding.design_quote or finding.design_url:
        design = next((row for row in packet.design_documents
                       if row["url"] == finding.design_url), None)
        if not design or len(finding.design_quote) < 8 or finding.design_quote not in design["text"]:
            return False
    return (packet.source_complete
            and finding.code_path in packet.changed_files
            and finding.requirement_quote in requirement_text
            and finding.code_quote in _patch_for_path(packet, finding.code_path, finding.commit_sha))


def _patch_for_path(packet: ReviewPacket, path: str, commit_sha: str = "") -> str:
    marker = f"diff --git a/{path} b/{path}"
    code_lines = []
    commits = re.split(r"(?=^COMMIT [0-9a-f]{40}$)", packet.patch, flags=re.M)
    for chunk in commits:
        current_commit = chunk.splitlines()[0].removeprefix("COMMIT ").strip() if chunk.startswith("COMMIT ") else ""
        if commit_sha and current_commit != commit_sha:
            continue
        for section in re.split(r"(?=^diff --git )", chunk, flags=re.M):
            if not section or section.splitlines()[0] != marker:
                continue
            in_hunk = False
            for line in section.splitlines():
                if line.startswith("@@"):
                    in_hunk = True
                elif in_hunk and line[:1] in {"+", "-", " "} and not line.startswith(("+++", "---")):
                    code_lines.append(line[1:])
    return "\n".join(code_lines)


def _same_issue(left: dict, right: dict) -> bool:
    a, b = left["finding"], right["finding"]
    if a.get("requirement_item_id") != b.get("requirement_item_id"):
        return False
    if a["code_path"] != b["code_path"]:
        return False
    first, second = a["code_quote"], b["code_quote"]
    if first not in second and second not in first:
        return False
    normalize = lambda value: re.sub(r"\W", "", value).lower()
    return SequenceMatcher(None, normalize(a["title"]), normalize(b["title"])).ratio() >= 0.7


def _source_link_valid(packet: ReviewPacket, link: SourceLink) -> bool:
    item = next((row for row in packet.requirement_items
                 if row["item_key"] == link.requirement_item_id), None)
    if (item is None or link.requirement_quote not in item["statement"]
            or link.commit_sha not in packet.commit_shas
            or link.code_path not in packet.changed_files
            or not any(row["commit_sha"] == link.commit_sha
                       and row["code_path"] == link.code_path
                       and link.code_quote in row["quote"]
                       for row in patch_lines(packet.patch))):
        return False
    if link.design_url or link.design_quote:
        design = next((row for row in packet.design_documents if row["url"] == link.design_url), None)
        if not design or len(link.design_quote) < 8 or link.design_quote not in design["text"]:
            return False
    return True


def run_collaborative_review(packet: ReviewPacket, models: list[ReviewModel], *, allow_single=False) -> dict:
    if len(models) < (1 if allow_single else 2) or len({model.name for model in models}) != len(models):
        raise ValueError("协作 Review 至少需要两个不同模型")
    chain = deepcopy(list(packet.evidence_chain))
    by_item = {row["item_key"]: row for row in chain}
    code_lines = patch_lines(packet.patch)
    for model in models:
        if not hasattr(model, "map_sources"):
            continue
        for raw_link in model.map_sources(packet):
            link = SourceLink.model_validate(raw_link)
            if not _source_link_valid(packet, link):
                continue
            item = by_item.get(link.requirement_item_id)
            if item is None:
                continue
            code = next((row for row in item["code_evidence"]
                         if row["commit_sha"] == link.commit_sha
                         and row["code_path"] == link.code_path
                         and row["quote"] == link.code_quote), None)
            if code is None:
                source = next((row for row in code_lines
                               if row["commit_sha"] == link.commit_sha
                               and row["code_path"] == link.code_path
                               and link.code_quote in row["quote"]), None)
                code = {"commit_sha": link.commit_sha, "code_path": link.code_path,
                        "quote": link.code_quote, "line": source["line"] if source else None,
                        "status": "摘录核验", "models": [], "model_explanations": {}}
                item["code_evidence"].append(code)
            if model.name not in code.setdefault("models", []):
                code["models"].append(model.name)
            code.setdefault("model_explanations", {})[model.name] = link.explanation
            code["status"] = "摘录核验"
            item["code_status"] = "摘录核验"
            if link.design_url:
                design = next((row for row in item["design_links"]
                               if row["url"] == link.design_url and row["quote"] == link.design_quote), None)
                if design is None:
                    document = next(row for row in packet.design_documents
                                    if row["url"] == link.design_url)
                    line = next((index for index, value in enumerate(document["text"].splitlines(), start=1)
                                 if link.design_quote in value), None)
                    design = {"url": link.design_url, "quote": link.design_quote,
                              "line": line, "status": "摘录核验", "models": []}
                    item["design_links"].append(design)
                if model.name not in design.setdefault("models", []):
                    design["models"].append(model.name)
                design["status"] = "摘录核验"
                item["design_status"] = "摘录核验"
    proposals: list[dict] = []
    for model in models:
        for index, finding in enumerate(model.propose(packet)):
            finding = Finding.model_validate(finding)
            finding_id = hashlib.sha256(
                f"{model.name}:{index}:{finding.title}:{finding.code_path}".encode("utf-8")
            ).hexdigest()[:12]
            proposals.append({
                "finding_id": finding_id, "proposed_by": model.name,
                "finding": finding.model_dump(), "evidence_valid": _evidence_valid(packet, finding),
                "peer_checks": [],
            })

    for model in models:
        peers = [{"finding_id": row["finding_id"], **row["finding"]}
                 for row in proposals if row["proposed_by"] != model.name]
        if not peers:
            continue
        allowed = {row["finding_id"] for row in peers}
        seen: set[str] = set()
        for check in model.verify(packet, peers):
            check = PeerCheck.model_validate(check)
            if check.finding_id not in allowed or check.finding_id in seen:
                raise ValueError("模型复核结果引用了无效或重复的发现编号")
            seen.add(check.finding_id)
            path = next(item["finding"]["code_path"] for item in proposals
                        if item["finding_id"] == check.finding_id)
            commit_sha = next(item["finding"]["commit_sha"] for item in proposals
                              if item["finding_id"] == check.finding_id)
            if check.verdict == "支持" and (len(check.code_quote) < 8 or
                                            check.code_quote not in _patch_for_path(packet, path, commit_sha)):
                check = check.model_copy(update={"verdict": "无法核实", "reason": "复核代码摘录未在补丁中找到"})
            row = next(item for item in proposals if item["finding_id"] == check.finding_id)
            row["peer_checks"].append({"model": model.name, **check.model_dump()})

    for row in proposals:
        verdicts = [check["verdict"] for check in row["peer_checks"]]
        if not row["evidence_valid"]:
            row["status"] = "证据不足"
        elif "反对" in verdicts:
            row["status"] = "有分歧"
        elif "支持" in verdicts:
            row["status"] = "交叉确认"
        else:
            row["status"] = "待核实"
    merged: list[dict] = []
    for row in proposals:
        existing = next((item for item in merged if _same_issue(item, row)), None)
        if existing is None:
            row["proposed_by_models"] = [row["proposed_by"]]
            merged.append(row)
            continue
        if not existing["evidence_valid"] and row["evidence_valid"]:
            existing["finding_id"] = row["finding_id"]
            existing["finding"] = row["finding"]
            existing["proposed_by"] = row["proposed_by"]
        existing["proposed_by_models"].append(row["proposed_by"])
        existing["peer_checks"].extend(row["peer_checks"])
        existing["evidence_valid"] = existing["evidence_valid"] or row["evidence_valid"]
        verdicts = [check["verdict"] for check in existing["peer_checks"]]
        existing["status"] = ("证据不足" if not existing["evidence_valid"] else
                              "有分歧" if "反对" in verdicts else
                              "交叉确认" if "支持" in verdicts else "待核实")
    order = {"P0": 0, "P1": 1, "P2": 2}
    merged.sort(key=lambda row: (order[row["finding"]["severity"]], row["status"] != "交叉确认"))
    counts = {status: sum(row["status"] == status for row in merged)
              for status in ("交叉确认", "有分歧", "证据不足", "待核实")}
    return {
        "business_line": packet.business_line, "repository": packet.repository,
        "iteration": packet.iteration,
        "branch_iteration": packet.branch_iteration or packet.iteration,
        "branch": packet.branch, "branch_sha": packet.branch_sha,
        "requirement_title": packet.requirement_title, "commit_shas": list(packet.commit_shas),
        "requirement_items": chain,
        "design_documents": [{"url": row["url"], "sha256": row["sha256"]}
                             for row in packet.design_documents],
        "models": [model.name for model in models], "counts": counts, "findings": merged,
        "tms_write_enabled": False,
        "verification_scope": ("模型交叉复核，缺陷仍需人工或测试执行确认" if len(models) > 1
                               else "单模型审查，缺陷仍需人工或测试执行确认"),
    }
