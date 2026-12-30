from types import SimpleNamespace

import pytest

from manager import test_data_recovery as recovery


def test_fixed_workflow_prepares_and_restores_before_any_unprepared_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, 'ROOT', tmp_path)
    (tmp_path / 'results').mkdir()
    folder = tmp_path / 'run'
    folder.mkdir()
    calls = []
    def fixture(command, action, path):
        calls.append(action)
        return {'lookup': {'status': 'needs_configuration', 'fixture': 'isolated TEST fixture'},
                'apply': {'status': 'ready', 'fixture': 'created TEST fixture'},
                'restore': {'status': 'restored'}}[action]
    monkeypatch.setattr(recovery, 'fixture_call', fixture)
    def run(request, directory):
        calls.append('execute')
        assert request['test_data_fixture'] == 'created TEST fixture'
        return {'cases': [{'id': 42, 'status': 'passed', 'actual': 'observed', 'screenshots': ['pass.png']}]}
    result = recovery.run_with_test_data(run, {'cases': [{'id': 42}], 'prepare_test_data': True}, folder,
        SimpleNamespace(QA_TEST_DATA_COMMAND=['fixture']), target='app',
        knowledge=SimpleNamespace(search=lambda *a, **kw: []))
    assert calls == ['lookup', 'apply', 'execute', 'restore']
    assert result['cases'][0]['status'] == 'passed'
    assert result['cases'][0]['screenshots'] == ['retry-42/pass.png']


def test_profile_reaches_executor_and_limits_fixture_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, 'ROOT', tmp_path)
    (tmp_path / 'results').mkdir()
    folder = tmp_path / 'run'
    folder.mkdir()
    profile = {'name': '仅职位', 'accounts': ['测试甲'], 'allowed_changes': ['position_grants']}
    profiles = SimpleNamespace(match=lambda story, target, case: profile)
    knowledge = SimpleNamespace(search=lambda *args, **kwargs: [])

    def fixture(command, action, path):
        assert action == 'lookup'
        return {'status': 'needs_configuration', 'fixture': '测试门店', 'change': 'store_visibility'}

    def run(request, directory):
        assert request['test_data_profiles']['42'] == profile
        return {'cases': [{'id': 42, 'status': 'blocked', 'actual': '缺门店视野', 'test_data_missing': True}]}

    monkeypatch.setattr(recovery, 'fixture_call', fixture)
    result = recovery.run_with_test_data(run, {'story_id': 1, 'cases': [{'id': 42}]}, folder,
                                         SimpleNamespace(QA_TEST_DATA_COMMAND=['fixture']), target='app',
                                         knowledge=knowledge, profiles=profiles)
    assert result['test_data_configurations'] == ['仅职位']
    assert result['cases'][0]['data_recovery']['status'] == 'fixture_change_not_configured'


@pytest.mark.parametrize('restore_ok', [True, False])
def test_data_retry_requires_restored_fixture_before_passing(tmp_path, monkeypatch, restore_ok):
    monkeypatch.setattr(recovery, 'ROOT', tmp_path)
    (tmp_path / 'results').mkdir()
    execution = tmp_path / 'run'
    execution.mkdir()
    knowledge = SimpleNamespace(search=lambda *args, **kwargs: [
        {'title': '历史用例', 'content': '确认测试门店的可见范围', 'source': '用例平台需求 1'}])
    actions = []

    def fixture(command, action, request_path):
        actions.append(action)
        assert request_path.is_file()
        if action == 'lookup':
            return {'status': 'needs_configuration', 'fixture': '专用账号'}
        if action == 'apply':
            return {'status': 'ready', 'fixture': '专用账号已配置'}
        return {'status': 'restored' if restore_ok else 'failed'}

    monkeypatch.setattr(recovery, 'fixture_call', fixture)

    def run(request, directory):
        assert request['test_data_history']['42'][0]['title'] == '历史用例'
        if directory == execution:
            return {'cases': [{'id': 42, 'status': 'blocked', 'actual': '缺示例角色配置', 'test_data_missing': True}]}
        assert request['test_data_fixture'] == '专用账号已配置'
        return {'cases': [{'id': 42, 'status': 'passed', 'actual': '核对通过', 'screenshots': ['pass.png']}]}

    output = recovery.run_with_test_data(run, {'cases': [{'id': 42}]}, execution,
                                         SimpleNamespace(QA_TEST_DATA_COMMAND=['fixture']),
                                         target='app', knowledge=knowledge)
    row = output['cases'][0]
    assert actions == ['lookup', 'apply', 'restore']
    assert (tmp_path / 'results' / 'qa-test-data.lock').exists() is not restore_ok
    if restore_ok:
        assert row['status'] == 'passed'
        assert row['screenshots'] == ['retry-42/pass.png']
    else:
        assert row['status'] == 'blocked'
        assert row['data_recovery']['status'] == 'fixture_restore_pending'
