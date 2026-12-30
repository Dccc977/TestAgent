"""从指定知识库“迭代需求”目录定位日期迭代文档。"""

from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

from config import get_settings
from tools.common import ToolFailure
from tools.feishu import _parse_document_reference
from tools.feishu_client import FeishuClient
from utils.context import AgentContext


def discover_iteration(root_url: str, iteration: str = "latest",
                       *, context: AgentContext | None = None) -> dict[str, str]:
    kind, token = _parse_document_reference(root_url)
    if kind != "wiki":
        raise ToolFailure("INVALID_ITERATION_ROOT", "迭代目录须为飞书知识库 wiki 链接")
    if iteration != "latest" and not re.fullmatch(r"20\d{6}", iteration):
        raise ToolFailure("INVALID_ITERATION", "迭代须为 YYYYMMDD，或 latest")
    context = context or AgentContext(config=get_settings())
    api = FeishuClient(context)
    with httpx.Client(timeout=context.config.HTTP_TIMEOUT_SECONDS,
                      trust_env=context.config.HTTP_TRUST_ENV) as client:
        root = api.request(client, "GET", "/wiki/v2/spaces/get_node", params={"token": token})
        node = root.get("data", {}).get("node", {})
        space_id = node.get("space_id")
        if not space_id:
            raise ToolFailure("INVALID_RESPONSE", "迭代目录缺少知识空间 ID")
        choices = []
        page_token = None
        for _ in range(100):
            params = {"parent_node_token": token, "page_size": 50}
            if page_token:
                params["page_token"] = page_token
            result = api.request(client, "GET", f"/wiki/v2/spaces/{space_id}/nodes", params=params)
            data = result.get("data", {})
            for child in data.get("items", []):
                title = child.get("title", "")
                if re.fullmatch(r"20\d{6}", title) and child.get("obj_type") == "docx":
                    choices.append(child)
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                raise ToolFailure("INVALID_RESPONSE", "飞书迭代目录分页标记缺失")
        else:
            raise ToolFailure("ITERATION_LIMIT", "迭代目录超过扫描上限")
    matched = [row for row in choices if iteration == "latest" or row["title"] == iteration]
    if not matched:
        raise ToolFailure("ITERATION_NOT_FOUND", f"迭代 {iteration} 未找到 docx 需求文档")
    selected = max(matched, key=lambda row: row["title"])
    host = urlparse(root_url).hostname
    return {"iteration": selected["title"],
            "requirement_url": f"https://{host}/wiki/{selected['node_token']}",
            "title": selected["title"]}
