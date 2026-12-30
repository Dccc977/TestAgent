"""飞书认证与业务错误校验；令牌只保存在当前运行上下文。"""

import time
from typing import Any

import httpx

from tools.common import ToolFailure, request_json
from tools.feishu_oauth import user_token
from utils.context import AgentContext


class FeishuClient:
    def __init__(self, context: AgentContext) -> None:
        self.context = context
        self.settings = context.config
        if not self.settings.FEISHU_APP_ID or not self.settings.FEISHU_APP_SECRET:
            raise ToolFailure("FEISHU_CONFIG_MISSING", "缺少 FEISHU_APP_ID 或 FEISHU_APP_SECRET；演示请显式使用 --mock")

    @staticmethod
    def check_payload(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or "code" not in payload:
            raise ToolFailure("INVALID_RESPONSE", "飞书响应缺少 code")
        if payload["code"] != 0:
            raise ToolFailure(
                "FEISHU_API_ERROR",
                f"飞书 API 错误（code={payload['code']}）：{payload.get('msg', '请检查应用权限及文档授权')}",
            )
        return payload

    def token(self, client: httpx.Client) -> str:
        delegated = user_token(self.settings)
        if delegated:
            return delegated
        return self.tenant_token(client)

    def tenant_token(self, client: httpx.Client) -> str:
        if self.context.feishu_token and time.monotonic() < self.context.feishu_token_expires_at:
            return self.context.feishu_token
        payload = self.check_payload(request_json(
            client, "POST", self.settings.FEISHU_API_BASE.rstrip('/') + "/auth/v3/tenant_access_token/internal",
            json={"app_id": self.settings.FEISHU_APP_ID, "app_secret": self.settings.FEISHU_APP_SECRET},
        ))
        token = payload.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise ToolFailure("INVALID_RESPONSE", "飞书认证响应缺少 tenant_access_token")
        expiry = payload.get("expire", 0)
        if not isinstance(expiry, (int, float)) or expiry <= 0:
            raise ToolFailure("INVALID_RESPONSE", "飞书认证响应缺少有效 expire")
        self.context.feishu_token = token
        self.context.feishu_token_expires_at = time.monotonic() + max(expiry - 60, 0)
        return token

    def request(self, client: httpx.Client, method: str, path: str, **kwargs) -> dict[str, Any]:
        payload = request_json(
            client, method, self.settings.FEISHU_API_BASE.rstrip('/') + path,
            headers={"Authorization": f"Bearer {self.token(client)}"},
            retries=self.settings.HTTP_READ_RETRIES,
            **kwargs,
        )
        return self.check_payload(payload)
