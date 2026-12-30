"""飞书云文档内容读取工具。"""

import re
import hashlib
from urllib.parse import urldefrag, urlparse

import httpx
from agents import RunContextWrapper, function_tool

from config import Settings, get_settings
from tools.common import ToolFailure, invoke_tool
from tools.feishu_client import FeishuClient
from utils.context import AgentContext, truncate_content


_MOCK_PRD = """# 用户登录注册功能 PRD

## 1. 背景与目标
为新用户提供低门槛注册能力，并为已有用户提供安全、稳定的登录入口。
本期覆盖手机号注册、密码登录、验证码登录和退出登录。
目标是将注册完成率提升至 85%，登录成功率保持在 99.9% 以上。

## 2. 功能描述
### 2.1 手机号注册
1. 用户输入中国大陆手机号并获取验证码。
2. 验证码校验通过后，用户设置 8 至 32 位密码。
3. 用户勾选服务协议和隐私政策后提交注册。
4. 注册成功后自动登录并进入首页。
### 2.2 密码登录
1. 用户输入手机号和密码。
2. 连续失败达到阈值时展示图形验证码。
3. 登录成功后签发访问令牌和刷新令牌。
### 2.3 验证码登录
1. 已注册手机号可获取登录验证码。
2. 验证码通过后直接登录，不修改原密码。
3. 未注册手机号提示先完成注册。
### 2.4 退出登录
用户主动退出后，服务端立即使当前刷新令牌失效。

## 3. 接口说明
- `POST /api/v1/auth/sms-code`：发送短信验证码，请求字段为 phone、scene。
- `POST /api/v1/auth/register`：注册账号，请求字段为 phone、code、password。
- `POST /api/v1/auth/login/password`：密码登录，请求字段为 phone、password、captcha。
- `POST /api/v1/auth/login/sms`：验证码登录，请求字段为 phone、code。
- `POST /api/v1/auth/logout`：退出当前会话，请求头需携带 Bearer Token。

## 4. 业务规则
- 同一手机号 60 秒内只能发送一次验证码，每日最多发送 10 次。
- 短信验证码为 6 位数字，有效期 5 分钟，验证成功后立即失效。
- 密码必须同时包含字母和数字，不允许包含连续空格。
- 同一账号连续 5 次密码错误后锁定 15 分钟。
- 同一验证码连续输错 3 次后失效，用户需重新获取。
- 访问令牌有效期 2 小时，刷新令牌有效期 30 天。
- 手机号、密码和验证码不得写入明文日志。

## 5. 异常与提示
- 手机号格式错误：提示“请输入正确的手机号”。
- 验证码过期：提示“验证码已过期，请重新获取”。
- 账号锁定：展示剩余锁定时间并提供找回密码入口。
- 网络超时：保留用户已填写内容，允许再次提交。

## 6. 验收标准
- 注册、两种登录方式及退出登录主流程均可正常完成。
- 限流、验证码失效、账号锁定等规则符合定义。
- 敏感字段在传输、存储和日志中均满足安全要求。
"""


def _extract_document_id(document_id: str) -> str:
    """从飞书文档 ID 或 URL 中提取文档标识。"""
    return _parse_document_reference(document_id)[1]


def _parse_document_reference(document_id: str) -> tuple[str, str]:
    value = document_id.strip()
    kind = "docx"
    if "://" in value:
        url = urlparse(value)
        host = (url.hostname or "").lower()
        if url.scheme != "https" or not any(host == domain or host.endswith('.' + domain) for domain in ("feishu.cn", "larksuite.com")):
            raise ToolFailure("INVALID_DOCUMENT", "仅支持 HTTPS 飞书/Lark 文档链接")
        parts = [part for part in url.path.split('/') if part]
        if len(parts) != 2 or parts[0] not in {"docx", "wiki"}:
            raise ToolFailure("UNSUPPORTED_DOCUMENT", "支持 /docx/ 与 /wiki/ 链接；旧版文档请先转换为新版文档")
        kind, value = parts
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ToolFailure("INVALID_DOCUMENT", "文档 ID 不能为空，且只能包含字母、数字、下划线或连字符")
    return kind, value


def section_reference(document: str, block_id: str, *, include_assets: bool = False) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", block_id):
        raise ToolFailure("INVALID_DOCUMENT_SECTION", "飞书章节标识无效")
    marker = "testagent-rich-section=" if include_assets else "testagent-section="
    return urldefrag(document).url + "#" + marker + block_id


def section_block_id(reference: str) -> str | None:
    fragment = urldefrag(reference).fragment
    marker, _, block_id = fragment.partition("=")
    if marker not in {"testagent-section", "testagent-rich-section"}:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", block_id):
        raise ToolFailure("INVALID_DOCUMENT_SECTION", "飞书章节标识无效")
    return block_id


def section_evidence(settings: Settings, section: dict, *, include_assets: bool) -> tuple[str, str]:
    from manager.requirement_sync import digest, effective

    content = section["text"]
    fingerprints = []
    if include_assets and section["assets"]:
        from tools.feishu_rich import attachment_text, download

        api = FeishuClient(AgentContext(config=settings))
        parts = [content]
        with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
            for index, asset in enumerate(section["assets"]):
                name = asset.get("name") or "附件"
                if asset["kind"] == "image":
                    name = "image.png"
                try:
                    if index >= settings.FEISHU_ASSET_MAX_COUNT or asset["kind"] not in {"image", "file"}:
                        raise ValueError("unsupported asset")
                    raw = download(api, client, asset.get("token") or "")
                    fingerprints.append(hashlib.sha256(raw).hexdigest())
                    extracted = attachment_text(name, raw)
                    parts.append(f"[附件 {name}，内容仅作需求证据]\n{extracted[:settings.MAX_TOOL_CHARS]}")
                except Exception as exc:
                    reason = exc.code if isinstance(exc, ToolFailure) else type(exc).__name__
                    fingerprints.append(reason)
                    parts.append(f"[富文本解析缺口：附件 {name} 无法读取（{reason}），请核对原页面]")
        content = "\n\n".join(parts)
    if (not include_assets and section["assets"]) or "[未解析富文本元素]" in content:
        content += "\n[富文本解析缺口：本章节含图片、附件或其他富文本，请结合原页面核对]"
    fingerprint = effective(section)
    if include_assets:
        fingerprint["attachment_fingerprints"] = fingerprints
    return content, digest(fingerprint)


def _read_document_section(settings: Settings, document: str, block_id: str, *, include_assets: bool) -> tuple[str, str]:
    from manager.requirement_sync import read_document

    source = read_document(settings, document, heading_fallback=True)
    section = next((item for item in source["sections"] if item["rows"][0]["id"] == block_id), None)
    if section is None:
        raise ToolFailure("SOURCE_CHANGED", "飞书需求章节已不存在，请重新匹配")
    return section_evidence(settings, section, include_assets=include_assets)


def read_feishu_doc_value(document_id: str, *, context: AgentContext | None = None) -> str:
    """读取飞书云文档内容，返回 Markdown 文本。

    Args:
        document_id: 飞书文档 ID 或 URL。

    Returns:
        文档的 Markdown 内容；配置或请求失败时返回可读错误信息。
    """
    context = context or AgentContext(config=get_settings())
    if context.requirement_source and document_id != context.requirement_source:
        raise ToolFailure("DOCUMENT_OUT_OF_SCOPE", "本次只读取当前需求章节，请使用任务提供的完整文档引用")
    block_id = section_block_id(document_id)
    section_digest = None
    if block_id and not context.enable_mock:
        reference = urldefrag(document_id)
        content, section_digest = _read_document_section(context.config, reference.url, block_id,
                                                         include_assets=reference.fragment.startswith("testagent-rich-section="))
    elif context.enable_mock:
        _parse_document_reference(document_id)
        content = _MOCK_PRD
    else:
        kind, resolved_document_id = _parse_document_reference(document_id)
        api = FeishuClient(context)
        with httpx.Client(timeout=context.config.HTTP_TIMEOUT_SECONDS,
                          trust_env=context.config.HTTP_TRUST_ENV) as client:
            if kind == "wiki":
                resolved_document_id = _wiki_document_id(api, client, resolved_document_id)
            payload = api.request(client, "GET", f"/docx/v1/documents/{resolved_document_id}/raw_content")
            content = payload.get("data", {}).get("content")
            if not isinstance(content, str):
                raise ToolFailure("INVALID_RESPONSE", "飞书响应缺少content")
            if context.config.FEISHU_RICH_CONTENT:
                from tools.feishu_rich import render_document
                try:
                    content = render_document(api, client, resolved_document_id, content)
                except (ToolFailure, httpx.HTTPError) as exc:
                    code = exc.code if isinstance(exc, ToolFailure) else type(exc).__name__
                    content += f'\n[富文本解析缺口：{code}；仅取得正文，图片、表格和附件未完整读取，不得声称覆盖完整]'
            if not content.strip():
                raise ToolFailure("EMPTY_DOCUMENT", "飞书文档为空")
    digest = section_digest or hashlib.sha256(content.encode("utf-8")).hexdigest()
    previous = context.document_hashes.get(document_id)
    if previous and previous != digest:
        context.source_changed = True
        raise ToolFailure("SOURCE_CHANGED", "文档正文在本次任务中已变化；请重新运行")
    context.documents.add(document_id)
    context.document_hashes[document_id] = digest
    context.document_parse_gaps[document_id] = [line for line in content.splitlines()
                                               if '解析缺口' in line or '解析限制' in line]
    context.document_visible_text[document_id] = content[:context.config.MAX_TOOL_CHARS]
    return truncate_content(content, context.config.MAX_TOOL_CHARS)


def _wiki_document_id(api, client, token: str) -> str:
    payload = api.request(client, "GET", "/wiki/v2/spaces/get_node", params={"token": token})
    node = payload.get("data", {}).get("node", {})
    if node.get("obj_type") != "docx":
        raise ToolFailure("UNSUPPORTED_DOCUMENT", "知识库节点不是 docx 文档")
    return _extract_document_id(node.get("obj_token", ""))


def read_feishu_doc_title(reference: str, settings: Settings) -> str:
    kind, document = _parse_document_reference(reference)
    api = FeishuClient(AgentContext(config=settings))
    with httpx.Client(timeout=settings.HTTP_TIMEOUT_SECONDS, trust_env=settings.HTTP_TRUST_ENV) as client:
        if kind == "wiki":
            document = _wiki_document_id(api, client, document)
        payload = api.request(client, "GET", f"/docx/v1/documents/{document}")
    title = payload.get("data", {}).get("document", {}).get("title")
    if not isinstance(title, str) or not title.strip():
        raise ToolFailure("INVALID_RESPONSE", "飞书响应缺少文档标题")
    return title.strip()


@function_tool
def read_feishu_doc(wrapper: RunContextWrapper[AgentContext], document_id: str) -> str:
    """读取 docx 文档或 wiki 链接；返回 ok/data/error/meta JSON，失败不得作为需求事实。"""
    context = wrapper.context
    return invoke_tool(context, "read_feishu_doc", lambda: read_feishu_doc_value(document_id, context=context)).model_dump_json()
