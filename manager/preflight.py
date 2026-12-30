"""手动试跑 产品迭代读取与本地仓库绑定。"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from manager.catalog import BusinessCatalog
from manager.repositories import git_environment, repository_path
from tools.common import ToolFailure
from tools.feishu import read_feishu_doc_value
from tools.feishu_iteration import discover_iteration
from utils.context import AgentContext
from config import Settings, get_settings


def run_preflight(line_key: str, repository: str, iteration: str = "latest",
                  *, catalog: BusinessCatalog | None = None,
                  settings: Settings | None = None) -> dict:
    catalog = catalog or BusinessCatalog()
    settings = settings or get_settings()
    line = next((item for item in catalog.list() if item["key"] == line_key), None)
    if not line:
        raise ValueError("业务线未配置")
    repo = next((item for item in line["repositories"] if item["name"] == repository), None)
    if not repo:
        raise ValueError("代码仓库未配置")
    path = repository_path(repo, catalog.path.parent)
    local = bool(repo.get("local_path")) and Path(repo["local_path"]).resolve() == path
    command = ["rev-parse", "HEAD"] if local else ["ls-remote", "origin", "HEAD"]
    output = subprocess.run(["git", "-C", str(path), *command], capture_output=True,
                            text=True, timeout=40, check=True, env=git_environment()).stdout.strip()
    head = output.split()[0] if output else None
    context = AgentContext(config=settings)
    found = discover_iteration(line["iteration_root_url"], iteration, context=context)
    document_url = found["requirement_url"]
    content = read_feishu_doc_value(document_url, context=context)
    if not content.strip():
        raise ToolFailure("EMPTY_DOCUMENT", "飞书需求文档为空")
    return {"business_line": line_key, "repository": repository,
            "repository_path": str(path), "git_commit": head,
            "iteration": found["iteration"], "requirement_url": document_url,
            "content_sha256": context.document_hashes[document_url],
            "document_chars_visible": len(content), "tms_write_enabled": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="手动验证飞书需求与本地仓库只读连接")
    parser.add_argument("--line", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--iteration", default="latest")
    args = parser.parse_args()
    result = run_preflight(args.line, args.repository, args.iteration)
    print(json.dumps(result, ensure_ascii=False, indent=2))
