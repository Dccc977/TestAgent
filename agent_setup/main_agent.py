"""Agent 组装模块 - 创建和配置 Agent 实例"""

from agents import Agent, Model, ModelSettings

from models.schemas import AnalysisReport, ReviewReport, TestCaseList
from prompts.system import CODE_ANALYSIS_PROMPT, DESIGN_REVIEW_PROMPT, TESTCASE_GENERATION_PROMPT
from tools import (
    get_existing_testcases,
    get_git_diff,
    list_code_files,
    read_code_file,
    read_feishu_doc,
)
from utils.context import AgentContext


def _build_model_settings(reasoning_effort: str | None) -> ModelSettings | None:
    """按模型能力创建设置；不再对推理模型强塞 temperature。"""

    if not reasoning_effort:
        return None
    try:
        from openai.types.shared.reasoning import Reasoning
    except ImportError:
        from openai.types.shared import Reasoning

    return ModelSettings(reasoning=Reasoning(effort=reasoning_effort))


def create_testcase_agent(
    *,
    model_id: str | Model,
    reasoning_effort: str | None = None,
) -> Agent[AgentContext]:
    """创建测试用例生成 Agent。"""

    agent_options = {
        "name": "TestCaseGenerator",
        "instructions": TESTCASE_GENERATION_PROMPT,
        "tools": [read_feishu_doc, list_code_files, read_code_file],
        "output_type": TestCaseList,
        "model": model_id,
    }
    model_settings = _build_model_settings(reasoning_effort)
    if model_settings is not None:
        agent_options["model_settings"] = model_settings
    return Agent(
        **agent_options,
    )


def create_analysis_agent(
    *,
    model_id: str | Model,
    reasoning_effort: str | None = None,
) -> Agent[AgentContext]:
    """创建代码分析 Agent。"""

    agent_options = {
        "name": "CodeAnalyzer",
        "instructions": CODE_ANALYSIS_PROMPT,
        "tools": [
            get_git_diff,
            read_feishu_doc,
            get_existing_testcases,
            read_code_file,
            list_code_files,
        ],
        "output_type": AnalysisReport,
        "model": model_id,
    }
    model_settings = _build_model_settings(reasoning_effort)
    if model_settings is not None:
        agent_options["model_settings"] = model_settings
    return Agent(
        **agent_options,
    )


def create_review_agent(*, model_id: str | Model, reasoning_effort: str | None = None) -> Agent[AgentContext]:
    """创建需求与设计评审 Agent。"""
    options = {
        "name": "DesignReviewer",
        "instructions": DESIGN_REVIEW_PROMPT,
        "tools": [read_feishu_doc, list_code_files, read_code_file],
        "output_type": ReviewReport,
        "model": model_id,
    }
    model_settings = _build_model_settings(reasoning_effort)
    if model_settings is not None:
        options["model_settings"] = model_settings
    return Agent(**options)
