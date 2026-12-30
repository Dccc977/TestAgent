"""个人测试 Agent - CLI 入口"""

import argparse
import hashlib
import json
import sys
import shutil
from pathlib import Path

from pydantic import ValidationError

from config import get_settings
from runtimes import (
    AnalysisRequest,
    GenerateRequest,
    ReviewRequest,
    RuntimeConfigurationError,
    build_runtime_selection,
    create_runtime,
)
from utils.context import AgentContext
from models.schemas import TestCaseList
from tools.common import ToolFailure, invoke_tool
from tools.feishu import read_feishu_doc_value, section_block_id
from tools.git_tools import resolve_git_ref_value
from tools.notify import send_feishu_msg_value
from tools.platform import PlatformWriteError, write_testcases_to_platform
from tools.yunxiao import YunxiaoPlatform
from tools.tms import TmsPlatform
from utils.artifacts import save_audit, save_output, save_trace
from utils.json_utils import validate_testcases


def _selected_settings(args: argparse.Namespace):
    settings = get_settings()
    updates = {}
    if getattr(args, "platform", None):
        updates["PLATFORM_BACKEND"] = args.platform
    if getattr(args, "code_root", None):
        updates["CODE_ROOT"] = str(Path(args.code_root).expanduser().resolve())
    if getattr(args, "write", False) or getattr(args, "write_suggested", False):
        updates["ENABLE_AUTO_WRITE"] = True
    return settings.model_copy(update=updates)


def _create_selected_runtime(args: argparse.Namespace):
    settings = _selected_settings(args)
    selection = build_runtime_selection(
        settings,
        runtime=getattr(args, "runtime", None),
        model_id=getattr(args, "model", None),
        reasoning_effort=getattr(args, "reasoning_effort", None),
        context_window=getattr(args, "context_window", None),
    )
    return settings, selection, create_runtime(settings, selection)


def _save_execution(args, execution) -> None:
    save_output(execution.output, getattr(args, "output", None), getattr(args, "report", None))
    for path in (getattr(args, "output", None), getattr(args, "report", None)):
        if path:
            print(f"[保存] {Path(path).resolve()}")


def _validate_artifact_paths(args) -> None:
    paths = [Path(value).expanduser().resolve() for value in (args.output, args.report, args.audit, args.trace) if value]
    if len(paths) != len(set(paths)):
        raise RuntimeConfigurationError("--output、--report、--audit、--trace 必须使用不同文件，防止覆盖结果")


def _verify_document_unchanged(document_id: str, context: AgentContext) -> None:
    """外部写入前复读完整正文；来源变化时停止旧结论。"""
    expected = context.document_hashes.get(document_id)
    if not expected:
        return
    def compare():
        check = AgentContext(config=context.config, enable_mock=context.enable_mock)
        read_feishu_doc_value(document_id, context=check)
        if check.document_hashes[document_id] != expected:
            raise ToolFailure("SOURCE_CHANGED", "需求正文已变化；请重新生成结果")
        return {"document_id": document_id, "content_sha256": expected}
    result = invoke_tool(context, "verify_document_unchanged", compare)
    if not result.ok:
        raise RuntimeConfigurationError(result.error.message)


def _save_trace(args, context: AgentContext, output, selection) -> None:
    if getattr(args, "trace", None):
        save_trace(args.trace, context, output, runtime=selection.runtime, model_id=selection.model_id,
                   project_id=getattr(args, "project", ""))
        print(f"[追踪] {Path(args.trace).resolve()}")


def _write_cases(cases: TestCaseList, project_id: str, context: AgentContext) -> str:
    def write():
        try:
            return write_testcases_to_platform(cases.model_dump_json(), project_id, raise_on_error=True, context=context)
        except PlatformWriteError as exc:
            raise ToolFailure("PLATFORM_WRITE_FAILED", str(exc)) from exc
    result = invoke_tool(context, "write_to_platform", write)
    if not result.ok:
        raise RuntimeConfigurationError(result.error.message)
    return result.data


def _notify(args, context: AgentContext, content: str) -> None:
    chat = getattr(args, "notify_chat", None)
    if chat:
        result = invoke_tool(context, "send_feishu_msg", lambda: send_feishu_msg_value(chat, content, context=context))
        if not result.ok:
            raise RuntimeConfigurationError(f"结果已生成；通知失败：{result.error.message}")
        print(f"[通知] {result.data}")


def _save_audit(args, context: AgentContext, selection) -> None:
    if getattr(args, "audit", None):
        save_audit(args.audit, context, runtime=selection.runtime, model_id=selection.model_id)


def _finish_audit(args, context: AgentContext, selection) -> None:
    previous_error = sys.exc_info()[0] is not None
    try:
        _save_audit(args, context, selection)
    except OSError as exc:
        if previous_error:
            print("[审计] 保存失败；原始任务错误已保留", file=sys.stderr)
        else:
            raise RuntimeConfigurationError("审计保存失败；请核对已保存结果和平台状态") from exc


def run_generate(args: argparse.Namespace) -> None:
    """执行测试用例生成。"""
    _validate_artifact_paths(args)
    if args.write and not args.project:
        raise RuntimeConfigurationError("--write 必须同时指定 --project")
    settings, selection, runtime = _create_selected_runtime(args)
    ctx = AgentContext(config=settings, enable_mock=args.mock,
                       requirement_source=args.doc if section_block_id(args.doc) else None)
    _save_audit(args, ctx, selection)
    try:
        commit_sha = ""
        if not args.mock or args.git_ref:
            ref = args.git_ref or "HEAD"
            pinned = invoke_tool(ctx, "resolve_git_ref", lambda: resolve_git_ref_value(ref, context=ctx))
            if not pinned.ok:
                raise RuntimeConfigurationError(pinned.error.message)
            commit_sha = pinned.data
        references = ""
        if getattr(args, "knowledge_db", None) and not args.mock:
            from manager.test_knowledge import TestKnowledge
            library = TestKnowledge(Path(args.knowledge_db))
            if library.recent(limit=1):
                content = read_feishu_doc_value(args.doc, context=AgentContext(config=settings))
                references = json.dumps(library.search(content), ensure_ascii=False)
        request = GenerateRequest(
            document_id=args.doc,
            code_path=args.code,
            project_id=args.project,
            commit_sha=commit_sha,
            knowledge=references,
        )
        ctx.preflight_events = list(ctx.tool_events)
        print(f"[启动] 测试用例生成 Agent：runtime={selection.runtime}, model={selection.model_id}")
        print(f"[输入] 文档 {request.document_id}，Git Commit {request.commit_sha}")
        execution = runtime.generate(request, ctx)
        _save_execution(args, execution)
        _save_trace(args, ctx, execution.output, selection)
        _save_audit(args, ctx, selection)
        if request.project_id:
            _verify_document_unchanged(request.document_id, ctx)
            execution.notices.append(_write_cases(execution.output, request.project_id, ctx))
        _notify(
            args,
            ctx,
            f"测试用例生成完成：{len(execution.output.cases)} 条，"
            f"待确认规则 {len(execution.output.unverified_items)} 项。"
            + '\n'.join(execution.notices),
        )
    finally:
        _finish_audit(args, ctx, selection)

    print("\n" + "=" * 60)
    print("[结果] 生成的测试用例：")
    print("=" * 60)

    output = execution.output
    if hasattr(output, "model_dump"):
        data = output.model_dump()
        print(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"\n共生成 {len(data.get('cases', []))} 条测试用例")
    else:
        print(output)
    for notice in execution.notices:
        print(f"\n[提示] {notice}")


def run_analyze(args: argparse.Namespace) -> None:
    """执行代码变更分析。"""
    _validate_artifact_paths(args)
    settings, selection, runtime = _create_selected_runtime(args)
    ctx = AgentContext(config=settings, enable_mock=args.mock)
    _save_audit(args, ctx, selection)
    try:
        pinned_base = invoke_tool(ctx, "resolve_git_base", lambda: resolve_git_ref_value(args.base, context=ctx))
        pinned_ref = invoke_tool(ctx, "resolve_git_ref", lambda: resolve_git_ref_value(args.ref, context=ctx))
        if not pinned_base.ok or not pinned_ref.ok:
            raise RuntimeConfigurationError((pinned_base.error or pinned_ref.error).message)
        request = AnalysisRequest(
            ref=pinned_ref.data,
            base=pinned_base.data,
            document_id=args.doc,
            project_id=args.project,
        )
        ctx.preflight_events = list(ctx.tool_events)
        print(f"[启动] 代码分析 Agent：runtime={selection.runtime}, model={selection.model_id}")
        print(f"[输入] {request.to_prompt()}")
        _save_audit(args, ctx, selection)
        execution = runtime.analyze(request, ctx)
        _save_execution(args, execution)
        _save_trace(args, ctx, execution.output, selection)
        _save_audit(args, ctx, selection)
        if args.write_suggested and execution.output.suggested_cases:
            _verify_document_unchanged(request.document_id, ctx)
            execution.notices.append(_write_cases(TestCaseList(cases=execution.output.suggested_cases), args.project, ctx))
        _notify(args, ctx, f"代码变更分析完成：{execution.output.summary}")
    finally:
        _finish_audit(args, ctx, selection)

    print("\n" + "=" * 60)
    print("[结果] 代码变更分析报告：")
    print("=" * 60)

    output = execution.output
    if hasattr(output, "model_dump"):
        data = output.model_dump()
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(output)
    for notice in execution.notices:
        print(f"\n[提示] {notice}")


def run_review(args: argparse.Namespace) -> None:
    """按固定 Git 提交评审需求与开发设计，保存结构化发现。"""
    _validate_artifact_paths(args)
    settings, selection, runtime = _create_selected_runtime(args)
    context = AgentContext(config=settings, enable_mock=args.mock)
    _save_audit(args, context, selection)
    try:
        pinned = invoke_tool(context, "resolve_git_ref", lambda: resolve_git_ref_value(args.git_ref, context=context))
        if not pinned.ok:
            raise RuntimeConfigurationError(pinned.error.message)
        request = ReviewRequest(
            document_id=args.doc,
            design_documents=tuple(args.design),
            commit_sha=pinned.data,
            code_path=args.code,
        )
        context.preflight_events = list(context.tool_events)
        print(f"[启动] 需求与设计评审：runtime={selection.runtime}, model={selection.model_id}")
        execution = runtime.review(request, context)
        _save_execution(args, execution)
        _save_trace(args, context, execution.output, selection)
    finally:
        _finish_audit(args, context, selection)
    print(json.dumps(execution.output.model_dump(), ensure_ascii=False, indent=2))
    for notice in execution.notices:
        print(f"[提示] {notice}")


def run_publish(args: argparse.Namespace) -> None:
    """审核本地用例后写入平台，无需启动模型 Runtime。"""
    settings = _selected_settings(args)
    context = AgentContext(config=settings, enable_mock=args.mock)
    raw = Path(args.cases).read_text(encoding="utf-8-sig")
    payload = json.loads(raw)
    if isinstance(payload, list):
        payload = {"cases": payload}
    cases = TestCaseList.model_validate(payload)
    if settings.ENABLE_AUTO_WRITE and not args.mock:
        if not args.trace:
            raise RuntimeConfigurationError("真实平台写入必须提供生成时的 --trace 追踪记录")
        trace = json.loads(Path(args.trace).read_text(encoding="utf-8-sig"))
        if trace.get("schema_version") != 1 or trace.get("mock") is not False:
            raise RuntimeConfigurationError("追踪记录版本无效或来自 Mock 运行")
        if trace.get("project_id") != args.project:
            raise RuntimeConfigurationError("追踪记录项目与发布目标不一致；请在生成时指定 --project")
        actual_hash = hashlib.sha256(cases.model_dump_json().encode("utf-8")).hexdigest()
        if trace.get("output_sha256") != actual_hash:
            raise RuntimeConfigurationError("用例内容与追踪记录不一致；请重新生成并审核")
        documents = trace.get("documents")
        if not isinstance(documents, dict) or not documents:
            raise RuntimeConfigurationError("追踪记录缺少需求来源哈希")
        if not trace.get("commit_sha") or not trace.get("read_files"):
            raise RuntimeConfigurationError("追踪记录缺少固定 Git 提交或代码读取证据")
        for document_id, digest in documents.items():
            if not isinstance(document_id, str) or not isinstance(digest, str):
                raise RuntimeConfigurationError("追踪记录来源格式无效")
            context.document_hashes[document_id] = digest
            _verify_document_unchanged(document_id, context)
    print(_write_cases(cases, args.project, context))


def run_validate(args: argparse.Namespace) -> None:
    """离线校验用例格式、空字段及重复编号/场景。"""
    raw = Path(args.cases).read_text(encoding="utf-8-sig")
    valid, value = validate_testcases(raw)
    if not valid:
        raise RuntimeConfigurationError(str(value))
    print(
        f"校验通过：{len(value.cases)} 条用例，{len(value.unverified_items)} 项待确认；"
        "格式、必填内容、编号与场景唯一性通过。"
    )


def run_doctor(args: argparse.Namespace) -> None:
    """本地配置检查，不调用外部服务也不打印密钥。"""
    settings = _selected_settings(args)
    selection = build_runtime_selection(settings, runtime=args.runtime, model_id=args.model, reasoning_effort=args.reasoning_effort, context_window=args.context_window)
    platform_ready = bool(settings.PLATFORM_API_BASE and settings.PLATFORM_TOKEN)
    if settings.PLATFORM_BACKEND == 'yunxiao':
        try:
            YunxiaoPlatform(settings).collection_url('local-config-check')
            platform_ready = True
        except (ToolFailure, ValueError):
            platform_ready = False
    elif settings.PLATFORM_BACKEND == 'tms':
        try:
            TmsPlatform(settings)
            platform_ready = True
        except ToolFailure:
            platform_ready = False
    checks = {
        "code_root": Path(args.code_root or settings.CODE_ROOT).expanduser().is_dir(),
        "git_command": shutil.which('git') is not None,
        "feishu_config": args.mock or bool(settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET),
        "platform_config": args.mock or platform_ready,
        "runtime_auth": (bool(settings.OPENAI_API_KEY) if selection.runtime == 'openai'
                         else bool(settings.MAGPIE_API_KEY) if selection.runtime == 'magpie'
                         else bool(settings.QODER_PROXY_API_BASE) if selection.runtime == 'qoder_proxy'
                         else bool(settings.DEEPSEEK_API_KEY)),
    }
    print(json.dumps({"runtime": selection.runtime, "model_id": selection.model_id, "platform": settings.PLATFORM_BACKEND, "checks": checks, "note": "仅检查本地配置；账号权限和接口连通性需实际运行验证"}, ensure_ascii=False, indent=2))
    if not all(checks.values()):
        raise RuntimeConfigurationError("配置检查未通过；按 .env.example 补齐配置")


def run_models(args: argparse.Namespace) -> None:
    """列出当前 Runtime 账号可用模型。"""

    runtime_name = args.runtime or get_settings().AGENT_RUNTIME
    if runtime_name == 'magpie':
        from runtimes.qoder_proxy_backend import magpie_models
        models = magpie_models(get_settings())
    else:
        _, selection, runtime = _create_selected_runtime(args)
        runtime_name = selection.runtime
        models = runtime.list_models()
    print(
        json.dumps(
            {
                "runtime": runtime_name,
                "models": [model.model_dump() for model in models],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def run_platform_fields(args: argparse.Namespace) -> None:
    """查询云效实际字段 ID 和选项，不启动模型、不写入云效。"""
    settings = _selected_settings(args)
    if settings.PLATFORM_BACKEND != 'yunxiao':
        raise RuntimeConfigurationError('platform-fields 适用于云效；指定 --platform yunxiao')
    if args.mock:
        raise RuntimeConfigurationError('字段 ID 必须来自真实用例库；platform-fields 不提供 Mock 字段')
    context = AgentContext(config=settings)
    result = invoke_tool(context, 'platform_fields', lambda: YunxiaoPlatform(settings).field_config(args.project))
    if not result.ok:
        raise RuntimeConfigurationError(result.error.message)
    output = json.dumps(result.data, ensure_ascii=False, indent=2)
    if args.output:
        path = Path(args.output).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output + '\n', encoding='utf-8')
        print(f'[保存] {path}')
    print(output)


def run_feishu_check(args: argparse.Namespace) -> None:
    """只读校验应用凭据与指定文档权限，不输出正文或访问令牌。"""
    context = AgentContext(config=get_settings())
    result = invoke_tool(context, "feishu_check", lambda: read_feishu_doc_value(args.doc, context=context))
    if not result.ok:
        raise RuntimeConfigurationError(f"飞书读取失败：{result.error.code}；{result.error.message}")
    print(json.dumps({"readable": True, "document": args.doc,
                      "content_sha256": context.document_hashes[args.doc]}, ensure_ascii=False))


def _add_platform_argument(parser: argparse.ArgumentParser, *, suppress_default: bool) -> None:
    parser.add_argument('--platform', choices=['custom', 'yunxiao', 'tms'],
                        default=argparse.SUPPRESS if suppress_default else None,
                        help='测试平台；默认读取 PLATFORM_BACKEND；用例平台 --project 为叶子目录 ID')


def _add_mock_argument(parser: argparse.ArgumentParser, *, suppress_default: bool) -> None:
    """为根命令或子命令添加 Mock 模式选项。"""
    default = argparse.SUPPRESS if suppress_default else False
    parser.add_argument(
        "--mock",
        action="store_true",
        default=default,
        help="启用 Mock 模式",
    )


def _add_runtime_arguments(
    parser: argparse.ArgumentParser,
    *,
    suppress_default: bool,
) -> None:
    """允许 Runtime 参数出现在根命令或子命令之后。"""

    default = argparse.SUPPRESS if suppress_default else None
    parser.add_argument(
        "--runtime",
        choices=["openai", "deepseek", "qoder_proxy", "magpie"],
        default=default,
        help="Agent Runtime；默认读取 AGENT_RUNTIME",
    )
    parser.add_argument(
        "--model",
        default=default,
        help="模型 ID；Qoder 可使用 auto/performance 等账号可用 ID",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        default=default,
        help="模型推理强度",
    )
    parser.add_argument(
        "--context-window",
        type=int,
        default=default,
        help="上下文窗口；仅对支持该参数的 Runtime 生效",
    )


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="个人测试 Agent - 测试用例生成与代码分析"
    )
    _add_mock_argument(parser, suppress_default=False)
    _add_runtime_arguments(parser, suppress_default=False)
    _add_platform_argument(parser, suppress_default=False)
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    gen_parser = subparsers.add_parser("generate", help="生成测试用例")
    gen_parser.add_argument("--knowledge-db", help=argparse.SUPPRESS)
    gen_parser.add_argument("--doc", required=True, help="飞书文档 ID")
    gen_parser.add_argument("--code", default=".", help="代码目录路径")
    gen_parser.add_argument("--git-ref", help="固定代码版本；真实运行默认 HEAD")
    gen_parser.add_argument(
        "--project",
        default="",
        help="平台项目 ID（可选）；云效填用例库 ID，用例平台填叶子目录 ID",
    )
    _add_mock_argument(gen_parser, suppress_default=True)
    _add_runtime_arguments(gen_parser, suppress_default=True)
    _add_platform_argument(gen_parser, suppress_default=True)
    _add_workflow_arguments(gen_parser)
    gen_parser.add_argument('--write', action='store_true', help='本次运行授权平台写入；须指定 --project')

    ana_parser = subparsers.add_parser("analyze", help="代码变更分析")
    ana_parser.add_argument("--ref", default="HEAD", help="目标引用")
    ana_parser.add_argument("--base", default="HEAD~1", help="基准引用")
    ana_parser.add_argument("--doc", required=True, help="关联 PRD 文档 ID")
    ana_parser.add_argument("--project", required=True, help="平台项目 ID；云效填用例库 ID，用例平台填叶子目录 ID")
    _add_mock_argument(ana_parser, suppress_default=True)
    _add_runtime_arguments(ana_parser, suppress_default=True)
    _add_platform_argument(ana_parser, suppress_default=True)
    _add_workflow_arguments(ana_parser)
    ana_parser.add_argument('--write-suggested', action='store_true', help='授权将报告中的补充用例写入平台')

    review_parser = subparsers.add_parser("review", help="评审需求、开发设计与固定提交")
    review_parser.add_argument("--doc", required=True, help="飞书需求文档 ID 或链接")
    review_parser.add_argument("--design", required=True, action="append", help="飞书设计文档 ID 或链接；可重复")
    review_parser.add_argument("--git-ref", default="HEAD", help="代码引用，启动时固定为 Commit SHA")
    review_parser.add_argument("--code", default=".", help="代码目录路径")
    _add_mock_argument(review_parser, suppress_default=True)
    _add_runtime_arguments(review_parser, suppress_default=True)
    _add_workflow_arguments(review_parser, include_notify=False)

    models_parser = subparsers.add_parser("models", help="列出 Runtime 可用模型")
    _add_runtime_arguments(models_parser, suppress_default=True)

    publish = subparsers.add_parser('publish', help='审核本地 JSON 后预览或写入平台，无需模型')
    publish.add_argument('--cases', required=True, help='已审核用例 JSON 文件')
    publish.add_argument('--project', required=True, help='平台项目 ID；云效填用例库 ID，用例平台填叶子目录 ID')
    publish.add_argument('--write', action='store_true', help='明确授权本次写入；未开启自动写入时默认预览')
    publish.add_argument('--trace', help='生成时保存的追踪记录；真实写入必须提供')
    _add_mock_argument(publish, suppress_default=True)
    _add_platform_argument(publish, suppress_default=True)

    fields = subparsers.add_parser('platform-fields', help='查询云效用例库字段配置，无需模型')
    fields.add_argument('--project', required=True, help='云效测试用例库 ID，非项目管理项目 ID')
    fields.add_argument('--output', help='保存字段配置 JSON')
    _add_mock_argument(fields, suppress_default=True)
    _add_platform_argument(fields, suppress_default=True)

    feishu_check = subparsers.add_parser('feishu-check', help='验证飞书文档可读性；不输出正文')
    feishu_check.add_argument('--doc', required=True, help='飞书 docx/wiki 链接或文档 ID')

    validate = subparsers.add_parser('validate', help='离线校验用例 JSON')
    validate.add_argument('--cases', required=True, help='用例 JSON 文件')

    doctor = subparsers.add_parser('doctor', help='检查本地配置，不访问外部服务')
    doctor.add_argument('--code-root', help='本次检查的代码根目录')
    _add_mock_argument(doctor, suppress_default=True)
    _add_runtime_arguments(doctor, suppress_default=True)
    _add_platform_argument(doctor, suppress_default=True)

    return parser


def _add_workflow_arguments(parser: argparse.ArgumentParser, *, include_notify: bool = True) -> None:
    parser.add_argument('--code-root', help='覆盖 CODE_ROOT；--code 与 related_code 相对此目录')
    parser.add_argument('--output', help='保存结构化 JSON')
    parser.add_argument('--report', help='保存 Markdown 报告')
    parser.add_argument('--audit', help='保存脱敏工具调用状态和耗时')
    parser.add_argument('--trace', help='保存文档、Git、代码引用及结果的追踪记录')
    if include_notify:
        parser.add_argument('--notify-chat', help='明确授权完成后通知此飞书群聊 ID')


def main() -> None:
    """解析命令行参数并执行对应任务。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.command == "generate":
            run_generate(args)
        elif args.command == "analyze":
            run_analyze(args)
        elif args.command == "review":
            run_review(args)
        elif args.command == "models":
            run_models(args)
        elif args.command == 'publish':
            run_publish(args)
        elif args.command == 'validate':
            run_validate(args)
        elif args.command == 'doctor':
            run_doctor(args)
        elif args.command == 'platform-fields':
            run_platform_fields(args)
        elif args.command == 'feishu-check':
            run_feishu_check(args)
        else:
            parser.print_help()
            sys.exit(1)
    except RuntimeConfigurationError as exc:
        print(f"配置或 Runtime 错误：{exc}", file=sys.stderr)
        sys.exit(2)
    except ValidationError as exc:
        errors = '; '.join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.errors(include_input=False))
        print(f"配置或数据校验失败：{errors}", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError) as exc:
        print(f"文件或输入错误：{exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
