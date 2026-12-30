"""测试平台查询和发布入口；支持自研平台、云效 Testhub。"""

import json
import hashlib
from typing import Any

import httpx
from agents import RunContextWrapper, function_tool
from pydantic import ValidationError

from config import get_settings
from models.schemas import TestCase, TestCaseList
from tools.common import ToolFailure, invoke_tool, request_json
from tools.yunxiao import YunxiaoPlatform
from tools.tms import TmsPlatform
from utils.context import AgentContext


_MOCK_TEST_CASES = [
    TestCase(
        case_id="TC-LOGIN-001",
        module="用户认证",
        title="使用正确手机号和密码登录",
        precondition="用户账号已注册且状态正常",
        steps=["打开登录页", "输入正确手机号和密码", "点击登录按钮"],
        expected="登录成功并进入首页",
        priority="P0",
        smoke=True,
        type="功能",
        related_req="用户登录注册 PRD",
        related_code=["src/auth/login.py"],
    ),
    TestCase(
        case_id="TC-LOGIN-002",
        module="用户认证",
        title="连续五次输入错误密码后锁定账号",
        precondition="用户账号已注册且未被锁定",
        steps=["打开登录页", "连续五次输入错误密码并提交"],
        expected="账号锁定 15 分钟并展示剩余锁定时间",
        priority="P0",
        smoke=True,
        type="安全",
        related_req="用户登录注册 PRD",
        related_code=["src/auth/risk_control.py"],
    ),
    TestCase(
        case_id="TC-REGISTER-001",
        module="用户注册",
        title="使用有效验证码完成手机号注册",
        precondition="手机号尚未注册且已收到有效验证码",
        steps=["输入手机号和验证码", "设置符合规则的密码", "同意协议并提交"],
        expected="注册成功、自动登录并进入首页",
        priority="P1",
        smoke=False,
        type="功能",
        related_req="用户登录注册 PRD",
        related_code=["src/auth/register.py"],
    ),
]


class PlatformWriteError(RuntimeError):
    """平台写入失败，供应用层转换为非零退出。"""


def _write_failure(message: str, *, raise_on_error: bool) -> str:
    if raise_on_error:
        raise PlatformWriteError(message)
    return message


def _authorization_headers(token: str) -> dict[str, str]:
    """根据平台令牌构造请求头。"""
    return {"Authorization": f"Bearer {token}"} if token else {}


def _parse_test_cases(cases_json: str) -> list[TestCase]:
    """解析并校验数组或 TestCaseList 结构的测试用例 JSON。"""
    payload: Any = json.loads(cases_json)
    if isinstance(payload, list):
        return TestCaseList(cases=payload).cases
    if isinstance(payload, dict):
        return TestCaseList.model_validate(payload).cases
    raise ValueError("顶层 JSON 必须是用例数组或包含 cases 字段的对象")


def _platform_url(base: str, path: str) -> str:
    if not base or not path.startswith('/') or path.startswith('//') or '?' in path or '#' in path:
        raise ToolFailure("PLATFORM_CONFIG_INVALID", "平台地址或接口路径无效；路径必须以单个 / 开头")
    return base.rstrip('/') + path


def _check_business_result(payload: Any, *, require_success: bool = False) -> None:
    if isinstance(payload, dict):
        code = payload.get('code')
        if payload.get("success") is False or ("code" in payload and (isinstance(code, bool) or code not in (0, "0", 200, "200"))) or payload.get('error') or payload.get('errors'):
            raise ToolFailure("PLATFORM_API_ERROR", "平台返回业务失败；请核对接口响应和字段映射")
        if 'success' in payload and not isinstance(payload['success'], bool):
            raise ToolFailure("INVALID_RESPONSE", "平台 success 字段须为布尔值")
        if payload.get('failed_count', 0):
            raise ToolFailure("PLATFORM_PARTIAL_WRITE", "平台报告部分写入失败；核对平台后再重试")
        if require_success and payload.get('success') is not True and 'code' not in payload:
            raise ToolFailure("INVALID_RESPONSE", "平台写入响应缺少明确成功标志 success=true 或 code=0/200")
        if isinstance(payload.get('data'), dict):
            _check_business_result(payload['data'])


def _extract_cases(payload: Any) -> list[TestCase]:
    _check_business_result(payload)
    data = payload
    for _ in range(4):
        if isinstance(data, list):
            try:
                # 平台允许附加数据库 ID 等字段；生成输出仍严格拒绝多余字段。
                fields = TestCase.model_fields
                cases = []
                for item in data:
                    values = {key: value for key, value in item.items() if key in fields}
                    if "smoke" not in values:
                        values["smoke"] = values.get("priority") == "P0"
                    cases.append(TestCase.model_validate(values))
                return TestCaseList(cases=cases).cases
            except (ValidationError, AttributeError, TypeError) as exc:
                raise ToolFailure("PLATFORM_SCHEMA_ERROR", "平台用例字段不符合 TestCase Schema；请在 tools/platform.py 映射字段") from exc
        if not isinstance(data, dict):
            break
        _check_business_result(data)
        for key in ("cases", "items", "data"):
            if key in data:
                data = data[key]
                break
        else:
            break
    raise ToolFailure("PLATFORM_SCHEMA_ERROR", "平台查询响应须为数组或 cases/items/data 包装")


def _page_metadata(payload: Any) -> dict[str, Any]:
    """分页标识可位于顶层或 data 包装内。"""
    metadata: dict[str, Any] = {}
    value = payload
    for _ in range(4):
        if not isinstance(value, dict):
            break
        for key in ('has_more', 'next_page_token', 'total'):
            if key in value:
                metadata[key] = value[key]
        value = next((value[key] for key in ('cases', 'items', 'data') if key in value), None)
    return metadata


def get_existing_testcases_value(project_id: str, *, context: AgentContext | None = None) -> str:
    """查询并校验平台用例；缺配置不自动切换 Mock。"""
    context = context or AgentContext(config=get_settings())
    settings = context.config
    if not project_id.strip():
        raise ToolFailure("INVALID_PROJECT", "project_id 不能为空")
    if context.enable_mock:
        cases = _MOCK_TEST_CASES
    elif settings.PLATFORM_BACKEND == "yunxiao":
        serialized = [
            {key: value for key, value in case.items() if key not in {"agent_snapshot", "agent_content_matches"}}
            for case in YunxiaoPlatform(settings).list_cases(project_id)
        ]
        context.existing_cases[project_id] = serialized
        return json.dumps(serialized, ensure_ascii=False, indent=2)
    elif settings.PLATFORM_BACKEND == "tms":
        serialized = TmsPlatform(settings).list_cases(project_id)
        context.existing_cases[project_id] = serialized
        return json.dumps(serialized, ensure_ascii=False, indent=2)
    else:
        if not settings.PLATFORM_API_BASE or not settings.PLATFORM_TOKEN:
            raise ToolFailure("PLATFORM_CONFIG_MISSING", "缺少 PLATFORM_API_BASE 或 PLATFORM_TOKEN；演示请显式使用 --mock")
        with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS) as client:
            cases = []
            seen_tokens: set[str] = set()
            params = {"project_id": project_id}
            for _ in range(settings.PLATFORM_MAX_PAGES):
                payload = request_json(
                    client, "GET", _platform_url(settings.PLATFORM_API_BASE, settings.PLATFORM_QUERY_PATH),
                    params=params, headers=_authorization_headers(settings.PLATFORM_TOKEN),
                    retries=settings.HTTP_READ_RETRIES,
                )
                cases.extend(_extract_cases(payload))
                metadata = _page_metadata(payload)
                token = metadata.get('next_page_token')
                if not metadata.get('has_more') and not token:
                    total = metadata.get('total')
                    if total is not None and int(total) != len(cases):
                        raise ToolFailure("PLATFORM_PAGINATION", "平台 total 与已获取用例数不一致；请映射实际分页协议")
                    break
                if not isinstance(token, str) or not token or token in seen_tokens:
                    raise ToolFailure("PLATFORM_PAGINATION", "平台分页 token 缺失或重复，拒绝使用不完整覆盖数据")
                seen_tokens.add(token)
                params[settings.PLATFORM_PAGE_TOKEN_PARAM] = token
            else:
                raise ToolFailure("PLATFORM_PAGINATION", "平台查询超过最大页数，拒绝使用不完整覆盖数据")
        cases = TestCaseList(cases=cases).cases
    serialized = [case.model_dump() for case in cases]
    context.existing_cases[project_id] = serialized
    return json.dumps(serialized, ensure_ascii=False, indent=2)


def write_testcases_to_platform(
    cases_json: str,
    project_id: str,
    *,
    raise_on_error: bool = False,
    context: AgentContext | None = None,
) -> str:
    """将测试用例批量写入自研平台。

    Args:
        cases_json: JSON 格式的用例数组字符串，也支持包含 cases 字段的对象。
        project_id: 项目 ID。

    Returns:
        写入或预览结果信息；校验或请求失败时返回可读错误信息。
    """
    try:
        cases = _parse_test_cases(cases_json)
    except json.JSONDecodeError as exc:
        return _write_failure(
            "测试用例校验失败：JSON 格式错误，"
            f"第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}",
            raise_on_error=raise_on_error,
        )
    except ValidationError as exc:
        return _write_failure(
            f"测试用例校验失败：\n{exc}",
            raise_on_error=raise_on_error,
        )
    except (TypeError, ValueError) as exc:
        return _write_failure(
            f"测试用例校验失败：{exc}",
            raise_on_error=raise_on_error,
        )
    except Exception as exc:
        return _write_failure(
            f"测试用例校验失败：{exc}",
            raise_on_error=raise_on_error,
        )

    try:
        context = context or AgentContext(config=get_settings())
        settings = context.config
        if not project_id.strip():
            raise ToolFailure("INVALID_PROJECT", "project_id 不能为空")
        if not cases:
            raise ToolFailure("EMPTY_CASES", "没有可写入的测试用例")
        titles = "\n".join(f"- {case.title}" for case in cases) or "（无用例）"

        if not settings.ENABLE_AUTO_WRITE:
            return f"[预览模式] 以下 {len(cases)} 条用例未实际写入：\n{titles}"

        if context.enable_mock:
            return f"[Mock] 已模拟向项目 {project_id} 写入 {len(cases)} 条用例"
        if settings.PLATFORM_BACKEND == "yunxiao":
            return YunxiaoPlatform(settings).create_cases(cases, project_id)
        if settings.PLATFORM_BACKEND == "tms":
            return TmsPlatform(settings).create_cases(cases, project_id)
        if not settings.PLATFORM_API_BASE or not settings.PLATFORM_TOKEN:
            raise ToolFailure("PLATFORM_CONFIG_MISSING", "缺少 PLATFORM_API_BASE 或 PLATFORM_TOKEN")

        request_body = {
            "project_id": project_id,
            "cases": [case.model_dump() for case in cases],
        }
        canonical = json.dumps(request_body, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        headers = _authorization_headers(settings.PLATFORM_TOKEN)
        headers["Idempotency-Key"] = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
        with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS) as client:
            payload = request_json(
                client, "POST", _platform_url(settings.PLATFORM_API_BASE, settings.PLATFORM_WRITE_PATH),
                json=request_body, headers=headers,
            )
        if not isinstance(payload, dict):
            raise ToolFailure("INVALID_RESPONSE", "平台写入响应须为 JSON 对象")
        _check_business_result(payload, require_success=True)
        detail = payload.get('data') if isinstance(payload.get('data'), dict) else payload
        for key in ('created_count', 'written_count', 'success_count'):
            if key in detail and detail[key] != len(cases):
                raise ToolFailure("PLATFORM_PARTIAL_WRITE", "平台返回成功条数与请求不一致；核对实际写入后再重试")
        # 不打印响应全文，避免平台回显凭据或敏感内容。
        return f"成功向项目 {project_id} 写入 {len(cases)} 条用例"
    except httpx.HTTPStatusError as exc:
        return _write_failure(
            f"写入平台测试用例失败：HTTP {exc.response.status_code}",
            raise_on_error=raise_on_error,
        )
    except ToolFailure as exc:
        return _write_failure(f"写入平台测试用例失败：{exc}", raise_on_error=raise_on_error)
    except httpx.RequestError:
        return _write_failure("写入平台测试用例失败：网络异常，写入状态未知；核对平台后再重试", raise_on_error=raise_on_error)
    except Exception:
        return _write_failure(
            "写入平台测试用例失败：请检查输入和平台配置",
            raise_on_error=raise_on_error,
        )


@function_tool
def get_existing_testcases(wrapper: RunContextWrapper[AgentContext], project_id: str) -> str:
    """查询已有用例；返回 ok/data/error/meta JSON，失败不可视为无覆盖。"""
    context = wrapper.context
    return invoke_tool(context, "get_existing_testcases", lambda: get_existing_testcases_value(project_id, context=context)).model_dump_json()


@function_tool
def write_to_platform(wrapper: RunContextWrapper[AgentContext], cases_json: str, project_id: str) -> str:
    """将审核后的测试用例发布到所选平台。"""

    context = wrapper.context
    def write():
        try:
            return write_testcases_to_platform(cases_json, project_id, raise_on_error=True, context=context)
        except PlatformWriteError as exc:
            raise ToolFailure("PLATFORM_WRITE_FAILED", str(exc)) from exc
    return invoke_tool(context, "write_to_platform", write).model_dump_json()
