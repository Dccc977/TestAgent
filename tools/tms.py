"""用例平台适配：叶子目录查询、原生节点创建与重复发布保护。"""

import json
import time
from typing import Any

import httpx
from pydantic import ValidationError

from config import Settings
from models.schemas import TestCase
from tools.common import ToolFailure


_MARKER = "\n\n[test-agent:v1]"
_LEVEL = {"P0": "L0", "P1": "L1", "P2": "L2"}
_REVERSE_LEVEL = {value: key for key, value in _LEVEL.items()}
_ROOT_TYPES = ("PREPARE", "OPERATE", "RESULT")


class TmsPlatform:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        if not settings.TMS_TOKEN:
            raise ToolFailure("TMS_CONFIG_MISSING", "缺少 TMS_TOKEN")
        if not settings.TMS_API_BASE.startswith("https://"):
            raise ToolFailure("TMS_CONFIG_INVALID", "TMS_API_BASE 必须为 HTTPS 地址")

    @staticmethod
    def _directory_id(value: str) -> int:
        if not value.isdecimal() or int(value) <= 0:
            raise ToolFailure("TMS_DIRECTORY_INVALID", "用例平台 --project 必须为正整数叶子目录 ID")
        return int(value)

    def _request(
        self,
        client: httpx.Client,
        path: str,
        *,
        body: dict | None = None,
        params: dict | None = None,
        read: bool = True,
    ) -> Any:
        method = "GET" if body is None else "POST"
        retries = self.settings.HTTP_READ_RETRIES if read else 0
        url = self.settings.TMS_API_BASE.rstrip("/") + path
        headers = {"Authorization": self.settings.TMS_TOKEN}
        for attempt in range(retries + 1):
            try:
                response = client.request(method, url, headers=headers, json=body, params=params)
                if read and response.status_code in {429, 502, 503, 504} and attempt < retries:
                    time.sleep(min(0.25 * 2 ** attempt, 2))
                    continue
                response.raise_for_status()
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise ToolFailure("TMS_INVALID_RESPONSE", "用例平台返回非 JSON 响应") from exc
                if not isinstance(payload, dict) or isinstance(payload.get("code"), bool) or payload.get("code") not in (0, "0"):
                    raise ToolFailure("TMS_API_ERROR", "用例平台接口返回失败；请核对令牌、权限和目录")
                return payload.get("data")
            except httpx.RequestError:
                if attempt >= retries:
                    raise
                time.sleep(min(0.25 * 2 ** attempt, 2))
        raise AssertionError("unreachable")

    @staticmethod
    def _node_id(value: Any, what: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ToolFailure("TMS_SCHEMA_ERROR", f"用例平台 {what}缺少有效 id")
        return value

    @classmethod
    def _find_node(cls, node: dict, node_id: int) -> dict | None:
        if node.get("id") == node_id:
            return node
        for child in node.get("children") or []:
            if isinstance(child, dict):
                found = cls._find_node(child, node_id)
                if found:
                    return found
        return None

    @classmethod
    def _normalize(cls, node: dict, dir_name: str, development_smoke_ids: set[int]) -> dict:
        case_id = cls._node_id(node.get("id"), "用例")
        if node.get("type") != "CASE" or not isinstance(node.get("name"), str):
            raise ToolFailure("TMS_SCHEMA_ERROR", "平台用例节点格式错误")
        children = node.get("children")
        if not isinstance(children, list) or any(not isinstance(child, dict) for child in children):
            raise ToolFailure("TMS_SCHEMA_ERROR", "平台用例步骤格式错误")
        roots = {}
        for child in children:
            subtype = child.get("sub_type")
            if subtype in _ROOT_TYPES:
                if subtype in roots or child.get("type") != "STEP" or not isinstance(child.get("name"), str):
                    raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台固定步骤重复或格式错误")
                roots[subtype] = child
        prepare = roots.get("PREPARE", {}).get("name", "")
        operation = roots.get("OPERATE", {})
        result = roots.get("RESULT", {}).get("name", "")
        operation_children = operation.get("children", [])
        if not isinstance(operation_children, list) or any(not isinstance(step, dict) or step.get("type") != "STEP" or not isinstance(step.get("name"), str) for step in operation_children):
            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台操作子步骤格式错误")
        steps = [step["name"] for step in operation_children] or ([operation["name"]] if operation.get("name") else [])
        origin = None
        precondition = prepare
        if _MARKER in prepare:
            precondition, raw_origin = prepare.rsplit(_MARKER, 1)
            try:
                origin_payload = json.loads(raw_origin)
                if isinstance(origin_payload, dict) and "smoke" not in origin_payload:
                    origin_payload["smoke"] = origin_payload.get("priority") == "P0"
                origin = TestCase.model_validate(origin_payload)
            except (ValidationError, ValueError) as exc:
                raise ToolFailure("TMS_ORIGIN_INVALID", f"平台用例 {case_id} 的 Agent 溯源损坏；需人工核对") from exc
        is_smoke = case_id in development_smoke_ids
        title = node["name"]
        live_matches = False
        if origin:
            prefix = f"[{origin.case_id}] "
            live_matches = (title == prefix + origin.title and precondition == origin.precondition
                            and steps == origin.steps and result == origin.expected
                            and node.get("case_level") == _LEVEL[origin.priority])
            if title.startswith(prefix):
                title = title[len(prefix):]
        return {
            "case_id": origin.case_id if origin else f"TMS-{case_id}",
            "module": origin.module if origin else dir_name,
            "title": title,
            "precondition": precondition,
            "steps": steps,
            "expected": result,
            "priority": origin.priority if origin else _REVERSE_LEVEL.get(node.get("case_level")),
            "smoke": is_smoke,
            "type": origin.type if origin else None,
            "related_req": origin.related_req if origin else "",
            "related_code": origin.related_code if origin else [],
            "platform_id": case_id,
            "platform_backend": "tms",
            "agent_snapshot": origin.model_dump() if origin else None,
            "agent_content_matches": live_matches,
            "platform_name": node["name"],
        }

    def _development_smoke_plan_id(self, client: httpx.Client, story_id: int) -> int:
        plans = self._request(
            client, "/v1/plans/list", params={"story_id": story_id}
        )
        if not isinstance(plans, list) or any(not isinstance(item, dict) for item in plans):
            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台执行计划列表格式错误")
        matches = [item for item in plans if item.get("type") == "DEVELOP_SMOKE"]
        if len(matches) != 1:
            raise ToolFailure("TMS_DEVELOPMENT_SMOKE_PLAN_MISSING", "用例平台研发冒烟执行计划不存在或重复")
        return self._node_id(matches[0].get("id"), "研发冒烟执行计划")

    def _development_smoke_ids(self, client: httpx.Client, plan_id: int) -> set[int]:
        selected = self._request(
            client,
            f"/v1/plans/{plan_id}/cases",
            params={"plan_id": plan_id},
        )
        selected_cases = selected.get("case_list") if isinstance(selected, dict) else None
        if (not isinstance(selected_cases, list)
                or any(not isinstance(item, dict) for item in selected_cases)):
            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台研发冒烟用例列表格式错误")
        return {self._node_id(item.get("id"), "研发冒烟用例") for item in selected_cases}

    def _list_with_client(self, client: httpx.Client, directory_id: int) -> list[dict]:
        data = self._request(client, "/v1/folders/children", body={"id": directory_id})
        if not isinstance(data, dict) or data.get("type") != "DIR" or data.get("id") != directory_id:
            raise ToolFailure("TMS_DIRECTORY_INVALID", "用例平台返回目录与请求不一致")
        story_id = data.get("story_id")
        case_container = data
        if isinstance(story_id, int) and story_id > 0:
            story_tree = self._request(
                client, "/v1/stories/tree", body={"story_id": story_id}
            )
            if not isinstance(story_tree, dict):
                raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台需求用例树格式错误")
            case_container = self._find_node(story_tree, directory_id) or {}
            if not case_container:
                raise ToolFailure("TMS_DIRECTORY_INVALID", "用例平台需求用例树缺少目标目录")
        children = case_container.get("children")
        if not isinstance(children, list):
            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台目录子节点格式错误")
        if any(child.get("type") == "DIR" for child in children if isinstance(child, dict)):
            raise ToolFailure("TMS_DIRECTORY_NOT_LEAF", "请选择叶子目录 ID；当前目录含子目录")
        if any(not isinstance(child, dict) or child.get("type") != "CASE" for child in children):
            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台目录包含未知节点")
        development_smoke_ids: set[int] = set()
        if isinstance(story_id, int) and story_id > 0:
            development_smoke_ids = self._development_smoke_ids(
                client, self._development_smoke_plan_id(client, story_id)
            )
        seen = set()
        cases = []
        for child in children:
            if isinstance(story_id, int) and story_id > 0:
                if child.get("story_id") != story_id or child.get("category") != "STORY":
                    continue
            elif child.get("story_id") is not None or child.get("category") == "STORY":
                continue
            item = self._normalize(child, str(data.get("name") or ""), development_smoke_ids)
            if item["platform_id"] in seen:
                raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台返回重复用例 ID")
            seen.add(item["platform_id"])
            cases.append(item)
        return cases

    def list_cases(self, project_id: str) -> list[dict]:
        directory_id = self._directory_id(project_id)
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS,
                          trust_env=self.settings.HTTP_TRUST_ENV) as client:
            return self._list_with_client(client, directory_id)

    def create_cases(self, cases: list[TestCase], project_id: str) -> str:
        return self._create_cases_unchecked(cases, project_id)

    def _create_cases_unchecked(self, cases: list[TestCase], project_id: str) -> str:
        directory_id = self._directory_id(project_id)
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS,
                          trust_env=self.settings.HTTP_TRUST_ENV) as client:
            existing = self._list_with_client(client, directory_id)
            directory = self._request(client, "/v1/folders/children", body={"id": directory_id})
            story_id = directory.get("story_id") if isinstance(directory, dict) else None
            if any(case.smoke for case in cases) and (not isinstance(story_id, int) or story_id <= 0):
                raise ToolFailure("TMS_STORY_REQUIRED", "设置研发冒烟要求目标叶子目录已关联需求 story_id")
            pending = []
            skipped = []
            for case in cases:
                name = f"[{case.case_id}] {case.title}"
                matches = [item for item in existing if item["case_id"] == case.case_id or item["platform_name"] == name
                           or item["platform_name"].startswith(f"[{case.case_id}] ")]
                if matches:
                    if len(matches) != 1 or matches[0]["agent_snapshot"] != case.model_dump() or not matches[0]["agent_content_matches"]:
                        raise ToolFailure("TMS_CASE_CONFLICT", f"用例编号 {case.case_id} 在用例平台已存在且内容不同；请人工核对")
                    skipped.append({"case_id": case.case_id, "id": matches[0]["platform_id"]})
                else:
                    pending.append(case)
            created = []
            if pending:
                user = self._request(client, "/v1/users/me")
                if not isinstance(user, dict) or not isinstance(user.get("name"), str):
                    raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台当前用户信息格式错误")
                owner_id = user.get("id")
                if isinstance(owner_id, bool) or not isinstance(owner_id, (str, int)) or not str(owner_id).strip():
                    raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台当前用户缺少有效 id")
            for case in pending:
                try:
                    node = self._request(client, "/v1/cases/add", read=False, body={
                        "parent_id": directory_id, "name": f"[{case.case_id}] {case.title}",
                        "story_id": story_id,
                        "case_level": _LEVEL[case.priority], "owner_id": owner_id, "owner_name": user["name"],
                    })
                    if not isinstance(node, dict):
                        raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台创建用例响应缺少节点")
                    new_id = self._node_id(node.get("id"), "新用例")
                    initialized = self._request(client, "/v1/steps/initialize", read=False, body={
                        "parent_id": new_id, "story_id": story_id,
                    })
                    roots = initialized.get("init_step_nodes") if isinstance(initialized, dict) else None
                    if not isinstance(roots, list) or len(roots) != 3:
                        raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台初始化固定步骤响应不完整")
                    by_type = {root.get("sub_type"): root for root in roots if isinstance(root, dict)}
                    if set(by_type) != set(_ROOT_TYPES):
                        raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台固定步骤类型不完整")
                    names = {
                        "PREPARE": case.precondition + _MARKER + case.model_dump_json(),
                        "OPERATE": "操作步骤",
                        "RESULT": case.expected,
                    }
                    for subtype in _ROOT_TYPES:
                        self._request(client, "/v1/steps/rename", read=False, body={
                            "id": self._node_id(by_type[subtype].get("id"), "固定步骤"),
                            "name": names[subtype], "story_id": story_id,
                        })
                    operation_id = by_type["OPERATE"]["id"]
                    for step in case.steps:
                        step_node = self._request(client, "/v1/steps/add", read=False, body={
                            "parent_id": operation_id, "name": step, "story_id": story_id,
                        })
                        if not isinstance(step_node, dict):
                            raise ToolFailure("TMS_SCHEMA_ERROR", "用例平台创建步骤响应缺少节点")
                        self._node_id(step_node.get("id"), "新步骤")
                    created.append({"case_id": case.case_id, "id": new_id})
                except (httpx.HTTPError, ToolFailure) as exc:
                    detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else (
                        "网络异常" if isinstance(exc, httpx.RequestError) else str(exc))
                    receipt = json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
                    raise ToolFailure("TMS_PARTIAL_WRITE", f"{case.case_id} 写入未完成或状态未知（{detail}）；已停止后续写入，请核对用例平台；回执：{receipt}") from exc
            receipts = {item["case_id"]: item["id"] for item in skipped + created}
            input_ids = set(receipts.values())
            existing_smoke_ids: set[int] = set()
            plan_id = None
            if isinstance(story_id, int) and story_id > 0:
                plan_id = self._development_smoke_plan_id(client, story_id)
                existing_smoke_ids = self._development_smoke_ids(client, plan_id)
            desired_smoke_ids = (existing_smoke_ids - input_ids) | {
                receipts[case.case_id] for case in cases if case.smoke
            }
            if plan_id is not None:
                try:
                    self._request(
                        client,
                        f"/v1/plans/{plan_id}/cases",
                        read=False,
                        body={"case_ids": sorted(desired_smoke_ids)},
                    )
                except (httpx.HTTPError, ToolFailure) as exc:
                    detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else (
                        "网络异常" if isinstance(exc, httpx.RequestError) else str(exc)
                    )
                    receipt = json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
                    raise ToolFailure(
                        "TMS_DEVELOPMENT_SMOKE_WRITE_FAILED",
                        f"研发冒烟设置失败（{detail}）；用例写入状态请按回执核对：{receipt}",
                    ) from exc
            if created or cases:
                try:
                    verified = self._list_with_client(client, directory_id)
                    by_id = {item["platform_id"]: item for item in verified}
                    for case in cases:
                        item = by_id.get(receipts[case.case_id])
                        if (not item or item["agent_snapshot"] != case.model_dump()
                                or not item["agent_content_matches"] or item["smoke"] != case.smoke):
                            raise ToolFailure("TMS_READBACK_MISMATCH", f"用例 {case.case_id} 回读内容不一致")
                except (httpx.HTTPError, ToolFailure) as exc:
                    detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else (
                        "网络异常" if isinstance(exc, httpx.RequestError) else str(exc))
                    receipt = json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
                    raise ToolFailure("TMS_READBACK_FAILED", f"用例平台写入后回读未通过（{detail}）；请核对平台；回执：{receipt}") from exc
        smoke_count = sum(1 for case in cases if case.smoke)
        return (
            f"用例平台目录 {directory_id}：新建 {len(created)} 条，跳过已发布 {len(skipped)} 条，"
            f"研发冒烟 {smoke_count} 条；回执："
            + json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
        )
