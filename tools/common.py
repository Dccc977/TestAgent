"""工具错误、HTTP 读取重试及跨 Runtime 统一结果。"""

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from models.schemas import ToolErrorInfo, ToolResult
from utils.context import AgentContext


logger = logging.getLogger(__name__)


def is_sensitive_path(path: str) -> bool:
    from pathlib import PurePath
    value = PurePath(path)
    name = value.name.lower()
    return name == '.env' or (name.startswith('.env.') and name != '.env.example') or value.suffix.lower() in {'.pem', '.key', '.p12'} or any(part.lower() in {'.git', '.ssh'} for part in value.parts)


class ToolFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def redact(message: str, context: AgentContext) -> str:
    for secret in (
        context.config.OPENAI_API_KEY,
        context.config.QODER_PROXY_API_KEY,
        context.config.MAGPIE_API_KEY,
        context.config.FEISHU_APP_SECRET,
        context.config.PLATFORM_TOKEN,
        context.config.YUNXIAO_TOKEN,
        context.config.TMS_TOKEN,
        context.config.MANAGER_API_TOKEN,
        context.feishu_token,
    ):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return message


def invoke_tool(context: AgentContext, name: str, operation: Callable[[], Any]) -> ToolResult:
    """只记录名称、状态与耗时，避免日志泄露 PRD 或令牌。"""
    started = time.monotonic()
    try:
        value = operation()
        if isinstance(value, str) and value.startswith(
            ("错误：", "读取目录失败：", "读取文件失败：")
        ):
            raise ToolFailure("CODE_READ_FAILED", value)
        result = ToolResult(ok=True, data=value)
    except ToolFailure as exc:
        result = ToolResult(ok=False, error=ToolErrorInfo(code=exc.code, message=redact(str(exc), context)))
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        result = ToolResult(ok=False, error=ToolErrorInfo(code=f"HTTP_{status}", message=f"请求失败：HTTP {status}"))
    except httpx.RequestError:
        result = ToolResult(ok=False, error=ToolErrorInfo(code="NETWORK_ERROR", message="请求超时或网络不可达"))
    except Exception:
        result = ToolResult(ok=False, error=ToolErrorInfo(code="TOOL_ERROR", message="工具执行失败，请检查输入和配置"))
    event = {
        "tool": name, "ok": result.ok, "mock": context.enable_mock,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "error_code": result.error.code if result.error else None,
        "truncated": isinstance(result.data, str) and ("内容已截断" in result.data or "[文件共" in result.data),
    }
    result.meta.update(event)
    context.tool_events.append(event)
    logger.info("tool=%s ok=%s duration_ms=%s", name, result.ok, event["duration_ms"])
    return result


def request_json(client: httpx.Client, method: str, url: str, *, retries: int = 0, **kwargs) -> Any:
    """仅 GET 可重试；写入和消息发送只执行一次。"""
    attempts = retries + 1 if method.upper() == "GET" else 1
    for attempt in range(attempts):
        try:
            response = client.request(method, url, **kwargs)
            if response.status_code in {429, 502, 503, 504} and attempt + 1 < attempts:
                time.sleep(min(0.25 * (2 ** attempt), 2))
                continue
            response.raise_for_status()
            try:
                return response.json()
            except ValueError as exc:
                raise ToolFailure("INVALID_RESPONSE", "接口返回非 JSON 内容") from exc
        except httpx.TransportError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(min(0.25 * (2 ** attempt), 2))
