"""云效 Testhub OAPI：个人令牌、用例库分页查询和逐条创建。"""

import json
import re
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from config import Settings
from models.schemas import TestCase
from tools.common import ToolFailure


_MARKER = "[test-agent:v1] "
_FIELD_ROLES = {"priority", "type", "module", "case_id", "related_req", "related_code"}


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _plain(value: str) -> str:
    return "\n".join(line.strip() for line in value.replace("\r\n", "\n").splitlines() if line.strip())


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效文本字段类型错误")
    # TEXT 也返回 HTML；只解析实际富文本，避免把比较符误认成标签。
    if re.search(r"</?(?:article|p|div|br|span|ul|ol|li|table|tr|td|b|strong)\b", value, re.I):
        parser = _TextParser()
        parser.feed(value)
        value = "".join(parser.parts)
    return _plain(value)


def _split_annotation(precondition: str) -> tuple[str, TestCase | None]:
    # 编辑器可能合并段落；JSON 的标题/需求也可能包含标记文字。
    markers = list(re.finditer(re.escape(_MARKER.rstrip()), precondition))
    if not markers:
        return precondition, None
    valid = []
    for marker in markers:
        tail = precondition[marker.end():].lstrip()
        try:
            data, end = json.JSONDecoder().raw_decode(tail)
            if isinstance(data, dict) and "smoke" not in data:
                data["smoke"] = data.get("priority") == "P0"
            case = TestCase.model_validate(data)
        except (ValidationError, ValueError):
            continue
        valid.append((marker.start(), tail[end:], case))
    if len(valid) != 1:
        raise ToolFailure("YUNXIAO_ANNOTATION_INVALID", "云效用例的 [test-agent:v1] 溯源记录损坏或存在多个记录；人工核对编号后修复，禁止重复创建")
    start, remainder, case = valid[0]
    # 人工追加的说明仍是当前前置条件，不能丢弃或让原编号失效。
    return _plain(precondition[:start] + "\n" + remainder), case


class YunxiaoPlatform:
    def __init__(self, settings: Settings):
        self.settings = settings

    def collection_url(self, repo_id: str) -> str:
        settings = self.settings
        parsed = urlsplit(settings.YUNXIAO_API_BASE)
        try:
            parsed.port
        except ValueError as exc:
            raise ToolFailure("YUNXIAO_CONFIG_INVALID", "YUNXIAO_API_BASE 端口无效") from exc
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ToolFailure("YUNXIAO_CONFIG_INVALID", "YUNXIAO_API_BASE 须为 HTTPS 服务接入点，不含路径或凭据")
        if not settings.YUNXIAO_TOKEN.strip():
            raise ToolFailure("YUNXIAO_CONFIG_MISSING", "缺少 YUNXIAO_TOKEN；请填个人访问令牌")
        if not repo_id.strip() or repo_id.strip() in {".", ".."}:
            raise ToolFailure("INVALID_PROJECT", "云效 --project 须为测试用例库 ID")
        path = "/oapi/v1/testhub"
        if settings.YUNXIAO_EDITION == "center":
            if not settings.YUNXIAO_ORGANIZATION_ID.strip() or settings.YUNXIAO_ORGANIZATION_ID.strip() in {".", ".."}:
                raise ToolFailure("YUNXIAO_CONFIG_MISSING", "中心版缺少 YUNXIAO_ORGANIZATION_ID")
            path += "/organizations/" + quote(settings.YUNXIAO_ORGANIZATION_ID.strip(), safe="")
        return settings.YUNXIAO_API_BASE.rstrip("/") + path + "/testRepos/" + quote(repo_id.strip(), safe="") + "/testcases"

    def _request(self, client, method, url, *, read=False, **kwargs) -> httpx.Response:
        retries = self.settings.HTTP_READ_RETRIES if read else 0
        for attempt in range(retries + 1):
            try:
                response = client.request(method, url, headers={"x-yunxiao-token": self.settings.YUNXIAO_TOKEN}, **kwargs)
                if read and response.status_code in {429, 502, 503, 504} and attempt < retries:
                    time.sleep(min(0.25 * 2 ** attempt, 2))
                    continue
                response.raise_for_status()
                return response
            except httpx.RequestError:
                if attempt >= retries:
                    raise
                time.sleep(min(0.25 * 2 ** attempt, 2))
        raise AssertionError("unreachable")

    @staticmethod
    def _json(response):
        try:
            payload = response.json()
        except ValueError as exc:
            raise ToolFailure("YUNXIAO_INVALID_RESPONSE", "云效返回非 JSON 响应") from exc
        if isinstance(payload, dict):
            for key in ("code", "Code", "errorCode", "ErrorCode"):
                if key in payload and isinstance(payload[key], bool):
                    raise ToolFailure("YUNXIAO_INVALID_RESPONSE", "云效业务码类型无效")
                if key in payload and payload[key] not in (None, "", 0, "0", 200, "200"):
                    raise ToolFailure("YUNXIAO_API_ERROR", "云效返回业务错误；核对权限和字段配置")
            if "success" in payload and not isinstance(payload["success"], bool):
                raise ToolFailure("YUNXIAO_INVALID_RESPONSE", "云效 success 类型无效")
            if payload.get("success") is False or payload.get("error") or payload.get("errors"):
                raise ToolFailure("YUNXIAO_API_ERROR", "云效返回业务错误；核对权限和字段配置")
        return payload

    @staticmethod
    def _header_int(response, name, *, minimum=0):
        value = response.headers.get(name)
        if value is None or value == "":
            return None
        if not re.fullmatch(r"[0-9]+", value) or int(value) < minimum:
            raise ToolFailure("YUNXIAO_PAGINATION", f"云效分页头 {name} 无效")
        return int(value)

    def list_cases(self, repo_id: str) -> list[dict]:
        url = self.collection_url(repo_id) + ":search"
        rows: list[dict] = []
        seen_ids: set[str] = set()
        total = total_pages = None
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS) as client:
            for page in range(1, self.settings.PLATFORM_MAX_PAGES + 1):
                response = self._request(client, "POST", url, read=True, json={
                    "page": page, "perPage": self.settings.YUNXIAO_PAGE_SIZE,
                    "orderBy": "gmtCreate", "sort": "asc",
                })
                payload = self._json(response)
                if not isinstance(payload, list):
                    raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效查询响应须为用例数组")
                current = self._header_int(response, "x-page", minimum=1)
                size = self._header_int(response, "x-per-page", minimum=1) or self.settings.YUNXIAO_PAGE_SIZE
                following = self._header_int(response, "x-next-page")
                page_total = self._header_int(response, "x-total")
                page_count = self._header_int(response, "x-total-pages")
                if current is not None and current != page or len(payload) > size:
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效返回页号或每页条数不一致")
                if (total is not None and page_total is not None and total != page_total
                        or total_pages is not None and page_count is not None and total_pages != page_count):
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效分页期间总量变化，请重新查询")
                total = page_total if page_total is not None else total
                total_pages = page_count if page_count is not None else total_pages
                for row in payload:
                    case = self.normalize_case(row)
                    if case["platform_id"] in seen_ids:
                        raise ToolFailure("YUNXIAO_PAGINATION", "云效分页出现重复用例，拒绝不完整数据")
                    seen_ids.add(case["platform_id"])
                    rows.append(case)
                if following not in (None, 0, page + 1):
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效下一页重复或跳页")
                more = following == page + 1 or total_pages is not None and page < total_pages or total is not None and len(rows) < total
                if more:
                    if not payload or following == 0 or total_pages is not None and page >= total_pages:
                        raise ToolFailure("YUNXIAO_PAGINATION", "云效分页标记与总量矛盾")
                    continue
                if total is not None and len(rows) != total:
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效 total 与累计用例数不一致")
                if total_pages is not None and page > max(total_pages, 1):
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效总页数不一致")
                if following is None and total is None and total_pages is None and len(payload) >= size:
                    raise ToolFailure("YUNXIAO_PAGINATION", "云效满页响应缺少分页头，拒绝不完整覆盖数据")
                return rows
        raise ToolFailure("YUNXIAO_PAGINATION", "云效查询超过 PLATFORM_MAX_PAGES，拒绝不完整数据")

    def normalize_case(self, row: Any) -> dict:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效用例缺少有效 id")
        if not isinstance(row.get("subject", ""), str):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效 subject 须为文本")
        title = row.get("subject", "").strip()
        precondition, origin = _split_annotation(_text(row.get("preCondition")))
        details = row.get("testSteps") if row.get("testSteps") is not None else {}
        if not isinstance(details, dict):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效 testSteps 须为对象")
        content = details.get("content") if details.get("content") is not None else []
        if not isinstance(content, list) or any(not isinstance(item, dict) for item in content):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效步骤条目须为数组")
        if details.get("contentType", "TEXT") == "TABLE":
            steps = [_text(item.get("step")) for item in content]
            expected = "\n".join(filter(None, (_text(item.get("expected")) for item in content)))
        elif details.get("contentType", "TEXT") == "TEXT":
            first = content[0] if content else {}
            step_text = _text(details.get("stepContent", first.get("step")))
            steps = step_text.splitlines() if step_text else []
            expected = _text(details.get("expectedResult", first.get("expected")))
        else:
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效步骤格式须为 TEXT 或 TABLE")
        live_matches = bool(origin and title == origin.title and precondition == _plain(origin.precondition)
                            and _plain("\n".join(steps)) == _plain("\n".join(origin.steps)) and expected == _plain(origin.expected))
        directory = row.get("directory") if row.get("directory") is not None else {}
        if not isinstance(directory, dict) or not isinstance(row.get("customCode", ""), (str, type(None))):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效目录或用例编号格式错误")
        result = {
            "case_id": origin.case_id if origin else row.get("customCode") or "YUNXIAO-" + row["id"],
            "module": origin.module if origin else _text(directory.get("name")),
            "title": title, "precondition": origin.precondition if live_matches else precondition,
            "steps": origin.steps if live_matches else steps,
            "expected": origin.expected if live_matches else expected, "priority": origin.priority if origin else None,
            "smoke": origin.smoke if origin else False,
            "type": origin.type if origin else None, "related_req": origin.related_req if origin else "",
            "related_code": origin.related_code if origin else [], "platform_id": row["id"],
            "platform_backend": "yunxiao",
        }
        fields = row.get("customFieldValues") if row.get("customFieldValues") is not None else []
        if not isinstance(fields, list):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效 customFieldValues 须为数组")
        field_map = self.settings.YUNXIAO_FIELD_MAP
        # 已配置的原生字段被清空或从响应省略时，不回退为旧溯源值。
        for role in field_map:
            if role == "related_code":
                result[role] = []
            elif role == "related_req":
                result[role] = ""
            elif role == "case_id":
                result["native_case_id"] = ""
            elif role in {"priority", "type", "module"}:
                result[role] = None
        for field in fields:
            if (not isinstance(field, dict) or not isinstance(field.get("values", []), list)
                    or any(not isinstance(value, dict) for value in field.get("values", []))):
                raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效自定义字段格式错误")
            for role in _FIELD_ROLES:
                names = {"priority": {"优先级", "用例等级"}, "type": {"用例类型"}, "module": {"模块"}}.get(role, set())
                matches = field.get("fieldId") == field_map[role] if role in field_map else field.get("fieldName") in names
                if matches:
                    values = field.get("values", [])
                    identifiers = [value.get("identifier") for value in values]
                    current_values = [str(value.get("displayValue") or value.get("identifier") or "") for value in values]
                    display = "/".join(current_values)
                    mapped = next((name for name, raw in self.settings.YUNXIAO_OPTION_MAP.get(role, {}).items()
                                   if raw == identifiers or len(identifiers) == 1 and raw == identifiers[0]), None)
                    if role == "case_id":
                        # 用原 Agent 编号查重；原生编号变动另行展示。
                        result["native_case_id"] = mapped or display
                        if not origin and display:
                            result["case_id"] = mapped or display
                    elif role == "related_code":
                        result[role] = [value for value in current_values if value]
                    elif role == "related_req":
                        result[role] = mapped or display
                    else:
                        result[role] = mapped or display or None
        if origin:
            for role, field_id in field_map.items():
                if role not in _FIELD_ROLES:
                    continue
                expected_value = getattr(origin, role)
                if isinstance(expected_value, str):
                    expected_value = self.settings.YUNXIAO_OPTION_MAP.get(role, {}).get(expected_value, expected_value)
                match = next((field for field in fields if field.get("fieldId") == field_id), {})
                values = match.get("values", [])
                identifiers = [value.get("identifier") for value in values]
                displays = [value.get("displayValue") for value in values]
                accepted = expected_value in (identifiers, displays)
                if expected_value == "" and not values:
                    accepted = True
                if len(values) == 1:
                    accepted = accepted or expected_value in (identifiers[0], displays[0])
                live_matches = live_matches and accepted
            result["agent_snapshot"] = origin.model_dump()
            result["agent_content_matches"] = live_matches
        return result

    def field_config(self, repo_id: str) -> list[dict]:
        url = self.collection_url(repo_id) + "/fields"
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS) as client:
            payload = self._json(self._request(client, "GET", url, read=True))
        if not isinstance(payload, list) or any(not isinstance(field, dict) or not field.get("id") for field in payload):
            raise ToolFailure("YUNXIAO_SCHEMA_ERROR", "云效字段配置须为包含 id 的数组")
        return payload

    def create_payload(self, case: TestCase) -> dict:
        field_map = self.settings.YUNXIAO_FIELD_MAP
        if set(field_map) - _FIELD_ROLES or any(not value.strip() for value in field_map.values()) or len(set(field_map.values())) != len(field_map):
            raise ToolFailure("YUNXIAO_FIELD_MAPPING", "字段映射仅支持 priority/type/module/case_id/related_req/related_code，ID 须非空且唯一")
        fields = {}
        for role, field_id in field_map.items():
            value = getattr(case, role)
            options = self.settings.YUNXIAO_OPTION_MAP.get(role, {})
            if role in {"priority", "type"} and (value not in options or not options[value]):
                raise ToolFailure("YUNXIAO_FIELD_MAPPING", f"YUNXIAO_OPTION_MAP 缺少 {role}={value} 的实际选项值")
            fields[field_id] = options.get(value, value) if isinstance(value, str) else value
        payload = {
            "subject": case.title, "preConditionFormat": "TEXT",
            "preCondition": case.precondition + "\n\n" + _MARKER + case.model_dump_json(),
            "testSteps": {"contentType": "TEXT", "stepContent": "\n".join(case.steps), "expectedResult": case.expected},
        }
        if fields:
            payload["customFieldValues"] = fields
        if self.settings.YUNXIAO_DIRECTORY_ID:
            payload["directoryId"] = self.settings.YUNXIAO_DIRECTORY_ID
        if self.settings.YUNXIAO_ASSIGNED_TO:
            payload["assignedTo"] = self.settings.YUNXIAO_ASSIGNED_TO
        # 创建前确保记录可被唯一识别，避免把歧义溯源写入整个用例库。
        _split_annotation(_plain(payload["preCondition"]))
        try:
            json.dumps(payload, allow_nan=False)
        except (ValueError, TypeError) as exc:
            raise ToolFailure("YUNXIAO_FIELD_MAPPING", "云效字段映射包含无效 JSON 值") from exc
        return payload

    def create_cases(self, cases: list[TestCase], repo_id: str) -> str:
        url = self.collection_url(repo_id)
        # 整批先校验映射、读取完整已有数据，避免配置错误造成半批写入。
        payloads = [self.create_payload(case) for case in cases]
        existing = self.list_cases(repo_id)
        pending = []
        skipped = []
        for case, payload in zip(cases, payloads):
            matches = [item for item in existing if item["case_id"] == case.case_id]
            if matches:
                if len(matches) != 1 or matches[0].get("agent_snapshot") != case.model_dump() or not matches[0].get("agent_content_matches"):
                    raise ToolFailure("YUNXIAO_CASE_CONFLICT", f"用例编号 {case.case_id} 已存在且内容不同；先核对云效，禁止自动覆盖")
                skipped.append({"case_id": case.case_id, "id": matches[0]["platform_id"]})
            else:
                pending.append((case, payload))
        created: list[dict] = []
        with httpx.Client(timeout=self.settings.HTTP_TIMEOUT_SECONDS) as client:
            for case, payload in pending:
                try:
                    response = self._request(client, "POST", url, json=payload)
                    result = self._json(response)
                    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"].strip():
                        raise ToolFailure("YUNXIAO_INVALID_RESPONSE", "云效创建响应缺少 id")
                    if any(item["id"] == result["id"] for item in created + skipped):
                        raise ToolFailure("YUNXIAO_INVALID_RESPONSE", "云效创建返回重复 id")
                    created.append({"case_id": case.case_id, "id": result["id"]})
                except (httpx.HTTPStatusError, httpx.RequestError, ToolFailure) as exc:
                    if isinstance(exc, httpx.HTTPStatusError):
                        detail = f"HTTP {exc.response.status_code}"
                        unknown = exc.response.status_code >= 500 or exc.response.status_code == 408
                    else:
                        detail = "网络异常" if isinstance(exc, httpx.RequestError) else str(exc)
                        unknown = isinstance(exc, httpx.RequestError) or getattr(exc, "code", "") == "YUNXIAO_INVALID_RESPONSE"
                    receipt = json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
                    status = "写入状态未知；核对云效后再发布" if unknown else "创建失败"
                    raise ToolFailure("YUNXIAO_PARTIAL_WRITE", f"{case.case_id} {status}（{detail}）；已停止后续写入；回执：{receipt}") from exc
        return f"云效用例库 {repo_id}：新建 {len(created)} 条，跳过已发布 {len(skipped)} 条；回执：" + json.dumps({"created": created, "skipped": skipped}, ensure_ascii=False)
