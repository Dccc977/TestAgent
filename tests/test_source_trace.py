"""来源变更门禁与追踪记录。"""

import hashlib
import json

import pytest

import main
from models.schemas import TestCaseList as Cases
from runtimes.base import RuntimeConfigurationError
from tools.common import ToolFailure
from tools.feishu import read_feishu_doc_value
from utils.artifacts import save_trace


def test_document_change_blocks_external_write(context, monkeypatch):
    source = 'doc-1'
    context.document_hashes[source] = hashlib.sha256('first'.encode()).hexdigest()

    def changed(document_id, *, context):
        assert document_id == source
        context.document_hashes[document_id] = hashlib.sha256('second'.encode()).hexdigest()

    monkeypatch.setattr(main, 'read_feishu_doc_value', changed)
    with pytest.raises(RuntimeConfigurationError, match='需求正文已变化'):
        main._verify_document_unchanged(source, context)
    assert context.tool_events[-1]['error_code'] == 'SOURCE_CHANGED'


def test_document_reread_preserves_first_hash_and_marks_change(context, monkeypatch):
    import tools.feishu as feishu
    read_feishu_doc_value('doc-1', context=context)
    first = context.document_hashes['doc-1']
    monkeypatch.setattr(feishu, '_MOCK_PRD', 'changed document body')
    with pytest.raises(ToolFailure, match='本次任务中已变化'):
        read_feishu_doc_value('doc-1', context=context)
    assert context.document_hashes['doc-1'] == first
    assert context.source_changed


def test_trace_records_source_and_result_without_document_body(context, case, tmp_path):
    context.document_hashes['doc-1'] = hashlib.sha256('private body'.encode()).hexdigest()
    context.code_revision = 'a' * 40
    context.read_file_revisions['login.py'] = context.code_revision
    output = Cases(cases=[case])
    target = tmp_path / 'trace.json'
    save_trace(str(target), context, output, runtime='openai', model_id='test-model')
    raw = target.read_text(encoding='utf-8')
    trace = json.loads(raw)
    assert trace['documents']['doc-1'] == context.document_hashes['doc-1']
    assert trace['commit_sha'] == context.code_revision
    assert trace['cases'][0]['case_id'] == case.case_id
    assert 'private body' not in raw
    assert context.config.OPENAI_API_KEY not in raw


def test_publish_requires_matching_trace_before_real_write(context, case, tmp_path, monkeypatch):
    context.enable_mock = False
    context.config = context.config.model_copy(update={'ENABLE_AUTO_WRITE': True})
    context.document_hashes['doc-1'] = hashlib.sha256('body'.encode()).hexdigest()
    context.code_revision = 'a' * 40
    context.read_file_revisions['login.py'] = context.code_revision
    output = Cases(cases=[case])
    cases_path = tmp_path / 'cases.json'
    trace_path = tmp_path / 'trace.json'
    cases_path.write_text(output.model_dump_json(), encoding='utf-8')
    save_trace(str(trace_path), context, output, runtime='openai', model_id='test-model', project_id='p1')
    monkeypatch.setattr(main, 'get_settings', lambda: context.config)
    checked = []
    monkeypatch.setattr(main, '_verify_document_unchanged', lambda document_id, run_context: checked.append(document_id))
    monkeypatch.setattr(main, '_write_cases', lambda *args: 'written')
    args = main.build_parser().parse_args(['publish', '--cases', str(cases_path), '--project', 'p1', '--write'])
    with pytest.raises(RuntimeConfigurationError, match='--trace'):
        main.run_publish(args)
    args.trace = str(trace_path)
    main.run_publish(args)
    assert checked == ['doc-1']
    args.project = 'other-project'
    with pytest.raises(RuntimeConfigurationError, match='项目与发布目标不一致'):
        main.run_publish(args)
    args.project = 'p1'
    cases_path.write_text(output.model_copy(update={'cases': [case.model_copy(update={'title': 'changed'})]}).model_dump_json(), encoding='utf-8')
    with pytest.raises(RuntimeConfigurationError, match='用例内容与追踪记录不一致'):
        main.run_publish(args)
