"""按迭代定位远端分支，再按飞书需求标题定位提交；全程本地只读。"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import Settings, get_settings
from manager.catalog import BusinessCatalog
from manager.repositories import git_environment, repository_path
from tools.feishu import read_feishu_doc_value
from tools.feishu_iteration import discover_iteration
from utils.context import AgentContext


def _git(path: Path, *args: str, timeout: int = 90) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, check=True, env=git_environment(),
    )
    return result.stdout


def select_iteration_branch(branches: list[str], iteration: str) -> dict:
    """优先完整日期迭代分支，再匹配唯一完整日期或月日分支。"""
    if not re.fullmatch(r"20\d{6}", iteration):
        raise ValueError("代码迭代须为 YYYYMMDD")
    matched = [name for name in branches if re.search(
        rf"(?<!\d){re.escape(iteration)}(?!\d)", name
    )]
    canonical = [name for name in matched if re.search(
        rf"(^|/)iter-[^/]*-I{re.escape(iteration)}$", name, re.I
    )]
    if len(canonical) == 1:
        return {"status": "selected", "branch": canonical[0], "candidates": canonical}
    candidates = canonical or matched
    if not candidates:
        candidates = [name for name in branches if re.search(
            rf"(?<!\d){re.escape(iteration[-4:])}(?!\d)", name
        )]
    candidates = sorted(set(candidates))
    return {"status": "selected" if len(candidates) == 1 else "ambiguous" if candidates else "missing",
            "branch": candidates[0] if len(candidates) == 1 else None,
            "candidates": candidates}


def requirement_sections(content: str) -> list[dict]:
    sections: dict[str, dict] = {}
    for line in content.splitlines():
        title = line.strip()
        if re.match(r"^【[^】]+】\S", title) and not re.search(r"[0-9a-f]{8}-[0-9a-f-]{27,}", title, re.I):
            match_title = re.sub(r"[（(]\d{4}上线[）)]$", "", title)
            sections.setdefault(title, {"title": title, "match_title": match_title,
                                        "category": title.split("】", 1)[0] + "】"})
    return list(sections.values())


def _normalize(value: str) -> str:
    return re.sub(r"[\s【】\[\]（）()、，,:：;；!！?？._\-]", "", value).lower()


def resolve_branch_iteration(line: dict, document_iteration: str,
                             explicit: str | None = None) -> str:
    selected = explicit or document_iteration
    if not re.fullmatch(r"20\d{6}", selected):
        raise ValueError("代码迭代须为 YYYYMMDD")
    return selected


def match_requirements(sections: list[dict], commits: list[dict]) -> list[dict]:
    result = []
    for section in sections:
        title = _normalize(section["match_title"])
        matched = []
        for commit in commits:
            message = _normalize(commit["subject"] + " " + commit["body"])
            if title and title in message:
                matched.append({**commit, "match": "需求标题完整命中"})
        result.append({**section, "commits": matched[:15],
                       "status": "matched" if matched else "unmatched"})
    return result


def _remote_branches(path: Path) -> list[str]:
    refs = _git(path, "ls-remote", "--heads", "origin", timeout=120)
    return [row.split("\t", 1)[1].removeprefix("refs/heads/")
            for row in refs.splitlines() if "\trefs/heads/" in row]


def _commits(path: Path, branch: str) -> list[dict]:
    ref = "refs/remotes/origin/" + branch
    _git(path, "fetch", "--quiet", "--depth=500", "origin",
         f"+refs/heads/{branch}:{ref}", timeout=180)
    raw = _git(path, "log", "--max-count=500", "--format=%H%x1f%s%x1f%b%x1e", ref)
    rows = []
    for record in raw.split("\x1e"):
        parts = record.strip("\r\n").split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, subject, body = parts
        rows.append({"sha": sha, "subject": subject, "body": body.strip()})
    return rows


def match_qa_commits(stories, scope, *, catalog: BusinessCatalog, settings: Settings) -> dict:
    line = next((row for row in catalog.list() if row["key"] == scope["line_key"]), None)
    if not line or not line["repositories"]:
        return {"error": "请配置产品线及其代码仓库"}
    context = AgentContext(config=settings)
    found = discover_iteration(line["iteration_root_url"], scope["iteration"], context=context)
    iteration = found["iteration"]
    branch_iteration = resolve_branch_iteration(line, iteration, scope.get("branch_iteration"))
    content = read_feishu_doc_value(found["requirement_url"], context=context)
    if not content.strip():
        return {"error": "飞书需求文档为空"}

    titles = {}
    for section in requirement_sections(content):
        titles.setdefault(_normalize(section["match_title"]), {})[section["title"]] = section
    selected = {}
    missing = []
    for story in stories:
        title = re.sub(r"[（(]\d{4}上线[）)]$", "", story["name"])
        candidates = titles.get(_normalize(title), {})
        if len(candidates) == 1:
            selected[story["id"]] = next(iter(candidates.values()))
        else:
            missing.append(story["id"])

    def scan_repository(repo):
        result = {"repository": repo["name"], "matches": []}
        try:
            path = repository_path(repo, catalog.path.parent)
            selection = select_iteration_branch(_remote_branches(path), branch_iteration)
            result.update(status=selection["status"], branch=selection["branch"])
            if selection["status"] == "selected" and selected:
                rows = match_requirements(list(selected.values()), _commits(path, selection["branch"]))
                result["matches"] = [
                    {"story_id": story_id, "title": row["title"], "commit_count": len(row["commits"])}
                    for story_id, row in zip(selected, rows) if row["status"] == "matched"
                ]
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
            result["status"] = "error"
        return result

    with ThreadPoolExecutor(max_workers=min(4, len(line["repositories"]))) as executor:
        repositories = list(executor.map(scan_repository, line["repositories"]))
    return {"iteration": iteration, "branch_iteration": branch_iteration,
            "repositories": repositories, "unmapped_stories": missing}


def run_iteration_review(line_key: str, repository: str, iteration: str = "latest",
                         branch_iteration: str | None = None,
                         *, catalog: BusinessCatalog | None = None,
                         settings: Settings | None = None) -> dict:
    catalog = catalog or BusinessCatalog()
    settings = settings or get_settings()
    line = next((row for row in catalog.list() if row["key"] == line_key), None)
    if line is None:
        raise ValueError("业务线未配置")
    repo = next((row for row in line["repositories"] if row["name"] == repository), None)
    if repo is None:
        raise ValueError("代码仓库未配置")
    path = repository_path(repo, catalog.path.parent)
    _git(path, "rev-parse", "--git-dir")
    context = AgentContext(config=settings)
    found = discover_iteration(line["iteration_root_url"], iteration, context=context)
    selected_branch_iteration = resolve_branch_iteration(line, found["iteration"], branch_iteration)
    content = read_feishu_doc_value(found["requirement_url"], context=context)
    if not content.strip():
        raise ValueError("飞书需求文档为空")
    selection = select_iteration_branch(_remote_branches(path), selected_branch_iteration)
    report = {"business_line": line_key, "repository": repository,
              "iteration": found["iteration"], "branch_iteration": selected_branch_iteration,
              "requirement_url": found["requirement_url"],
              "content_sha256": context.document_hashes[found["requirement_url"]],
              "branch_selection": selection, "tms_write_enabled": False,
              "review_mode": "本地提交证据核对；未调用外部模型"}
    if selection["status"] != "selected":
        report["requirements"] = [{**item, "status": "branch_unavailable", "commits": []}
                                  for item in requirement_sections(content)]
        return report
    branch = selection["branch"]
    commits = _commits(path, branch)
    requirements = match_requirements(requirement_sections(content), commits)
    for requirement in requirements:
        for commit in requirement["commits"]:
            names = _git(path, "show", "--format=", "--name-only", "--diff-merges=first-parent",
                         "--no-ext-diff", "--no-textconv", commit["sha"])
            commit["changed_files"] = sorted(set(names.splitlines()))[:100]
            commit.pop("body")
    report["branch_sha"] = _git(path, "rev-parse", "refs/remotes/origin/" + branch).strip()
    report["scanned_commits"] = len(commits)
    report["requirements"] = requirements
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按迭代分支及需求标题只读核对提交")
    parser.add_argument("--line", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--iteration", default="latest")
    parser.add_argument("--branch-iteration", default=None)
    args = parser.parse_args()
    print(json.dumps(run_iteration_review(args.line, args.repository, args.iteration,
                                          args.branch_iteration),
                     ensure_ascii=False, indent=2))
