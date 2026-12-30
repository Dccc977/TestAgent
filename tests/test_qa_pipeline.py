import json
import sqlite3
from types import SimpleNamespace

import pytest

from manager import qa_pipeline as pipeline
from tools.common import ToolFailure


@pytest.mark.parametrize(('title', 'expected'), [
    ('App切换门店', 'app'), ('【Web】配置职位', 'ego'), ('【接口】查询职位', '接口'),
    ('Appium 基础检查', None), ('未标记的旧用例', None),
])
def test_execution_platform(title, expected):
    assert pipeline.execution_platform(title) == expected


def test_review_packet_keeps_source_patch_when_lockfile_overflows(monkeypatch):
    def git(path, *args):
        if '--name-only' in args:
            return 'src/index.ts\nyarn.lock'
        return 'x' * 190000 if 'yarn.lock' in args else 'diff for source'
    monkeypatch.setattr(pipeline, '_git', git)
    code = {'story_id': 1, 'repositories': [{
        'repository': 'web', 'path': '.', 'branch_sha': 'abc', 'status': 'ready_for_review', 'commits': [{'sha': 'abc'}],
    }]}
    change = pipeline.collect_packet(code, '需求', [])['repositories'][0]['changes'][0]
    assert change['files'] == ['src/index.ts']
    assert change['patch'] == 'diff for source'
    assert change['omitted_files'] == ['yarn.lock']


def test_ego_missing_connector_is_blocked(tmp_path):
    assert pipeline.run_ego([], {'cases': []}, tmp_path)['reason'] == 'ego_runner_not_configured'


def test_ego_cannot_pass_without_screenshot(tmp_path, monkeypatch):
    def run(*args, **kwargs):
        (tmp_path / 'ego_result.json').write_text(json.dumps({'cases': [{'id': 1, 'status': 'passed', 'actual': '已显示'}]}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pipeline.subprocess, 'run', run)
    with pytest.raises(ValueError, match='ego_evidence_missing'):
        pipeline.run_ego(['connector'], {'cases': [{'id': 1}]}, tmp_path)


def test_waiting_for_qa_never_calls_models_or_browser(monkeypatch):
    monkeypatch.setattr(pipeline, 'read_story', lambda *a: {'story_id': 1})
    monkeypatch.setattr(pipeline, 'prepare', lambda *a, **kw: {'status': 'waiting_for_qa'})
    catalog = SimpleNamespace(list=lambda: [{'key': 'DEMO', 'repositories': []}])
    config = {'line': 'DEMO', 'stories': [1], 'qa_states': ['QA测试']}
    def forbidden(*a):
        pytest.fail('不在QA不能调用')
    assert pipeline.cycle(config, None, catalog, None, reviewer=forbidden, executor=forbidden)[0]['status'] == 'waiting_for_qa'


def test_pipeline_runs_review_once_and_blocks_unverified_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, 'ROOT', tmp_path)
    monkeypatch.setattr(pipeline, 'read_story', lambda *a: {'story_id': 1, 'story_name': '【人事】需求'})
    monkeypatch.setattr(pipeline, 'prepare', lambda *a, **kw: {'story_id': 1, 'iteration': '20270115', 'status': 'review_input_ready'})
    monkeypatch.setattr(pipeline, 'discover_iteration', lambda *a, **kw: {'requirement_url': 'doc'})
    monkeypatch.setattr(pipeline, 'read_feishu_doc_value', lambda *a, **kw: '【人事】需求\n业务规则')
    monkeypatch.setattr(pipeline, 'read_cases', lambda *a: [{'id': 1}])
    monkeypatch.setattr(pipeline, 'collect_packet', lambda *a: {'repositories': [{'repository': 'demo', 'branch_sha': 'abc'}]})
    monkeypatch.setattr(pipeline, 'execution_plan_membership', lambda *a: {1: {'TEST_SMOKE'}})
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({1: {'TEST_SMOKE'}}, {41: 'TEST_SMOKE'}))
    settings = SimpleNamespace(OPENAI_REVIEW_MODEL_ID='model', REVIEW_EXTERNAL_ALLOWED=True, OPENAI_API_KEY='test')
    catalog = SimpleNamespace(list=lambda: [{'key': 'DEMO', 'repositories': [], 'iteration_root_url': 'wiki'}])
    config = {'line': 'DEMO', 'stories': [1], 'qa_states': ['QA测试']}
    connection = sqlite3.connect(':memory:')
    connection.execute('create table runs(id text primary key,status text)')
    calls = []
    def review(*a):
        calls.append(1)
        return {'findings': []}
    def forbidden(*a):
        pytest.fail('部署版本未验证不能执行')
    result = pipeline.cycle(config, settings, catalog, connection, reviewer=review, executor=forbidden)
    assert result[0]['execution']['reason'] == 'deployment_version_unverified'
    assert pipeline.cycle(config, settings, catalog, connection, reviewer=review)[0]['status'] == 'waiting'
    assert len(calls) == 1
    assert result[0]['case_details'][0]['reason'] == 'deployment_version_unverified'

    def missing_model(*a):
        raise ValueError('review_model_not_configured')

    blocked_config = {**config, 'browser': {'deployed_commits': {'demo': 'abc'}}}
    blocked, = pipeline.cycle(blocked_config, settings, catalog, connection, reviewer=missing_model, executor=forbidden)
    assert blocked['case_details'][0]['plans'] == ['TEST_SMOKE']
    assert blocked['case_details'][0]['reason'] == 'review_model_not_configured'
    def missing_document(*a, **kw):
        raise ToolFailure('DOCUMENT_READ_FAILED', '需求文档不可读')
    monkeypatch.setattr(pipeline, 'read_feishu_doc_value', missing_document)
    blocked, = pipeline.cycle(blocked_config, settings, catalog, connection, reviewer=forbidden, executor=forbidden)
    assert blocked['case_details'][0]['reason'] == '需求文档不可读'


def test_completed_legacy_workflow_recovers_details_from_observations(tmp_path, monkeypatch):
    path = tmp_path / 'result.json'
    path.write_text(json.dumps({'story_id': 1, 'status': 'completed', 'execution': {'cases': [
        {'id': 2, 'status': 'passed', 'actual': 'observed', 'screenshots': ['case-2/attempt-1/s.png']}]},
        'tms_results': [{'case_id': 2, 'tms_results': [{'plan_id': 42, 'result_id': 10, 'status': 'SUCCESS'}]}]}),
        encoding='utf-8')
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({2: {'TEST'}, 3: {'TEST_SMOKE'}}, {42: 'TEST'}))
    result = pipeline.load_completed_workflow(tmp_path, 1, 'legacy', [{'id': 2, 'case_name': 'Run before upgrade'}], None)
    assert result['status'] == 'already_processed' and result['legacy_plan_snapshot']
    assert [row['status'] for row in result['case_details']] == ['passed', 'not_run']
    stored = json.loads(path.read_text(encoding='utf-8'))
    assert stored['case_details'][0]['screenshots'] == ['case-2/attempt-1/s.png']
    assert stored['tms_results'][0]['tms_results'][0]['plan_type'] == 'TEST'

def test_fixed_pipeline_notifies_then_executes_smoke_and_files_observed_failure(tmp_path, monkeypatch):
    from config import Settings
    from manager import fixed_execution
    from tools import tms_execution
    events = []
    monkeypatch.setattr(pipeline, 'ROOT', tmp_path)
    story = {'story_id': 1209, 'story_name': 'requirement', 'qa_owners': [{'id': 'qa'}]}
    monkeypatch.setattr(pipeline, 'read_story', lambda *a: story)
    monkeypatch.setattr(pipeline, 'prepare', lambda *a, **kw: {
        'story_id': 1209, 'iteration': '20261209', 'status': 'review_input_ready', 'repositories': []})
    monkeypatch.setattr(pipeline, 'discover_iteration', lambda *a, **kw: {'requirement_url': 'doc'})
    monkeypatch.setattr(pipeline, 'read_feishu_doc_value', lambda *a, **kw: 'requirement text')
    from manager import review_flow
    monkeypatch.setattr(review_flow, '_section_text', lambda *a: ('requirement text', 1))
    cases = [{'id': 1, 'case_name': '[Web] TEST'}, {'id': 2, 'case_name': '[App] smoke'}]
    monkeypatch.setattr(pipeline, 'read_cases', lambda *a: cases)
    def packet(code, requirement, rows):
        assert requirement == 'requirement text'
        return {'repositories': [{'repository': 'demo', 'branch_sha': 'sha', 'changes': []}]}
    monkeypatch.setattr(pipeline, 'collect_packet', packet)
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({1: {'TEST'}, 2: {'TEST', 'TEST_SMOKE'}},
                                                                        {41: 'TEST_SMOKE', 42: 'TEST'}))
    def notify(*a, **kw):
        events.append('bot')
        return [{'status': 'sent'}]
    monkeypatch.setattr(pipeline, 'send_review', notify)
    def recover(run, payload, folder, *a, **kw):
        assert payload['prepare_test_data'] is True
        return run(payload, folder)
    monkeypatch.setattr(fixed_execution, 'run_with_test_data', recover)
    def executor(command, request, folder):
        case = request['cases'][0]
        events.append('execute:' + str(case['id']))
        return {'cases': [{'id': case['id'], 'status': 'failed' if case['id'] == 2 else 'passed',
                           'actual': 'observed', 'screenshots': ['s.png']}]}
    class Writer:
        def publish(self, *a, **kw):
            return []
        def report_defect(self, run, row, folder, defect, **kw):
            assert defect['assignee_id'] == 'qa'
            events.append('bug')
            return {'bug_id': 42}
    monkeypatch.setattr(tms_execution, 'TmsExecutionPublisher', lambda *a: Writer())
    settings = Settings(OPENAI_API_KEY='test', REVIEW_EXTERNAL_ALLOWED=True, _env_file=None)
    catalog = SimpleNamespace(list=lambda: [{'key': 'DEMO', 'repositories': [], 'iteration_root_url': 'wiki'}])
    config = {'line': 'DEMO', 'stories': [1209],
              'browser': {'deployed_commits': {'demo': 'sha'}},
              'app': {'enabled': False, 'deployed_commits': {'demo': 'sha'}}}
    connection = sqlite3.connect(':memory:')
    connection.execute('create table runs(id text primary key,status text)')
    def reviewer(*a):
        events.append('review')
        return {'findings': []}
    result, = pipeline.cycle(config, settings, catalog, connection, reviewer=reviewer, executor=executor)
    assert events == ['review', 'bot', 'execute:2', 'execute:1', 'bug']
    assert result['status'] == 'completed'
    web, app = result['case_details']
    assert web['plans'] == ['TEST'] and web['status'] == 'passed'
    assert app['plans'] == ['TEST', 'TEST_SMOKE'] and app['status'] == 'failed'
    assert app['screenshots'] == ['case-2/attempt-1/s.png']
    cached, = pipeline.cycle(config, settings, catalog, connection, reviewer=reviewer, executor=executor)
    assert cached['status'] == 'already_processed' and cached['case_details'] == result['case_details']
    assert events == ['review', 'bot', 'execute:2', 'execute:1', 'bug']


def test_resuming_pinned_workflow_only_executes_remaining_cases_and_does_not_republish(tmp_path, monkeypatch):
    from config import Settings
    from manager import fixed_execution, review_flow
    from tools import tms_execution

    events = []
    monkeypatch.setattr(pipeline, 'ROOT', tmp_path)
    monkeypatch.setattr(pipeline, 'read_story', lambda *a: {'story_id': 1, 'story_name': '需求'})
    monkeypatch.setattr(pipeline, 'prepare', lambda *a, **kw: {'status': 'review_input_ready', 'iteration': '20261210'})
    monkeypatch.setattr(pipeline, 'discover_iteration', lambda *a, **kw: {'requirement_url': 'doc'})
    monkeypatch.setattr(pipeline, 'read_feishu_doc_value', lambda *a, **kw: '需求正文')
    monkeypatch.setattr(review_flow, '_section_text', lambda *a: ('正文', 1))
    cases = [{'id': 1, 'case_name': '[Web] 冒烟'}, {'id': 2, 'case_name': '[App] 测试'}]
    monkeypatch.setattr(pipeline, 'read_cases', lambda *a: cases)
    monkeypatch.setattr(pipeline, 'collect_packet', lambda *a: {'repositories': [{'repository': 'repo', 'branch_sha': 'sha'}]})
    plan_ids = {41: 'TEST_SMOKE', 42: 'TEST'}
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({1: {'TEST_SMOKE', 'TEST'}, 2: {'TEST'}}, plan_ids))
    monkeypatch.setattr(pipeline, 'send_review', lambda *a, **kw: events.append('notification') or [])
    monkeypatch.setattr(fixed_execution, 'run_with_test_data', lambda run, request, folder, *a, **kw: run(request, folder))

    def reviewer(*args):
        events.append('review')
        return {'findings': []}

    def execute(command, request, folder):
        case_id = request['cases'][0]['id']
        events.append(f'execute:{case_id}')
        return {'cases': [{'id': case_id, 'status': 'passed', 'actual': 'observed'}]}

    class Writer:
        def publish(self, story_id, rows, folder, **kwargs):
            events.append(f'publish:{rows[0]["id"]}')
            return [{'status': 'SUCCESS', 'plan_type': 'TEST', 'result_id': rows[0]['id']}]

    monkeypatch.setattr(tms_execution, 'TmsExecutionPublisher', lambda settings: Writer())
    settings = Settings(_env_file=None)
    catalog = SimpleNamespace(list=lambda: [{'key': 'DEMO', 'repositories': [], 'iteration_root_url': 'wiki'}])
    conf = {'line': 'DEMO', 'stories': [1], 'browser': {'deployed_commits': {'repo': 'sha'}},
            'app': {'udid': 'emulator-5554'}}
    conn = sqlite3.connect(':memory:')
    conn.execute('create table runs(id text primary key,status text)')
    stages = []
    def progress(stage, result):
        stages.append((stage, result.get('active_case')))

    first, = pipeline.cycle(conf, settings, catalog, conn, reviewer=reviewer, executor=execute, progress=progress)
    assert first['status'] == 'waiting' and first['case_details'][1]['status'] == 'blocked'
    assert ('execution', 1) in stages and ('publication', 1) in stages
    restored = {**conf, 'app': {'udid': 'emulator-5554', 'deployed_commits': {'repo': 'sha'}}}
    wrong_device = {**restored, 'app': {**restored['app'], 'udid': 'emulator-5556'}}
    rejected, = pipeline.cycle(wrong_device, settings, catalog, conn, reviewer=reviewer, executor=execute,
                               pinned_run_id=first['run_id'], progress=progress)
    assert rejected['reason'] == 'workflow_inputs_changed'
    plan_ids[43] = plan_ids.pop(42)
    rejected, = pipeline.cycle(restored, settings, catalog, conn, reviewer=reviewer, executor=execute,
                               pinned_run_id=first['run_id'], progress=progress)
    assert rejected['reason'] == 'workflow_inputs_changed'
    plan_ids[42] = plan_ids.pop(43)
    second, = pipeline.cycle(restored, settings, catalog, conn, reviewer=reviewer, executor=execute,
                             pinned_run_id=first['run_id'], progress=progress)
    assert second['run_id'] == first['run_id'] and second['status'] == 'completed'
    assert events == ['review', 'notification', 'execute:1', 'publish:1', 'execute:2', 'publish:2']
