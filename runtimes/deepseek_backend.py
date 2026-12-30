"""DeepSeek V4.1 Flash，经官方兼容 Responses API 接入 Agents SDK。"""

from __future__ import annotations

from urllib.parse import urlparse

from agents import OpenAIResponsesModel
from openai import AsyncOpenAI

from config import Settings
from runtimes.base import ModelCapability, RuntimeConfigurationError, RuntimeSelection
from runtimes.openai_backend import OpenAIRuntime


class DeepSeekRuntime(OpenAIRuntime):
    def __init__(self, settings: Settings, selection: RuntimeSelection) -> None:
        self.settings = settings
        self.selection = selection
        if selection.fallback_enabled:
            raise RuntimeConfigurationError("DeepSeek Runtime 暂不支持自动 fallback")
        if not settings.DEEPSEEK_API_KEY:
            raise RuntimeConfigurationError("DeepSeek Runtime 缺少 DEEPSEEK_API_KEY")
        if selection.context_window is not None:
            raise RuntimeConfigurationError("DeepSeek Runtime 不支持请求级 MODEL_CONTEXT_WINDOW")
        parsed = urlparse(settings.DEEPSEEK_API_BASE)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise RuntimeConfigurationError("DEEPSEEK_API_BASE 须为不含凭据的 HTTPS 地址")
        self._client = AsyncOpenAI(api_key=settings.DEEPSEEK_API_KEY,
                                   base_url=settings.DEEPSEEK_API_BASE)

    def _model(self):
        return OpenAIResponsesModel(model=self.selection.model_id, openai_client=self._client)

    def _label(self) -> str:
        return "DeepSeek"

    def list_models(self) -> list[ModelCapability]:
        return [ModelCapability(runtime="deepseek", model_id="deepseek-flash",
                                display_name="DeepSeek V4.1 Flash")]
