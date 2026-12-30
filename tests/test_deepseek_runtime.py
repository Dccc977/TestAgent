"""DeepSeek 只验证本地接线，不调用外部 API。"""

import pytest
from agents import OpenAIResponsesModel

from config import Settings
from runtimes.base import RuntimeConfigurationError, build_runtime_selection
from runtimes.deepseek_backend import DeepSeekRuntime
from runtimes.factory import create_runtime


def test_deepseek_flash_selection_and_model_wiring():
    settings = Settings(AGENT_RUNTIME="deepseek", DEEPSEEK_API_KEY="offline-test-key",
                        OPENAI_API_KEY="", _env_file=None)
    selection = build_runtime_selection(settings)
    assert selection.model_id == "deepseek-flash"
    runtime = create_runtime(settings, selection)
    model = runtime._model()
    assert isinstance(model, OpenAIResponsesModel)
    assert model.model == "deepseek-flash"
    assert str(runtime._client.base_url).rstrip("/") == "https://api.deepseek.com"


def test_deepseek_requires_own_key():
    settings = Settings(AGENT_RUNTIME="deepseek", DEEPSEEK_API_KEY="",
                        OPENAI_API_KEY="openai-key", _env_file=None)
    with pytest.raises(RuntimeConfigurationError, match="DEEPSEEK_API_KEY"):
        DeepSeekRuntime(settings, build_runtime_selection(settings))


def test_deepseek_rejects_insecure_base_url():
    settings = Settings(AGENT_RUNTIME="deepseek", DEEPSEEK_API_KEY="offline-test-key",
                        DEEPSEEK_API_BASE="http://example.com", _env_file=None)
    with pytest.raises(RuntimeConfigurationError, match="HTTPS"):
        DeepSeekRuntime(settings, build_runtime_selection(settings))
