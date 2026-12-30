import json
import time
from threading import Event

from config import Settings
from fastapi.testclient import TestClient
from manager.api import create_app, FixedWorkflowRequest
from manager.catalog import BusinessCatalog
from manager import qa_pipeline


def test_fixed_workflow_requires_qa_and_uses_configured_environment(tmp_path, monkeypatch):
    settings = Settings(MANAGER_API_TOKEN='test-secret', MANAGER_DATABASE_URL='sqlite:///' +
                        (tmp_path / 'manager.sqlite3').as_posix(), _env_file=None)
    catalog = BusinessCatalog(tmp_path / 'business_lines.json')
    catalog.upsert_line('DEMO', 'DEMO', 'https://example.feishu.cn/docx/test')
    (tmp_path / 'qa_pipeline_config.json').write_text(json.dumps({
        'stories': [1], 'app': {'udid': 'emulator-5554', 'enabled': False},
        'browser': {'deployed_commits': {'web': 'sha'}}, 'defects': {'assignee_id': 'qa'}}), encoding='utf-8')
    calls = []
    def cycle(config, settings, selected_catalog, connection, **kwargs):
        calls.append(config)
        assert kwargs['knowledge'].path == tmp_path / 'test_knowledge.sqlite3'
        assert kwargs['workflow_preferences'].review == settings.AGENT_RUNTIME
        assert selected_catalog is catalog
        assert config['stories'] == [1209]
        assert config['browser']['deployed_commits'] == {'web': 'sha'}
        assert config['defects']['assignee_id'] == 'qa'
        return [{'story_id': 1209, 'status': 'completed'}]
    monkeypatch.setattr(qa_pipeline, 'cycle', cycle)
    app = create_app(settings, catalog=catalog)
    route = next(route for route in app.routes if route.path == '/v1/business-lines/{line_key}/qa-workflow')
    assert [dependency.call.__name__ for dependency in route.dependant.dependencies] == ['qa_auth']
    for _ in range(2):
        response = route.endpoint('DEMO', FixedWorkflowRequest(story_id=1209), 'qa@test')
        assert response['results'][0]['status'] == 'completed'
    assert len(calls) == 2  # resource reservations are released after each run


def test_fixed_workflow_screenshot_requires_run_access_and_case_evidence(tmp_path, monkeypatch):
    run_id = 'a' * 64
    monkeypatch.setattr(qa_pipeline, 'ROOT', tmp_path)
    folder = qa_pipeline.workflow_result_directory(1209, run_id)
    image = b'\x89PNG\r\n\x1a\nexample'
    for case_id, target in [(7, 'web'), (8, 'app')]:
        directory = (folder / 'app' if target == 'app' else folder) / f'case-{case_id}' / 'attempt-1'
        directory.mkdir(parents=True)
        (directory / 'image.png').write_bytes(image)
    (folder / 'result.json').write_text(json.dumps({'case_details': [
        {'id': 7, 'target': 'ego', 'screenshots': ['case-7/attempt-1/image.png', 'app/case-8/attempt-1/image.png']},
        {'id': 8, 'target': 'app', 'screenshots': ['case-8/attempt-1/image.png']},
    ]}), encoding='utf-8')
    settings = Settings(MANAGER_API_TOKEN='test-secret', MANAGER_DATABASE_URL='sqlite:///' +
                        (tmp_path / 'manager.sqlite3').as_posix(), _env_file=None)
    catalog = BusinessCatalog(tmp_path / 'business_lines.json')
    catalog.upsert_line('DEMO', 'DEMO', 'https://example.feishu.cn/docx/test')
    app = create_app(settings, catalog=catalog)
    client = TestClient(app)
    monkeypatch.setattr(qa_pipeline, 'cycle', lambda *a, **kw: [{'story_id': 1209, 'run_id': run_id}])
    auth = {'Authorization': 'Bearer test-secret'}
    url = f'/v1/qa-workflow/1209/{run_id}/cases'
    assert client.get(url + '/7/screenshots/0').status_code == 401
    assert client.get(url + '/7/screenshots/0', headers=auth).status_code == 404
    assert client.post('/v1/business-lines/DEMO/qa-workflow', headers=auth, json={'story_id': 1209}).status_code == 200
    for case_id in (7, 8):
        response = client.get(f'{url}/{case_id}/screenshots/0', headers=auth)
        assert response.status_code == 200 and response.content == image
        assert response.headers['content-type'] == 'image/png' and response.headers['cache-control'] == 'no-store'
    assert client.get(url + '/7/screenshots/1', headers=auth).status_code == 404
    assert client.get(url + '/8/screenshots/1', headers=auth).status_code == 404
    dependency = next(route for route in app.routes if route.name == 'fixed_workflow_screenshot').dependant.dependencies[0]
    app.dependency_overrides[dependency.call] = lambda: 'other-qa'
    assert client.get(url + '/7/screenshots/0').status_code == 404


def test_background_workflow_has_persistent_live_state_and_same_id_on_resume(tmp_path, monkeypatch):
    settings = Settings(MANAGER_API_TOKEN='test-secret', MANAGER_DATABASE_URL='sqlite:///' +
                        (tmp_path / 'manager.sqlite3').as_posix(), _env_file=None)
    catalog = BusinessCatalog(tmp_path / 'business_lines.json')
    catalog.upsert_line('DEMO', 'DEMO', 'https://example.feishu.cn/docx/test')
    start, release = Event(), Event()
    arguments = []
    artifact = 'a' * 64

    def cycle(config, settings, catalog, connection, *, progress, pinned_run_id, confirmed, **kwargs):
        arguments.append((pinned_run_id, confirmed))
        progress('execution', {'story_id': 1209, 'run_id': artifact, 'active_case': 7})
        start.set()
        assert release.wait(5)
        if pinned_run_id:
            return [{'story_id': 1209, 'status': 'completed', 'run_id': artifact, 'case_details': []}]
        return [{'story_id': 1209, 'status': 'waiting', 'run_id': artifact, 'case_details': [
            {'id': 7, 'status': 'blocked', 'reason': 'execution_interrupted_check_required'}]}]

    monkeypatch.setattr(qa_pipeline, 'cycle', cycle)
    app = create_app(settings, catalog=catalog)
    client = TestClient(app)
    headers = {'Authorization': 'Bearer test-secret'}
    route = '/v1/business-lines/DEMO/qa-workflow/runs'
    body = {'story_id': 1209}
    first = client.post(route, headers=headers, json=body)
    assert first.status_code == 202 and start.wait(3)
    run_id = first.json()['run']['id']
    try:
        duplicate = client.post(route, headers=headers, json=body).json()['run']
        assert duplicate['id'] == run_id and duplicate['result']['active_case'] == 7
        refresh = TestClient(create_app(settings, catalog=catalog))
        latest = refresh.get(route + '/latest', headers=headers, params=body).json()['run']
        assert latest['id'] == run_id and latest['stage'] == 'execution'
        assert refresh.get(route + '/' + run_id).status_code == 401
    finally:
        release.set()

    def wait_for_state(state):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            run = refresh.get(route + '/' + run_id, headers=headers).json()['run']
            if run['state'] == state:
                return
            time.sleep(0.02)
        raise AssertionError(f'Run did not reach {state}')

    wait_for_state('waiting')
    path = route + '/' + run_id + '/resume'
    assert refresh.post(path, headers=headers, json={'confirmed_case_ids': [8]}).status_code == 422
    assert refresh.post(path, headers=headers, json={'confirmed_case_ids': [7]}).json()['run']['id'] == run_id
    wait_for_state('completed')
    assert arguments == [(None, []), (artifact, [7])]
