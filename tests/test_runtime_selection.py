"""Runtime 配置选择测试。"""

import pytest

from config import Settings
from runtimes.base import RuntimeConfigurationError, build_runtime_selection


def make_settings(**updates):
    values = {
        "OPENAI_API_KEY": "test-key",
        "_env_file": None,
    }
    values.update(updates)
    return Settings(**values)


def test_default_openai_model() -> None:
    selection = build_runtime_selection(make_settings())

    assert selection.runtime == "openai"
    assert selection.model_id == "gpt-6-astra"


def test_qoder_proxy_uses_own_default() -> None:
    selection = build_runtime_selection(
        make_settings(AGENT_RUNTIME="qoder_proxy", OPENAI_API_KEY="")
    )

    assert selection.runtime == "qoder_proxy"
    assert selection.model_id == "qoder-cn"


def test_cli_values_override_environment() -> None:
    settings = make_settings(
        AGENT_RUNTIME="openai",
        MODEL_ID="gpt-env",
        MODEL_REASONING_EFFORT="low",
    )

    selection = build_runtime_selection(
        settings,
        runtime="qoder_proxy",
        model_id="performance",
        reasoning_effort="high",
        context_window=200000,
    )

    assert selection.runtime == "qoder_proxy"
    assert selection.model_id == "performance"
    assert selection.reasoning_effort == "high"
    assert selection.context_window == 200000


def test_legacy_llm_model_alias_is_supported() -> None:
    settings = Settings(
        OPENAI_API_KEY="test-key",
        LLM_MODEL="legacy-model",
        _env_file=None,
    )

    assert settings.MODEL_ID == "legacy-model"


def test_removed_qoder_cli_is_rejected() -> None:
    with pytest.raises(RuntimeConfigurationError, match="不支持"):
        build_runtime_selection(make_settings(), runtime="qoder")


@pytest.mark.parametrize("value", [0, -1])
def test_context_window_must_be_positive(value: int) -> None:
    with pytest.raises(RuntimeConfigurationError, match="必须大于 0"):
        build_runtime_selection(make_settings(), context_window=value)
