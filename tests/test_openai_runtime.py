"""OpenAI Runtime 配置测试。"""

import pytest

from agent_setup import create_testcase_agent
from config import Settings
from runtimes.base import RuntimeConfigurationError, RuntimeSelection
from runtimes.openai_backend import OpenAIRuntime


def test_agent_uses_selected_model_and_reasoning() -> None:
    agent = create_testcase_agent(
        model_id="gpt-6-astra",
        reasoning_effort="high",
    )

    assert agent.model == "gpt-6-astra"
    assert agent.model_settings.reasoning.effort == "high"
    assert len(agent.tools) == 3


def test_openai_rejects_context_window_override() -> None:
    settings = Settings(OPENAI_API_KEY="test-key", _env_file=None)
    selection = RuntimeSelection(
        runtime="openai",
        model_id="gpt-6-astra",
        context_window=200000,
    )

    with pytest.raises(RuntimeConfigurationError, match="不支持请求级"):
        OpenAIRuntime(settings, selection)


def test_openai_injects_key_loaded_by_settings(monkeypatch) -> None:
    captured = {}
    monkeypatch.setattr(
        "runtimes.openai_backend.set_default_openai_key",
        lambda key: captured.setdefault("key", key),
    )
    settings = Settings(OPENAI_API_KEY="env-file-key", _env_file=None)
    selection = RuntimeSelection(
        runtime="openai",
        model_id="gpt-6-astra",
    )

    OpenAIRuntime(settings, selection)

    assert captured["key"] == "env-file-key"
