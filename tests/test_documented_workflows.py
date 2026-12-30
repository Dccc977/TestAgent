"""Regression coverage for publication, restart recovery and workflow selection."""
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import Settings
from manager import qa_pipeline as pipeline
from manager.pipeline_lock import pipeline_lock, PipelineBusy
from manager.test_knowledge import TestKnowledge as Knowledge
from tools.tms_execution import TmsExecutionPublisher


@pytest.mark.parametrize('kind', ['TEST', 'TEST_SMOKE'])
def test_publish_can_target_the_only_existing_plan(tmp_path, monkeypatch, kind):
    import hashlib
    publisher = TmsExecutionPublisher(Settings(_env_file=None, TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test'))
    row = {'id': 7, 'status': 'passed', 'actual': 'observed'}
    image = tmp_path / 's.png'
    image.write_bytes(b'\x89PNG\r\n\x1a\nfixture')
    row['screenshots'] = ['s.png']
    digest = hashlib.sha256(json.dumps([1, 10, 7, 'observed',
        [hashlib.sha256(image.read_bytes()).hexdigest()]], ensure_ascii=False).encode()).hexdigest()
    def request(client, path, **kwargs):
        assert 'body' not in kwargs
        if path.endswith('/list'): return [{'id': 10, 'type': kind}]
        if path.endswith('/cases'): return {'case_list': [{'id': 7}]}
        return [{'id': 11, 'execute_result': 'SUCCESS', 'attachments': [{'file': 'existing'}],
                 'execute_desc': '[testagent-execution:' + digest + ']'}]
    monkeypatch.setattr(publisher, '_request', request)
    assert publisher.publish(1, [row], tmp_path)[0]['plan_id'] == 10


@pytest.mark.parametrize('plans', [None, ['TEST'], ['TEST', 'TEST']])
def test_publish_rejects_no_membership_or_duplicate_targets_before_writes(tmp_path, monkeypatch, plans):
    publisher = TmsExecutionPublisher(Settings(_env_file=None, TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test'))
    def request(client, path, **kwargs):
        assert 'body' not in kwargs
        return [{'id': 10, 'type': 'TEST'}] if path.endswith('/list') else {'case_list': []}
    monkeypatch.setattr(publisher, '_request', request)
    with pytest.raises(ValueError):
        publisher.publish(1, [{'id': 7, 'status': 'passed', 'actual': 'observed'}], tmp_path, plan_types=plans)


def test_process_lock_excludes_other_worker_and_releases_after_termination(tmp_path):
    path = tmp_path / 'worker.lock'
    script = ('import sys\nfrom pathlib import Path\nfrom manager.pipeline_lock import pipeline_lock\n'
              'with pipeline_lock(Path(sys.argv[1])):\n print("ready",flush=True)\n sys.stdin.read()\n')
    # Windows venv python.exe is a launcher; terminate the actual interpreter.
    worker = subprocess.Popen([getattr(sys, '_base_executable', sys.executable), '-c', script, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert worker.stdout.readline().strip() == 'ready'
        with pytest.raises(PipelineBusy):
            with pipeline_lock(path):
                pytest.fail('second worker acquired active lock')
    finally:
        worker.terminate(); worker.wait(timeout=10)
    with pipeline_lock(path):
        pass


def test_crashed_pipeline_resumes_and_honors_each_provider(tmp_path, monkeypatch):
    from manager.workflow_models import WorkflowModels
    monkeypatch.setattr(pipeline, 'ROOT', tmp_path)
    monkeypatch.setattr(pipeline, 'read_story', lambda *a: {'story_id': 1, 'story_name': 'demo'})
    monkeypatch.setattr(pipeline, 'prepare', lambda *a, **kw: {'story_id': 1, 'iteration': '20270101', 'status': 'review_input_ready'})
    monkeypatch.setattr(pipeline, 'discover_iteration', lambda *a, **kw: {'requirement_url': 'doc'})
    monkeypatch.setattr(pipeline, 'read_feishu_doc_value', lambda *a, **kw: 'demo\nrequirements')
    monkeypatch.setattr(pipeline, 'read_cases', lambda *a: [{'id': 1, 'case_name': '[Web] demo'}])
    monkeypatch.setattr(pipeline, 'collect_packet', lambda *a: {'repositories': [{'repository': 'demo', 'branch_sha': 'abc'}]})
    monkeypatch.setattr(pipeline, 'send_review', lambda *a, **kw: [])
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({1: {'TEST'}}, {2: 'TEST'}))
    monkeypatch.setattr('manager.review_flow._section_text', lambda *a: ('requirements', 1))
    state = tmp_path / 'state'
    state.mkdir()
    settings = Settings(_env_file=None, MANAGER_DATABASE_URL='sqlite:///' + (state / 'tasks.sqlite3').as_posix())
    catalog = SimpleNamespace(path=tmp_path / 'catalog.json', list=lambda: [
        {'key': 'DEMO', 'repositories': [], 'iteration_root_url': 'wiki'}])
    WorkflowModels(generate='openai', review='deepseek', ego='qoder_proxy', app='magpie',
                   magpie_models={'app': 'test-app-model'}).save(state / 'workflow_models.json')
    config = {'line': 'DEMO', 'stories': [1], 'browser': {'deployed_commits': {'demo': 'abc'}}}
    connection = sqlite3.connect(':memory:')
    connection.execute('create table runs(id text primary key,status text)')
    def crashed(choice, packet):
        assert choice.QA_MODEL_PROVIDER == 'deepseek'
        raise SystemExit('worker terminated')
    with pytest.raises(SystemExit): pipeline.cycle(config, settings, catalog, connection, reviewer=crashed)
    assert connection.execute('select status from runs').fetchone()[0] == 'running'
    def workload(*args):
        models = args[-2]
        assert models('ego') == {'model_provider': 'qoder_proxy'}
        assert models('app') == {'model_provider': 'magpie', 'magpie_model_id': 'test-app-model'}
        return {'status': 'completed', 'cases': [{'id': 1, 'status': 'passed', 'actual': 'observed'}]}, {'status': 'skipped'}
    monkeypatch.setattr(pipeline, 'execute_workload', workload)
    monkeypatch.setattr('tools.tms_execution.TmsExecutionPublisher', lambda *_: object())
    monkeypatch.setattr(pipeline, 'publish_outcomes', lambda *a, **kw: [])
    def reviewer(choice, packet):
        assert choice.QA_MODEL_PROVIDER == 'deepseek'
        return {'findings': []}
    assert pipeline.cycle(config, settings, catalog, connection, reviewer=reviewer)[0]['status'] == 'completed'
    assert pipeline.cycle(config, settings, catalog, connection, reviewer=crashed)[0]['status'] == 'already_processed'
    monkeypatch.setattr(pipeline, 'execution_plan_snapshot', lambda *a: ({}, {}))
    empty, = pipeline.cycle(config, settings, catalog, connection, reviewer=crashed)
    assert empty['status'] == 'waiting' and empty['plan_error'] == 'execution_plans_empty'
    assert connection.execute('select count(*) from runs').fetchone()[0] == 1


def test_confirmed_defect_keeps_original_case_and_deduplicates(tmp_path):
    knowledge = Knowledge(tmp_path / 'knowledge.sqlite3')
    run = {'story_id': 1, 'case_id': 7, 'executor': 'app', 'case_snapshot': {'id': 7, 'case_name': 'original'}}
    receipt = {'bug_id': 'external-42', 'bug_name': 'mismatch', 'bug_url': 'https://project.feishu.cn/demo/42'}
    entry = knowledge.remember_defect(run, receipt)
    assert knowledge.remember_defect(run, {**receipt, 'bug_name': 'renamed'}) == entry
    assert len(knowledge.recent('defect')) == 1
    linked = knowledge.get_defect(entry)
    assert (linked['story_id'], linked['case_id'], linked['executor']) == (1, 7, 'app')
    assert json.loads(linked['snapshot']) == run['case_snapshot']


def test_publish_api_passes_selected_plan_and_rejects_invalid_types(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from manager import api
    from manager.catalog import BusinessCatalog
    from manager.store import TaskStore
    monkeypatch.setattr(api, '__file__', str(tmp_path / 'manager/api.py'))
    run_id = 'a' * 32
    case = {'id': 7, 'case_name': '[Web] demo'}
    folder = tmp_path / 'results/manual_execution' / run_id
    folder.mkdir(parents=True)
    (folder / 'result.json').write_text(json.dumps({'run_id': run_id, 'story_id': 1, 'case_id': 7,
        'case_snapshot': case, 'cases': [{'id': 7, 'status': 'passed', 'screenshots': ['s.png']}]}), encoding='utf-8')
    settings = Settings(_env_file=None, MANAGER_API_TOKEN='test-token', MANAGER_ALLOW_LOCAL_TOKEN=True,
                        TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test')
    client = TestClient(api.create_app(settings, TaskStore('sqlite:///' + (tmp_path / 'tasks.sqlite3').as_posix()),
                                       catalog=BusinessCatalog(tmp_path / 'lines.json')))
    monkeypatch.setattr(pipeline, 'read_cases', lambda *a: [case])
    calls = []
    def publish(self, *a, **kwargs):
        calls.append(kwargs['plan_types']); return [{'plan_id': 10}]
    monkeypatch.setattr(TmsExecutionPublisher, 'publish', publish)
    url = '/v1/manual-execution/runs/' + run_id + '/publish'
    headers = {'Authorization': 'Bearer test-token'}
    assert client.post(url, headers=headers, json={'plan_types': ['TEST']}).status_code == 200
    assert calls == [['TEST']]
    assert client.post(url, headers=headers, json={'plan_types': []}).status_code == 422
    assert client.post(url, headers=headers, json={'plan_types': ['PROD']}).status_code == 422


def test_smoke_only_failed_case_can_reuse_result_to_create_defect(tmp_path, monkeypatch):
    publisher = TmsExecutionPublisher(Settings(_env_file=None, TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test'))
    (tmp_path / 's.png').write_bytes(b'\x89PNG\r\n\x1a\nfixture')
    bug = {'bug_id': '42', 'bug_name': 'smoke failure', 'bug_url': 'https://project.feishu.cn/demo/42'}
    def request(client, path, **kwargs):
        assert 'body' not in kwargs
        if path.endswith('/list'): return [{'id': 10, 'type': 'TEST'}, {'id': 11, 'type': 'TEST_SMOKE'}]
        if path.endswith('/10/cases'): return {'case_list': []}
        if path.endswith('/11/cases'): return {'case_list': [{'id': 7}]}
        assert path.endswith('/11/results')
        return [{'id': 99, 'execute_result': 'FAIL', 'execute_desc': '[testagent-defect-run:run]',
                 'attachments': [{'file': 'existing'}], 'bugs': [bug]}]
    monkeypatch.setattr(publisher, '_request', request)
    row = {'id': 7, 'status': 'failed', 'actual': 'observed mismatch', 'screenshots': ['s.png']}
    assert publisher.report_defect({'story_id': 1, 'run_id': 'run'}, row, tmp_path, {})['bug_id'] == '42'
