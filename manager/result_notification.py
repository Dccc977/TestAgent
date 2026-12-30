"""Notify QA owners of a recorded test run through Feishu."""

import hashlib
import json

import httpx

from tools.feishu_client import FeishuClient
from utils.context import AgentContext


def testing_recipients(story):
    return [
        {"name": row.get("name") or "未命名成员", "email": row["email"]}
        for row in story.get("qa_owners") or [] if row.get("email") and not row.get("resign")
    ]


def send_result(settings, run, story, emails):
    case = next((row for row in run.get("cases", []) if row.get("id") == run["case_id"]), {})
    states = {"passed": "通过", "failed": "失败", "blocked": "阻塞", "completed": "完成"}
    result = states.get(case.get("status", run.get("status")), "未完成")
    message = "\n".join([
        "测试验证结果" + ("（缺陷回归）" if run.get("defect_id") else ""),
        str(story.get("story_name", "")), str(story.get("story_url", "")),
        f"用例 {run['case_id']} · {result}",
        "详细结果及截图请在工作台核对。",
    ])
    return send_text(settings, run['run_id'], emails, message)


def send_text(settings, notification_id, emails, message):
    api = FeishuClient(AgentContext(config=settings))
    receipts = []
    with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
        token = api.tenant_token(client)
        for email in dict.fromkeys(email.lower() for email in emails):
            key = hashlib.sha256(f"{notification_id}:{email}".encode()).hexdigest()[:40]
            message_id = None
            chat_id = None
            try:
                response = client.post(settings.FEISHU_API_BASE.rstrip("/") + "/im/v1/messages",
                                       params={"receive_id_type": "email"},
                                       headers={"Authorization": f"Bearer {token}"},
                                       json={"receive_id": email, "msg_type": "text", "uuid": key,
                                             "content": json.dumps({"text": message}, ensure_ascii=False)})
                response.raise_for_status()
                payload = api.check_payload(response.json())
                message_id = payload.get("data", {}).get("message_id")
                chat_id = payload.get("data", {}).get("chat_id")
            except Exception:
                pass
            receipts.append({"email": email, "sent": bool(message_id), "message_id": message_id, "chat_id": chat_id})
    return receipts
