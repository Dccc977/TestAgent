"""飞书群消息通知工具。"""

import json

import httpx
from agents import RunContextWrapper, function_tool

from config import get_settings
from tools.common import ToolFailure, invoke_tool
from tools.feishu_client import FeishuClient
from utils.context import AgentContext


def send_feishu_msg_value(chat_id: str, content: str, *, context: AgentContext | None = None) -> str:
    """发送飞书群消息通知。

    Args:
        chat_id: 飞书群聊 ID。
        content: 消息内容。

    Returns:
        发送结果信息；配置或请求失败时返回可读错误信息。
    """
    context = context or AgentContext(config=get_settings())
    if not chat_id.strip() or not content.strip():
        raise ToolFailure("INVALID_MESSAGE", "chat_id 和 content 不能为空")
    if context.enable_mock:
        return f"[Mock] 消息已模拟发送到群 {chat_id}"
    api = FeishuClient(context)
    with httpx.Client(timeout=context.config.HTTP_TIMEOUT_SECONDS,
                      trust_env=context.config.HTTP_TRUST_ENV) as client:
        payload = api.request(
            client, "POST", "/im/v1/messages", params={"receive_id_type": "chat_id"},
            json={"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": content}, ensure_ascii=False)},
        )
    message_id = payload.get("data", {}).get("message_id")
    if not message_id:
        raise ToolFailure("INVALID_RESPONSE", "飞书消息响应缺少 message_id")
    return f"消息已发送到群 {chat_id}，message_id：{message_id}"


@function_tool
def send_feishu_msg(wrapper: RunContextWrapper[AgentContext], chat_id: str, content: str) -> str:
    """发送用户指定群聊的消息；返回 ok/data/error/meta JSON。"""
    context = wrapper.context
    return invoke_tool(context, "send_feishu_msg", lambda: send_feishu_msg_value(chat_id, content, context=context)).model_dump_json()
