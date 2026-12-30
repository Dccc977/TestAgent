"""Qoder HTTP proxy, isolated from OpenAI credentials and the Qoder CLI runtime."""
import json
import re
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
from agents import OpenAIChatCompletionsModel
from openai import AsyncOpenAI, OpenAI

from runtimes.base import ModelCapability, RuntimeConfigurationError
from runtimes.openai_backend import OpenAIRuntime


def proxy_options(settings):
    url = settings.QODER_PROXY_API_BASE.rstrip('/')
    parsed = urlparse(url)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.scheme not in {'http', 'https'}
            or (parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'})):
        raise RuntimeConfigurationError('Qoder反代地址须为本机HTTP或无凭据HTTPS地址')
    if not url.endswith('/v1'):
        url += '/v1'
    return dict(base_url=url, api_key=settings.QODER_PROXY_API_KEY or 'local-no-auth',
                timeout=settings.QODER_PROXY_TIMEOUT_SECONDS, max_retries=0)


def magpie_base_url(value):
    url = value.strip().rstrip('/')
    parsed = urlparse(url)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in url)
            or parsed.scheme not in {'http', 'https'}
            or (parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'})):
        raise RuntimeConfigurationError('Magpie 地址须为本机 HTTP 或不含凭据的 HTTPS 地址')
    return url if url.endswith('/v1') else url + '/v1'


def magpie_options(settings):
    if not settings.MAGPIE_API_KEY:
        raise RuntimeConfigurationError('请先配置 Magpie 网关 Key')
    return dict(base_url=magpie_base_url(settings.MAGPIE_API_BASE), api_key=settings.MAGPIE_API_KEY,
                timeout=120, max_retries=0)


def magpie_models(settings):
    with OpenAI(**{**magpie_options(settings), 'timeout': 10}, http_client=httpx.Client(trust_env=False)) as client:
        return [ModelCapability(runtime='magpie', model_id=m.id, display_name=m.id) for m in client.models.list().data]


class ProxyResponses:
    """Translate our text-only Responses requests to the documented Chat endpoint."""
    def __init__(self, client):
        self.client = client

    def create(self, *, model, instructions, input, text=None, max_output_tokens=None):
        fmt = (text or {}).get('format', {})
        if fmt:
            instructions += '\n仅输出合法JSON，不加Markdown围栏。'
        if fmt.get('schema'):
            instructions += '\n输出须符合JSON Schema：' + json.dumps(fmt['schema'], ensure_ascii=False)
        kwargs = dict(model=model, messages=[{'role': 'system', 'content': instructions},
                                            {'role': 'user', 'content': input}], stream=False)
        if max_output_tokens is not None:
            kwargs['max_tokens'] = max_output_tokens
        for attempt in range(2 if fmt else 1):
            response = self.client.chat.completions.create(**kwargs)
            message = response.choices[0].message if response.choices else None
            if message and message.tool_calls:
                raise ValueError('文本决策请求不接受工具调用')
            content = (message.content or '').strip() if message else ''
            if not fmt:
                if not content:
                    raise ValueError('模型返回空内容')
                return SimpleNamespace(output_text=content)
            wrapped = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', content, re.DOTALL | re.IGNORECASE)
            if wrapped:
                content = wrapped[1].strip()
            try:
                if isinstance(json.loads(content), dict):
                    return SimpleNamespace(output_text=content)
            except json.JSONDecodeError:
                pass
            if attempt == 0:
                kwargs['messages'][0]['content'] += '\n重新回答，只返回一个完整的 JSON 对象。'
        raise ValueError('模型未返回合法 JSON 对象')


def qa_client(settings, *, review=False):
    if settings.QA_MODEL_PROVIDER == 'magpie':
        model = settings.default_model_id('magpie')
        if not model:
            raise RuntimeConfigurationError('请选择此流程的 Magpie 模型')
        options = magpie_options(settings)
        if review:
            options['timeout'] = 240
        client = OpenAI(**options, http_client=httpx.Client(trust_env=False))
        return SimpleNamespace(responses=ProxyResponses(client)), model
    if settings.QA_MODEL_PROVIDER == 'qoder_proxy':
        client = OpenAI(**proxy_options(settings), http_client=httpx.Client(trust_env=False))
        return SimpleNamespace(responses=ProxyResponses(client)), settings.QODER_PROXY_MODEL_ID
    if settings.QA_MODEL_PROVIDER == 'deepseek':
        parsed = urlparse(settings.DEEPSEEK_API_BASE)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not settings.DEEPSEEK_API_KEY):
            raise ValueError('DeepSeek 密钥或 HTTPS 地址未配置')
        client = OpenAI(api_key=settings.DEEPSEEK_API_KEY, base_url=settings.DEEPSEEK_API_BASE, timeout=120)
        return SimpleNamespace(responses=ProxyResponses(client)), (
            settings.DEEPSEEK_REVIEW_MODEL_ID if review else 'deepseek-flash')
    if not settings.OPENAI_API_KEY:
        raise ValueError('review_model_not_configured')
    return OpenAI(api_key=settings.OPENAI_API_KEY, timeout=120), (
        settings.OPENAI_REVIEW_MODEL_ID if review else settings.default_model_id('openai'))


class ProxyChatModel(OpenAIChatCompletionsModel):
    async def get_response(self, system_instructions, input, model_settings, tools,
                           output_schema, handoffs, tracing, **kwargs):
        if output_schema is not None and not output_schema.is_plain_text():
            system_instructions = (system_instructions or '') + (
                '\n最终回答仅输出符合以下Schema的JSON；仍可先调用工具获取依据：'
                + json.dumps(output_schema.json_schema(), ensure_ascii=False))
        # Proxy has no documented response_format support; Runner still validates output.
        return await super().get_response(system_instructions, input, model_settings, tools,
                                          None, handoffs, tracing, **kwargs)


class QoderProxyRuntime(OpenAIRuntime):
    def __init__(self, settings, selection):
        self.settings, self.selection = settings, selection
        if selection.fallback_enabled or selection.context_window is not None:
            raise RuntimeConfigurationError('Qoder反代暂不支持自动fallback或请求级上下文窗口')
        if selection.reasoning_effort not in {None, 'low', 'medium', 'high', 'max'}:
            raise RuntimeConfigurationError('Qoder反代推理强度仅支持low/medium/high/max')
        self._client = AsyncOpenAI(**proxy_options(settings), http_client=httpx.AsyncClient(trust_env=False))

    def _model(self):
        return ProxyChatModel(model=self.selection.model_id, openai_client=self._client)

    def _label(self):
        return 'Qoder反代'

    def list_models(self):
        with OpenAI(**proxy_options(self.settings), http_client=httpx.Client(trust_env=False)) as client:
            return [ModelCapability(runtime='qoder_proxy', model_id=m.id, display_name=m.id)
                    for m in client.models.list().data]


class MagpieRuntime(OpenAIRuntime):
    def __init__(self, settings, selection):
        self.settings, self.selection = settings, selection
        if selection.fallback_enabled or selection.context_window is not None:
            raise RuntimeConfigurationError('Magpie 的路由回退在网关配置，上下文窗口由网关模型提供')
        self._client = AsyncOpenAI(**magpie_options(settings), http_client=httpx.AsyncClient(trust_env=False))

    def _model(self):
        return ProxyChatModel(model=self.selection.model_id, openai_client=self._client)

    def _label(self):
        return 'Magpie'

    def list_models(self):
        return magpie_models(self.settings)
