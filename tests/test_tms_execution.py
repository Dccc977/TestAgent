from types import SimpleNamespace

import pytest

from config import Settings
from tools.tms_execution import TmsExecutionPublisher, validate_results


def test_only_executed_passed_results_selected(tmp_path):
    rows = [{'id': 1, 'status': 'blocked'}, {'id': 2, 'status': 'failed'},
            {'id': 3, 'status': 'passed', 'actual': '查询显示10条'}]
    assert [r['id'] for r, _ in validate_results(rows, tmp_path)] == [3]


def test_invalid_evidence_and_duplicate_case_rejected(tmp_path):
    row = {'id': 1, 'status': 'passed', 'actual': '已显示', 'screenshots': ['../outside.png']}
    with pytest.raises(ValueError, match='证据目录'):
        validate_results([row], tmp_path)
    with pytest.raises(ValueError, match='重复'):
        validate_results([{'id': 1}, {'id': 1}], tmp_path)
    (tmp_path / 'fake.png').write_text('not an image')
    row['screenshots'] = ['fake.png']
    with pytest.raises(ValueError, match='PNG或JPEG'):
        validate_results([row], tmp_path)


def test_smoke_preflight_fails_before_any_write(tmp_path, monkeypatch):
    publisher = TmsExecutionPublisher(Settings(TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test', _env_file=None))
    calls = []
    def request(client, path, **kwargs):
        assert 'body' not in kwargs
        calls.append(path)
        if path.endswith('/list'):
            return [{'id': 10, 'type': 'TEST'}, {'id': 11, 'type': 'TEST_SMOKE'}]
        return {'case_list': [{'id': 1}]}
    monkeypatch.setattr(publisher, '_request', request)
    with pytest.raises(ValueError, match='必须有截图'):
        publisher.publish(1, [{'id': 1, 'status': 'passed', 'actual': '菜单已隐藏'}], tmp_path)
    assert not any(p.endswith('/result') for p in calls)


def test_existing_receipt_skips_duplicate_write(tmp_path, monkeypatch):
    publisher = TmsExecutionPublisher(Settings(TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test', _env_file=None))
    import hashlib
    import json
    marker = '[testagent-execution:' + hashlib.sha256(json.dumps([1, 10, 1, '已显示', []], ensure_ascii=False).encode()).hexdigest() + ']'
    def request(client, path, **kwargs):
        assert 'body' not in kwargs
        if path.endswith('/list'): return [{'id': 10, 'type': 'TEST'}]
        if path.endswith('/cases'): return {'case_list': [{'id': 1}]}
        return [{'id': 99, 'execute_result': 'SUCCESS', 'execute_desc': marker}]
    monkeypatch.setattr(publisher, '_request', request)
    receipt = publisher.publish(1, [{'id': 1, 'status': 'passed', 'actual': '已显示'}], tmp_path, plan_types=('TEST',))
    assert receipt[0]['status'] == 'already_published'


def test_uncertain_result_submission_is_reconciled_without_reposting(tmp_path, monkeypatch):
    import httpx

    publisher = TmsExecutionPublisher(Settings(TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test', _env_file=None))
    writes, history = [], []
    def request(client, path, *, body=None, params=None, read=True):
        if path.endswith('/list'):
            return [{'id': 10, 'type': 'TEST'}]
        if path.endswith('/cases'):
            return {'case_list': [{'id': 1}]}
        if path.endswith('/results'):
            return history
        writes.append(body)
        raise httpx.ReadTimeout('result response lost')
    monkeypatch.setattr(publisher, '_request', request)
    rows = [{'id': 1, 'status': 'passed', 'actual': '已显示'}]
    options = {'intent_folder': tmp_path / 'case-1'}
    with pytest.raises(httpx.ReadTimeout):
        publisher.publish(1, rows, tmp_path, **options)
    with pytest.raises(ValueError, match='未收到确认'):
        publisher.publish(1, rows, tmp_path, **options)
    assert len(writes) == 1
    history.append({'id': 99, 'execute_result': 'SUCCESS', 'execute_desc': writes[0]['execute_desc']})
    assert publisher.publish(1, rows, tmp_path, **options)[0]['status'] == 'already_published'
    assert len(writes) == 1


def test_publisher_rejects_replacement_tms_plan_before_any_write(tmp_path, monkeypatch):
    publisher = TmsExecutionPublisher(Settings(TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test', _env_file=None))
    def request(client, path, **kwargs):
        assert path.endswith('/list') and 'body' not in kwargs
        return [{'id': 11, 'type': 'TEST'}]
    monkeypatch.setattr(publisher, '_request', request)
    rows = [{'id': 1, 'status': 'passed', 'actual': '已显示'}]
    with pytest.raises(ValueError, match='执行计划已变化'):
        publisher.publish(1, rows, tmp_path, expected_plan_ids={10: 'TEST'}, plan_types=['TEST'])


@pytest.mark.parametrize('lost_response', [False, True])
def test_tms_defect_uses_failed_test_result_and_recovers_receipt(tmp_path, monkeypatch, lost_response):
    import httpx

    publisher = TmsExecutionPublisher(Settings(TMS_API_BASE='https://tms.example.test', TMS_TOKEN='test', _env_file=None))
    history = []
    writes = []
    bug = {'bug_id': '42', 'bug_name': 'Synthetic issue', 'bug_url': 'https://project.feishu.cn/example/issue/detail/42'}

    def request(client, path, *, body=None, params=None, read=True):
        if path.endswith('/list'):
            return [{'id': 10, 'type': 'TEST'}, {'id': 11, 'type': 'TEST_SMOKE'}]
        if path.endswith('/cases'):
            assert path.endswith('/10/cases')
            return {'case_list': [{'id': 1}]}
        if path.endswith('/results'):
            assert params == {'case_id': 1}
            return history
        assert not read
        writes.append(path)
        if path.endswith('/10/result'):
            assert body['execute_result'] == 'FAIL' and body['case_node_id'] == 1
            history.append({'id': 99, 'execute_result': 'FAIL', 'execute_desc': body['execute_desc'], 'bugs': []})
            return {'execute_result_id': 99}
        assert path == '/v1/results/99/defects'
        assert body['env'] == 'TEST' and body['assignee_id'] == 'owner'
        assert '&lt;unexpected&gt;' in body['description_html']
        history[0]['bugs'].append(bug)
        if lost_response:
            raise httpx.ReadTimeout('response lost')
        return bug

    monkeypatch.setattr(publisher, '_request', request)
    run = {'story_id': 1, 'run_id': 'synthetic-run'}
    row = {'id': 1, 'status': 'failed', 'actual': 'Observed mismatch'}
    defect = {'name': 'Synthetic issue', 'description': '<unexpected>', 'assignee_id': 'owner', 'level': 'MAJOR', 'prob': 'ALWAYS'}
    if lost_response:
        with pytest.raises(httpx.ReadTimeout):
            publisher.report_defect(run, row, tmp_path, defect)
    assert publisher.report_defect(run, row, tmp_path, defect) == {'result_id': 99, **bug}
    assert publisher.report_defect(run, row, tmp_path, defect)['bug_id'] == '42'
    assert len(writes) == 2
