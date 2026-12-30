from types import SimpleNamespace

from manager import fixed_execution as flow


def test_smoke_precedes_test_across_web_and_app_and_deduplicates(tmp_path, monkeypatch):
    calls = []
    cases = [{'id': 1, 'platform': 'ego'}, {'id': 2, 'platform': 'app'}, {'id': 1, 'platform': 'ego'}]
    membership = {1: {'TEST'}, 2: {'TEST', 'TEST_SMOKE'}}
    def run(runner, payload, folder, settings, **kwargs):
        case = payload['cases'][0]
        calls.append((case['id'], kwargs['target'], payload.get('driver')))
        return {'cases': [{'id': case['id'], 'status': 'passed', 'actual': 'observed', 'screenshots': ['screen.png']}]}
    monkeypatch.setattr(flow, 'run_with_test_data', run)
    config = {'browser': {'deployed_commits': {'repo': 'sha'}}, 'app': {'deployed_commits': {'repo': 'sha'}, 'enabled': False}}
    results = flow.execute_workload(cases, membership, lambda case: case['platform'], {'repo': 'sha'},
        config, tmp_path, None, None, lambda target: {}, 1209)
    assert calls == [(2, 'app', 'adb'), (1, 'ego', None)]
    assert all(result['status'] == 'completed' for result in results)
    flow.execute_workload(cases, membership, lambda case: case['platform'], {'repo': 'sha'},
        config, tmp_path, None, None, lambda target: {}, 1209)
    assert len(calls) == 2


def test_one_executor_error_does_not_stop_remaining_cases(tmp_path, monkeypatch):
    def run(runner, payload, *args, **kwargs):
        if payload['cases'][0]['id'] == 1:
            raise TimeoutError()
        return {'cases': [{'id': 2, 'status': 'passed', 'actual': 'observed'}]}
    monkeypatch.setattr(flow, 'run_with_test_data', run)
    result = flow.execute_cases(None, {'cases': [{'id': 1}, {'id': 2}]}, tmp_path, None, target='ego')
    assert [row['status'] for row in result['cases']] == ['blocked', 'passed']


def test_data_blocker_does_not_file_bug_and_defect_ledgers_are_per_case(tmp_path):
    calls = []
    class Writer:
        def publish(self, *args, **kwargs):
            assert kwargs.get('failed_run')
            return []
        def report_defect(self, run, row, folder, defect, *, receipt_folder, **kwargs):
            calls.append((row['id'], receipt_folder.name))
            assert 'expected' in defect['description']
            return {'bug_id': row['id']}
    cases = [{'id': n, 'expected_name': 'expected'} for n in range(1, 5)]
    rows = [{'id': n, 'status': 'failed', 'actual': 'observed mismatch', 'screenshots': ['s.png']} for n in range(1, 5)]
    rows[2]['test_data_missing'] = True
    rows[3].update(status='blocked')
    receipts = flow.publish_outcomes(Writer(), 1209, cases, [({'cases': rows}, tmp_path)], {'assignee_id': 'qa'}, 'run')
    assert calls == [(1, 'defect-1'), (2, 'defect-2')]
    assert len(receipts) == 4
    flow.publish_outcomes(Writer(), 1209, cases, [({'cases': rows}, tmp_path)], {'assignee_id': 'qa'}, 'run')
    assert calls == [(1, 'defect-1'), (2, 'defect-2')]


def test_failed_publication_does_not_stop_other_cases(tmp_path):
    class Writer:
        def publish(self, story, rows, folder, *, receipts, intent_folder):
            if rows[0]['id'] == 1:
                receipts.append({'plan_type': 'TEST_SMOKE', 'result_id': 10, 'status': 'SUCCESS'})
                raise TimeoutError()
            return ['saved']
    rows = [{'id': n, 'status': 'passed'} for n in (1, 2)]
    result = flow.publish_outcomes(Writer(), 1209, [], [({'cases': rows}, tmp_path)], {}, 'run')
    assert result[0]['publication_status'] == 'pending'
    assert result[0]['tms_results'][0]['result_id'] == 10
    assert result[1]['tms_results'] == ['saved']


def test_interrupted_case_is_not_replayed_without_confirmation(tmp_path, monkeypatch):
    (tmp_path / 'case-1' / 'attempt-1').mkdir(parents=True)
    calls = []
    def run(*args, **kwargs):
        calls.append('executed')
        return {'cases': [{'id': 1, 'status': 'passed'}]}
    monkeypatch.setattr(flow, 'run_with_test_data', run)
    payload = {'cases': [{'id': 1}]}
    first = flow.execute_cases(None, payload, tmp_path, None, target='ego')
    assert first['cases'][0]['reason'] == 'execution_interrupted_check_required' and not calls
    flow.execute_cases(None, payload, tmp_path, None, target='ego', confirmed=[1])
    flow.execute_cases(None, payload, tmp_path, None, target='ego')
    assert calls == ['executed']


def test_case_details_keep_blocked_and_missing_planned_cases():
    result = {'execution': {'status': 'blocked', 'reason': 'deployment_version_unverified'}, 'app_execution': {
        'cases': [{'id': 2, 'status': 'blocked', 'actual': '需要登录', 'screenshots': ['case-2/attempt-1/a.png']}]}}
    rows = flow.workflow_case_details([{'id': 1}, {'id': 2, 'target': 'app'}],
        {1: {'TEST'}, 2: {'TEST', 'TEST_SMOKE'}, 3: {'TEST_SMOKE'}}, lambda case: case.get('target'), result)
    assert [row['status'] for row in rows] == ['blocked', 'blocked', 'not_run']
    assert [row['reason'] for row in rows[:2]] == ['deployment_version_unverified', '需要登录']
    assert rows[1]['screenshots'] == ['case-2/attempt-1/a.png']
    assert rows[2]['plans'] == ['TEST_SMOKE']
