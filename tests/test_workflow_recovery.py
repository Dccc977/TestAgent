"""Exercise retry boundaries with a deterministic clock and no external services."""

from types import SimpleNamespace

import pytest

from manager import model_retry, test_data_recovery, workflow_jobs


def test_resource_backoff_survives_restart_and_stops(tmp_path, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(workflow_jobs.time, 'time', lambda: clock[0])
    monkeypatch.setattr(workflow_jobs, 'Thread', lambda target, **kw: SimpleNamespace(start=target))
    path = tmp_path / 'runs.db'
    jobs = workflow_jobs.WorkflowJobs(path)
    calls = []

    def worker(job, payload):
        calls.append(job['id'])
        jobs.finish(job, {'reason': 'pipeline_worker_active'}, automatic=job['state'] == 'retrying')

    job = jobs.submit('tester', 'demo', 1, {'story_id': 1}, worker)
    for attempt, delay in enumerate((15, 60, 300), start=1):
        jobs = workflow_jobs.WorkflowJobs(path)
        saved = jobs.get('tester', 'demo', story_id=1)
        assert saved['state'] == 'retrying'
        assert saved['result']['retry_at'] == clock[0] + delay
        assert saved['result']['retry_count'] == attempt
        assert jobs.submit('tester', 'demo', 1, {}, worker)['id'] == job['id']
        jobs.retry_due(worker)
        assert len(calls) == attempt
        clock[0] += delay
        jobs.retry_due(worker)
    assert calls == [job['id']] * 4
    assert jobs.get('tester', 'demo', story_id=1)['state'] == 'waiting'


@pytest.mark.parametrize('reason,confirmed', [
    ('execution_interrupted_check_required', False),
    ('workflow_inputs_changed', False),
    ('execution_resource_busy', True),
])
def test_sensitive_retries_stay_manual(tmp_path, monkeypatch, reason, confirmed):
    monkeypatch.setattr(workflow_jobs, 'Thread', lambda target, **kw: SimpleNamespace(start=target))
    jobs = workflow_jobs.WorkflowJobs(tmp_path / 'runs.db')
    job = jobs.submit('tester', 'demo', 1, {}, lambda job, _: jobs.finish(
        job, {'status': 'blocked', 'reason': reason}, confirmed=confirmed))
    assert job['state'] == 'waiting'
    jobs.retry_due(lambda *_: pytest.fail('unexpected retry'))


def test_retry_only_model_call(monkeypatch):
    delays = []
    monkeypatch.setattr(model_retry.time, 'sleep', delays.append)
    exc = RuntimeError()
    exc.status_code = 429

    def create():
        if len(delays) < 2:
            raise exc
        return 'decision'

    client = SimpleNamespace(responses=SimpleNamespace(create=create), max_retries=2)
    assert model_retry.request_decision(client) == 'decision'
    assert client.max_retries == 0
    assert delays == [2, 5]
    exc.code = 'insufficient_quota'
    delays.clear()
    with pytest.raises(RuntimeError):
        model_retry.request_decision(client)
    assert not delays


@pytest.mark.parametrize('ready', [False, True])
def test_missing_receipt_after_data_preparation_needs_confirmation(tmp_path, monkeypatch, ready):
    monkeypatch.setattr(test_data_recovery, 'ROOT', tmp_path)
    (tmp_path / 'results').mkdir()
    lookup = {'status': 'ready', 'fixture': 'sample'} if ready else {'status': 'not_found'}
    monkeypatch.setattr(test_data_recovery, 'fixture_call', lambda *_: lookup)
    result = test_data_recovery.run_with_test_data(
        lambda *_: {'reason': 'executor_failed'}, {'cases': [{'id': 1}], 'prepare_test_data': True},
        tmp_path, SimpleNamespace(QA_TEST_DATA_COMMAND=['adapter']), target='app',
        knowledge=SimpleNamespace(search=lambda *a, **kw: []))
    assert result['cases'][0]['reason'] == 'execution_interrupted_check_required'
