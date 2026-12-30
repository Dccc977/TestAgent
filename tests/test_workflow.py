import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import RunContextWrapper
from agents.tool_context import ToolContext

import main
from config import Settings
from models.schemas import TestCaseList as Cases
from runtimes.base import GenerateRequest, RuntimeConfigurationError, RuntimeExecution, RuntimeSelection
from runtimes.openai_backend import OpenAIRuntime
from tools import list_code_files, read_code_file, read_feishu_doc
from utils.json_utils import validate_testcases


def test_openai_runtime_uses_context_and_validates_evidence(context, case, monkeypatch):
    Path(context.config.CODE_ROOT, 'login.py').write_text('def login(): return "token"', encoding='utf-8')
    def fake_run(agent, prompt, *, context, max_turns, run_config):
        assert max_turns == context.config.AGENT_MAX_TURNS
        wrapper = RunContextWrapper(context=context)
        for tool, arguments in [(read_feishu_doc, {'document_id': 'doc-1'}), (list_code_files, {'path': '.', 'max_depth': 3}), (read_code_file, {'file_path': 'login.py', 'start_line': 1, 'end_line': 500})]:
            tool_context = ToolContext.from_agent_context(wrapper, 'call-test', agent=agent, tool_name=tool.name, tool_arguments=json.dumps(arguments))
            result = json.loads(asyncio.run(tool.on_invoke_tool(tool_context, json.dumps(arguments))))
            assert result['ok']
            assert result['meta']['mock']
        return SimpleNamespace(final_output=Cases(cases=[case]))
    monkeypatch.setattr('runtimes.openai_backend.Runner.run_sync', fake_run)
    runtime = OpenAIRuntime(context.config, RuntimeSelection(runtime='openai', model_id='test-model'))
    output = runtime.generate(GenerateRequest('doc-1'), context)
    assert output.output.cases == [case]
    assert len(context.tool_events) == 3


def test_openai_rejects_model_output_without_reading_tools(context, case, monkeypatch):
    context.documents.add('doc-1')  # 旧工作流证据不能复用。
    context.listed_paths.add('.')
    context.read_files.add('login.py')
    monkeypatch.setattr('runtimes.openai_backend.Runner.run_sync', lambda *args, **kwargs: SimpleNamespace(final_output=Cases(cases=[case])))
    runtime = OpenAIRuntime(context.config, RuntimeSelection(runtime='openai', model_id='test-model'))
    with pytest.raises(RuntimeConfigurationError, match='未成功读取指定需求文档'):
        runtime.generate(GenerateRequest('doc-1'), context)


def test_generate_saves_result_before_platform_failure(context, case, monkeypatch, tmp_path):
    output = tmp_path / 'cases.json'
    report = tmp_path / 'cases.md'
    audit = tmp_path / 'audit.json'
    args = main.build_parser().parse_args(['generate', '--doc', 'doc', '--project', 'p1', '--mock', '--output', str(output), '--report', str(report), '--audit', str(audit)])
    runtime = SimpleNamespace(generate=lambda request, context: RuntimeExecution(output=Cases(cases=[case])))
    selection = RuntimeSelection(runtime='openai', model_id='test-model')
    monkeypatch.setattr(main, '_create_selected_runtime', lambda args: (context.config, selection, runtime))
    from tools.platform import PlatformWriteError
    def fail_write(*args, **kwargs):
        raise PlatformWriteError('平台不可用')
    monkeypatch.setattr(main, 'write_testcases_to_platform', fail_write)
    with pytest.raises(RuntimeConfigurationError, match='平台不可用'):
        main.run_generate(args)
    assert Cases.model_validate_json(output.read_text(encoding='utf-8')).cases == [case]
    assert '关联需求' in report.read_text(encoding='utf-8')
    events = json.loads(audit.read_text(encoding='utf-8'))['tools']
    assert events[-1]['ok'] is False
    assert context.config.OPENAI_API_KEY not in audit.read_text(encoding='utf-8')


def test_publish_is_independent_of_runtime_credentials(context, case, tmp_path, monkeypatch, capsys):
    context.config = context.config.model_copy(update={'OPENAI_API_KEY': ''})
    monkeypatch.setattr(main, 'get_settings', lambda: context.config)
    source = tmp_path / 'cases.json'
    source.write_text(Cases(cases=[case]).model_dump_json(), encoding='utf-8')
    args = main.build_parser().parse_args(['publish', '--cases', str(source), '--project', 'p1', '--mock', '--write'])
    main.run_publish(args)
    assert '[Mock]' in capsys.readouterr().out


def test_cli_checks_conflicting_output_paths_before_starting_runtime(tmp_path):
    same = str(tmp_path / 'same.json')
    args = main.build_parser().parse_args(['generate', '--doc', 'doc', '--output', same, '--audit', same])
    with pytest.raises(RuntimeConfigurationError, match='必须使用不同文件'):
        main.run_generate(args)


def test_blank_optional_env_fields_are_valid(tmp_path):
    path = tmp_path / '.env'
    path.write_text('MODEL_CONTEXT_WINDOW=\nMODEL_ID=\nOPENAI_API_KEY=\n', encoding='utf-8')
    settings = Settings(_env_file=path)
    assert settings.MODEL_CONTEXT_WINDOW is None


def test_offline_validation_accepts_array(case_data):
    valid, output = validate_testcases(json.dumps([case_data]))
    assert valid
    assert len(output.cases) == 1


def test_audit_failure_prevents_runtime_and_external_write(context, case, monkeypatch, tmp_path):
    args = main.build_parser().parse_args(['generate', '--doc', 'doc', '--project', 'p1', '--audit', str(tmp_path)])
    runtime = SimpleNamespace(generate=lambda *args: pytest.fail('审计路径不可写时不应运行模型'))
    selection = RuntimeSelection(runtime='openai', model_id='test-model')
    monkeypatch.setattr(main, '_create_selected_runtime', lambda args: (context.config, selection, runtime))
    with pytest.raises(OSError):
        main.run_generate(args)


def test_golden_lock_boundary_and_case_file():
    from examples.login import Account, password_login
    account = Account(failed_attempts=4)
    assert password_login(account, False, 1000) == {'ok': False, 'reason': 'bad_password'}
    assert account.locked_until == 1900
    assert password_login(account, True, 1899) == {'ok': False, 'reason': 'locked', 'remaining_seconds': 1}
    assert password_login(account, True, 1900) == {'ok': True}
    assert account.failed_attempts == account.locked_until == 0
    samples = Path(__file__).parents[1] / 'examples' / 'cases.json'
    valid, cases = validate_testcases(samples.read_text(encoding='utf-8'))
    assert valid and len(cases.cases) == 4
