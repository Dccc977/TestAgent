"""评审来源和代码行证据门禁。"""

from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from main import build_parser
from models.schemas import ReviewReport
from runtimes.base import ReviewRequest, RuntimeConfigurationError, RuntimeExecution, RuntimeSelection
from tools.code import list_code_files_value, read_code_file_value
from tools.feishu import read_feishu_doc_value
from utils.artifacts import save_output, save_trace
from utils.quality import validate_review


def test_review_requires_read_sources_and_pinned_code(context):
    root = Path(context.config.CODE_ROOT)
    (root / 'login.py').write_text('def login():\n    return True\n', encoding='utf-8')
    request = ReviewRequest('req', ('design',), 'a' * 40)
    report = ReviewReport.model_validate({
        'summary': '登录设计需核实超时处理',
        'findings': [{
            'rule_id': 'TIMEOUT', 'severity': 'P1', 'status': '待核实',
            'title': '未说明超时后状态', 'detail': '需求和设计需要明确超时状态',
            'question': '超时后能否重试？',
            'evidence': [
                {'source_type': 'requirement', 'source_id': 'req', 'locator': '网络超时：保留用户已填写内容'},
                {'source_type': 'design', 'source_id': 'design', 'locator': '网络超时：保留用户已填写内容'},
                {'source_type': 'code', 'source_id': 'login.py', 'locator': 'L1-L2'},
            ],
        }],
    })
    with pytest.raises(RuntimeConfigurationError, match='未成功读取指定文档'):
        validate_review(report, request, context)
    read_feishu_doc_value('req', context=context)
    read_feishu_doc_value('design', context=context)
    # 测试中的文件来自工作树，不能冒充固定提交。
    list_code_files_value('.', context=context)
    read_code_file_value('login.py', context=context)
    context.code_revision = request.commit_sha
    with pytest.raises(RuntimeConfigurationError, match='代码证据与固定 Git 提交不一致'):
        validate_review(report, request, context)
    context.read_file_revisions['login.py'] = request.commit_sha
    assert '1 条发现' in validate_review(report, request, context)[0]
    unproven = report.model_copy(deep=True)
    unproven.findings[0].status = '已证实'
    unproven.findings[0].evidence = unproven.findings[0].evidence[:1]
    with pytest.raises(RuntimeConfigurationError, match='交叉证据'):
        validate_review(unproven, request, context)
    bad = report.model_copy(deep=True)
    bad.findings[0].evidence[-1].locator = 'L3'
    with pytest.raises(RuntimeConfigurationError, match='代码证据行号未被读取'):
        validate_review(bad, request, context)
    bad_quote = report.model_copy(deep=True)
    bad_quote.findings[0].evidence[0].locator = '这段需求原文并不存在'
    with pytest.raises(RuntimeConfigurationError, match='文档证据未在已读取内容中出现'):
        validate_review(bad_quote, request, context)


def test_review_cli_accepts_multiple_design_documents():
    args = build_parser().parse_args([
        'review', '--doc', 'req', '--design', 'design-a', '--design', 'design-b',
        '--git-ref', 'release', '--trace', 'trace.json',
    ])
    assert args.design == ['design-a', 'design-b']
    assert args.git_ref == 'release'


def test_review_result_saves_report_and_trace(context, tmp_path):
    report = ReviewReport(summary='设计需确认', findings=[], unverified_items=['支付超时'])
    json_path = tmp_path / 'review.json'
    markdown_path = tmp_path / 'review.md'
    trace_path = tmp_path / 'trace.json'
    save_output(report, str(json_path), str(markdown_path))
    save_trace(str(trace_path), context, report, runtime='openai', model_id='test-model')
    assert '支付超时' in markdown_path.read_text(encoding='utf-8')
    assert ReviewReport.model_validate_json(json_path.read_text(encoding='utf-8')) == report
    assert '"findings": []' in trace_path.read_text(encoding='utf-8')


def test_review_cli_pins_commit_and_saves_outputs(context, tmp_path, monkeypatch):
    from os import environ

    import main
    root = Path(context.config.CODE_ROOT)
    git_env = {key: value for key, value in environ.items() if not key.startswith('GIT_CONFIG_')}
    def git(*args):
        process = subprocess.run(
            ['git', '-c', 'user.name=Tests', '-c', 'user.email=tests@example.test',
             '-c', 'commit.gpgsign=false', *args],
            cwd=root, capture_output=True, text=True, env=git_env,
        )
        assert process.returncode == 0, process.stderr
        return process.stdout.strip()
    git('init')
    (root / 'login.py').write_text('pass\n', encoding='utf-8')
    git('add', '.')
    git('commit', '-m', 'initial')
    sha = git('rev-parse', 'HEAD')
    seen = []
    def review(request, run_context):
        seen.append(request)
        run_context.code_revision = request.commit_sha
        return RuntimeExecution(output=ReviewReport(summary='待确认', findings=[]))
    runtime = SimpleNamespace(review=review)
    monkeypatch.setattr(main, '_create_selected_runtime', lambda args: (
        context.config, RuntimeSelection(runtime='openai', model_id='test-model'), runtime,
    ))
    output = tmp_path / 'review.json'
    trace = tmp_path / 'trace.json'
    args = build_parser().parse_args([
        'review', '--doc', 'req', '--design', 'design', '--mock',
        '--output', str(output), '--trace', str(trace),
    ])
    main.run_review(args)
    assert seen[0].commit_sha == sha
    assert ReviewReport.model_validate_json(output.read_text(encoding='utf-8')).summary == '待确认'
    assert sha in trace.read_text(encoding='utf-8')


def test_review_cannot_cite_lines_hidden_by_tool_truncation(context):
    root = Path(context.config.CODE_ROOT)
    (root / 'long.py').write_text('\n'.join(f'line_{i:03d}_' + 'x' * 40 for i in range(1, 101)), encoding='utf-8')
    context.config = context.config.model_copy(update={'MAX_TOOL_CHARS': 120})
    read_code_file_value('long.py', 1, 100, context=context)
    assert context.read_file_ranges['long.py'][0][1] < 100
