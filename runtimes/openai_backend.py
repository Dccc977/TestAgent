"""OpenAI Agents SDK Runtime。"""

from __future__ import annotations

from agents import Runner, RunConfig, set_default_openai_key

from agent_setup import create_analysis_agent, create_review_agent, create_testcase_agent
from config import Settings
from models.schemas import AnalysisReport, ReviewReport, TestCaseList
from runtimes.base import (
    AnalysisRequest,
    GenerateRequest,
    ReviewRequest,
    ModelCapability,
    RuntimeConfigurationError,
    RuntimeExecution,
    RuntimeSelection,
)
from tools.common import redact
from utils.context import AgentContext
from utils.quality import validate_analysis, validate_generation, validate_review


class OpenAIRuntime:
    """使用 OpenAI Agents SDK 执行工作流。"""

    def __init__(self, settings: Settings, selection: RuntimeSelection) -> None:
        self.settings = settings
        self.selection = selection
        if selection.fallback_enabled:
            raise RuntimeConfigurationError("OpenAI Runtime 暂不支持自动 fallback；请保持 MODEL_FALLBACK_ENABLED=false")
        if not settings.OPENAI_API_KEY:
            raise RuntimeConfigurationError(
                "OpenAI Runtime 缺少 OPENAI_API_KEY"
            )
        set_default_openai_key(settings.OPENAI_API_KEY)
        if selection.context_window is not None:
            raise RuntimeConfigurationError(
                "OpenAI Runtime 不支持请求级 MODEL_CONTEXT_WINDOW；"
                "请通过模型 ID 选择上下文能力"
            )

    def _model(self):
        return self.selection.model_id

    def _label(self) -> str:
        return "OpenAI"

    def generate(
        self,
        request: GenerateRequest,
        context: AgentContext,
    ) -> RuntimeExecution[TestCaseList]:
        context.reset_evidence()
        context.code_revision = request.commit_sha
        agent = create_testcase_agent(
            model_id=self._model(),
            reasoning_effort=self.selection.reasoning_effort,
        )
        try:
            result = Runner.run_sync(
                agent,
                request.to_prompt(),
                context=context,
                max_turns=self.settings.AGENT_MAX_TURNS,
                run_config=RunConfig(tracing_disabled=self.selection.runtime in {'qoder_proxy', 'magpie'}),
            )
            output = TestCaseList.model_validate(result.final_output)
            notices = validate_generation(output, request, context)
        except RuntimeConfigurationError as exc:
            raise RuntimeConfigurationError(redact(str(exc), context)) from exc
        except Exception as exc:
            raise RuntimeConfigurationError(
                redact(f"{self._label()} 测试用例生成失败：{exc}", context)
            ) from exc
        return RuntimeExecution(output=output, notices=notices)

    def analyze(
        self,
        request: AnalysisRequest,
        context: AgentContext,
    ) -> RuntimeExecution[AnalysisReport]:
        context.reset_evidence()
        context.code_revision = request.ref
        agent = create_analysis_agent(
            model_id=self._model(),
            reasoning_effort=self.selection.reasoning_effort,
        )
        try:
            result = Runner.run_sync(
                agent,
                request.to_prompt(),
                context=context,
                max_turns=self.settings.AGENT_MAX_TURNS,
                run_config=RunConfig(tracing_disabled=self.selection.runtime in {'qoder_proxy', 'magpie'}),
            )
            output = AnalysisReport.model_validate(result.final_output)
            notices = validate_analysis(output, request, context)
        except RuntimeConfigurationError as exc:
            raise RuntimeConfigurationError(redact(str(exc), context)) from exc
        except Exception as exc:
            raise RuntimeConfigurationError(
                redact(f"{self._label()} 代码分析失败：{exc}", context)
            ) from exc
        return RuntimeExecution(
            output=output, notices=notices
        )

    def review(self, request: ReviewRequest, context: AgentContext) -> RuntimeExecution[ReviewReport]:
        context.reset_evidence()
        context.code_revision = request.commit_sha
        agent = create_review_agent(model_id=self._model(), reasoning_effort=self.selection.reasoning_effort)
        try:
            result = Runner.run_sync(
                agent, request.to_prompt(), context=context,
                max_turns=self.settings.AGENT_MAX_TURNS,
                run_config=RunConfig(tracing_disabled=self.selection.runtime in {'qoder_proxy', 'magpie'}),
            )
            output = ReviewReport.model_validate(result.final_output)
            notices = validate_review(output, request, context)
        except RuntimeConfigurationError as exc:
            raise RuntimeConfigurationError(redact(str(exc), context)) from exc
        except Exception as exc:
            raise RuntimeConfigurationError(redact(f"{self._label()} 设计评审失败：{exc}", context)) from exc
        return RuntimeExecution(output=output, notices=notices)

    def list_models(self) -> list[ModelCapability]:
        """从 OpenAI API 获取当前项目可见模型。"""

        try:
            from openai import OpenAI

            client = OpenAI(api_key=self.settings.OPENAI_API_KEY)
            model_ids = sorted({item.id for item in client.models.list().data})
            return [
                ModelCapability(
                    runtime="openai",
                    model_id=model_id,
                    display_name=model_id,
                )
                for model_id in model_ids
            ]
        except Exception as exc:
            raise RuntimeConfigurationError(
                redact(f"获取 OpenAI 模型列表失败：{exc}", AgentContext(config=self.settings))
            ) from exc
