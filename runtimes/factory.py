"""根据配置创建 Agent Runtime。"""

from config import Settings
from runtimes.base import AgentRuntime, RuntimeSelection


def create_runtime(
    settings: Settings,
    selection: RuntimeSelection,
) -> AgentRuntime:
    """创建选定的 Runtime；不做静默降级。"""

    if selection.runtime == "magpie":
        from runtimes.qoder_proxy_backend import MagpieRuntime
        return MagpieRuntime(settings, selection)
    if selection.runtime == "qoder_proxy":
        from runtimes.qoder_proxy_backend import QoderProxyRuntime
        return QoderProxyRuntime(settings, selection)
    if selection.runtime == "openai":
        from runtimes.openai_backend import OpenAIRuntime

        return OpenAIRuntime(settings, selection)

    if selection.runtime == "deepseek":
        from runtimes.deepseek_backend import DeepSeekRuntime

        return DeepSeekRuntime(settings, selection)

    raise ValueError(f"不支持的Runtime：{selection.runtime}")
