"""任务服务的持久化、幂等、权限及执行生命周期。"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config import Settings
from manager.api import create_app
from manager.store import TaskStore
from manager.store import Approval
from manager.worker import run_once
from sqlalchemy.orm import Session


def _settings(tmp_path):
    return Settings(MANAGER_API_TOKEN="manager-secret", MANAGER_DATABASE_URL="sqlite:///" +
                    (tmp_path / "tasks.db").as_posix(), CODE_ROOT=str(tmp_path),
                    MANAGER_WORKER_TIMEOUT_SECONDS=10)


def _body():
    return {"project_id": "1001", "requirement_url": "https://example.feishu.cn/docx/example",
            "design_urls": [], "git_ref": "HEAD", "code_path": ".", "kind": "generate",
            "platform_backend": "tms"}


def test_api_requires_auth_and_persists_idempotent_task(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200 and "质量工作台" in page.text
    assert client.get("/v1/tasks?project_id=1001").status_code == 401
    headers = {"Authorization": "Bearer manager-secret", "Idempotency-Key": "request-001"}
    health = client.get("/v1/health", headers=headers).json()
    assert health["database"] == "ready" and "manager-secret" not in str(health)
    first = client.post("/v1/tasks", json=_body(), headers=headers)
    assert first.status_code == 201 and first.json()["created"] is True
    second = client.post("/v1/tasks", json=_body(), headers=headers)
    assert second.json()["created"] is False
    assert second.json()["task"]["task_id"] == first.json()["task"]["task_id"]
    changed = {**_body(), "git_ref": "other-ref"}
    assert client.post("/v1/tasks", json=changed, headers=headers).status_code == 409
    store_after_restart = TaskStore(settings.MANAGER_DATABASE_URL)
    assert store_after_restart.get(first.json()["task"]["task_id"])["status"] == "QUEUED"
    assert len(store_after_restart.audit(first.json()["task"]["task_id"])) == 1


def test_credential_save_updates_workbench_and_keeps_values_private(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("# keep this comment\nTMS_TOKEN=old-test-token\nAGENT_RUNTIME=openai\n", encoding="utf-8")
    monkeypatch.setitem(Settings.model_config, "env_file", env_file)
    for key in ("TMS_TOKEN", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "QODER_PROXY_API_KEY",
                "MAGPIE_API_KEY", "MAGPIE_API_BASE"):
        monkeypatch.delenv(key, raising=False)

    settings = _settings(tmp_path)
    client = TestClient(create_app(settings))
    headers = {"Authorization": "Bearer manager-secret"}
    path = "/v1/config/credentials/tms"
    assert client.put(path, json={"value": "unauthorized-test-token"}).status_code == 401
    malformed = client.put(path, headers=headers, json={"value": ["hidden-test-token"]})
    assert malformed.status_code == 422 and "hidden-test-token" not in malformed.text
    for provider, name, value in (
        ("tms", "TMS_TOKEN", "new-test-token"),
        ("openai", "OPENAI_API_KEY", "test-openai"),
        ("deepseek", "DEEPSEEK_API_KEY", "test-deepseek"),
        ("qoder", "QODER_PROXY_API_KEY", "test-'qoder\\key"),
        ("magpie", "MAGPIE_API_KEY", "test-magpie"),
    ):
        saved = client.put(f"/v1/config/credentials/{provider}", headers=headers, json={"value": value})
        assert saved.status_code == 200 and saved.json() == {"configured": True}
        assert getattr(settings, name) == getattr(Settings(), name) == value
        assert value not in client.get("/", headers=headers).text
        assert value not in client.get("/v1/health", headers=headers).text
    health = client.get("/v1/health", headers=headers).json()
    assert health["tms_token_configured"] and all(health["model_keys_configured"].values())
    assert client.put("/v1/config/credentials/magpie-url", headers=headers,
                      json={"value": "https://gateway.example/v1"}).status_code == 200
    assert Settings().MAGPIE_API_BASE == "https://gateway.example/v1"
    page = client.get("/", headers=headers).text
    assert 'id="magpie-url"' in page and 'id="magpie-key"' in page
    for provider in ("openai", "deepseek", "qoder"):
        assert f'id="{provider}-value"' not in page
    content = env_file.read_text(encoding="utf-8")
    assert "# keep this comment" in content and "AGENT_RUNTIME=openai" in content
    assert "old-test-token" not in content


def test_test_data_configuration_is_saved_and_admin_only(tmp_path):
    from manager.test_data_profiles import TestDataProfiles

    settings = _settings(tmp_path)
    client = TestClient(create_app(settings))
    headers = {"Authorization": "Bearer manager-secret"}
    path = "/v1/config/test-data"
    body = {"name": "职位对照", "product_line": "DEMO", "target": "app", "story_id": 10001,
            "accounts": ["测试账号甲"], "stores": ["测试门店"], "allowed_changes": ["position_grants"]}
    assert client.get(path).status_code == 401
    assert client.put(path, json=body).status_code == 401
    assert client.put(path, headers=headers, json={**body, "environment": "PROD"}).status_code == 422
    assert client.put(path, headers=headers, json=body).status_code == 200
    specific = {**body, "case_id": 20001, "name": "双账号对照", "accounts": ["测试账号甲", "测试账号乙"]}
    assert client.put(path, headers=headers, json=specific).status_code == 200
    profiles = TestDataProfiles(next(tmp_path.rglob('test_data_profiles.sqlite3')))
    assert profiles.match(10001, "app", 20001)["accounts"] == specific["accounts"]
    assert profiles.match(10001, "app", 20002)["accounts"] == body["accounts"]
    assert profiles.match(10001, "app", 20002)["data_items"] == {
        "测试账号": body["accounts"], "测试范围": body["stores"]
    }
    assert profiles.match(10001, "ego", 20001) is None
    updated = {**specific, "data_items": {"测试账号": ["账号丙"], "订单状态": ["待付款", "已取消"]},
               "allowed_changes": ["orders.reset_state"]}
    assert client.put(path, headers=headers, json=updated).status_code == 200
    profile = profiles.match(10001, "app", 20001)
    assert profile["data_items"] == updated["data_items"]
    assert profile["accounts"] == ["账号丙"] and profile["stores"] == []
    assert profile["allowed_changes"] == ["orders.reset_state"]
    assert client.put(path, headers=headers, json={**updated, "allowed_changes": ["*"]}).status_code == 422
    assert client.delete(path + "/10001/app?case_id=20001", headers=headers).status_code == 200
    assert len(client.get(path, headers=headers).json()["profiles"]) == 1


@pytest.mark.parametrize(
    ("titles", "leaf_count", "expected_status"),
    [(["【接口】订单查询"], 1, 201), (["其他需求"], 1, 409),
     (["订单查询", "订单查询"], 1, 409), (["订单查询"], 0, 409),
     (["订单查询"], 2, 409)],
)
def test_generate_target_is_matched_in_the_selected_iteration(tmp_path, monkeypatch, titles, leaf_count, expected_status):
    from manager import tms_target

    settings = _settings(tmp_path)
    client = TestClient(create_app(settings))
    headers = {"Authorization": "Bearer manager-secret", "Idempotency-Key": "auto-request-1"}
    source = "https://example.feishu.cn/wiki/Example"
    title = "【接口】订单查询" if len(titles) == 1 and titles[0].startswith("【") else "订单查询"

    def read_title(reference, config):
        assert reference == source
        return title

    def stories(config, iteration):
        assert iteration == 500
        return [{"story_id": i + 100, "story_name": name} for i, name in enumerate(titles)]

    class TmsClient:
        def __init__(self, config):
            pass

        def request(self, method, path, *, body):
            assert (method, path, body) == ("POST", "/stories/tree", {"story_id": 100})
            return {"type": "DIR", "id": 400, "story_id": 100, "children": [
                {"type": "DIR", "id": 800, "story_id": 999, "children": []},
                *({"type": "DIR", "id": 401 + i, "story_id": 100, "children": []}
                  for i in range(leaf_count)),
            ]}

        def close(self):
            pass

    monkeypatch.setattr(tms_target, "read_feishu_doc_title", read_title)
    monkeypatch.setattr(tms_target, "iteration_stories", stories)
    monkeypatch.setattr(tms_target, "TmsClient", TmsClient)
    response = client.post("/v1/tasks", json={
        "requirement_url": source, "tms_iteration_id": 500, "direct_publish": True,
    }, headers=headers)
    assert response.status_code == expected_status
    tasks = client.get("/v1/tasks?project_id=401", headers=headers).json()["tasks"]
    if expected_status == 201:
        assert response.json()["tms_target"]["directory_id"] == 401
        assert tasks[0]["project_id"] == "401"
    else:
        assert not tasks


def test_retry_requires_failed_state_and_matching_version(tmp_path):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    task, _ = store.create(_body(), idempotency_key="request-002", actor="local-user")
    client = TestClient(create_app(settings, store))
    headers = {"Authorization": "Bearer manager-secret"}
    path = f"/v1/tasks/{task['task_id']}/retry"
    assert client.post(path, json={"expected_state_version": 0}, headers=headers).status_code == 409
    claimed = store.claim_next()
    assert claimed["status"] == "RUNNING"
    failed = store.finish(task["task_id"], success=False, artifacts={"exit_code": 1},
                          expected_state_version=claimed["state_version"])
    assert client.post(path, json={"expected_state_version": 1}, headers=headers).status_code == 409
    retried = client.post(path, json={"expected_state_version": failed["state_version"]}, headers=headers)
    assert retried.status_code == 200 and retried.json()["status"] == "QUEUED"
    assert client.post(path, json={"expected_state_version": failed["state_version"]}, headers=headers).status_code == 409
    audit = client.get(f"/v1/tasks/{task['task_id']}/trace", headers=headers).json()["audit"]
    assert [event["action"] for event in audit] == ["task.create", "task.claim", "task.finish", "task.retry"]


def test_worker_runs_tms_draft_then_waits_for_approval(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    task, _ = store.create(_body(), idempotency_key="request-003", actor="local-user")
    calls = []
    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if "generate" in command:
            for option in ("--output", "--trace", "--audit", "--report"):
                path = Path(command[command.index(option) + 1])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"ok": True}), encoding="utf-8")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr("manager.worker.subprocess.run", fake_run)
    result = run_once(store, settings)
    assert result["status"] == "AWAITING_APPROVAL"
    assert "--write" not in calls[0][0]
    assert calls[0][1]["env"]["ENABLE_AUTO_WRITE"] == "false"
    assert store.get(task["task_id"])["status"] == "AWAITING_APPROVAL"
    client = TestClient(create_app(settings, store))
    headers = {"Authorization": "Bearer manager-secret"}
    assert client.get(f"/v1/tasks/{task['task_id']}/output", headers=headers).json() == {"ok": True}
    assert client.get(f"/v1/tasks/{task['task_id']}/report", headers=headers).status_code == 200
    assert run_once(store, settings) is None
    approval = client.get(f"/v1/tasks/{task['task_id']}", headers=headers).json()["approval"]
    assert approval["status"] == "PENDING"
    assert len(calls) == 1
    assert run_once(store, settings) is None


def test_direct_tms_generation_automatically_publishes_and_records_operator(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    client = TestClient(create_app(settings, store))
    headers = {"Authorization": "Bearer manager-secret", "Idempotency-Key": "direct-tms-test"}
    legacy, _ = store.create(_body(), idempotency_key="legacy-tms-test", actor="local-user")
    task = client.post("/v1/tasks", headers=headers, json={**_body(), "direct_publish": True}).json()["task"]
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "generate" in command:
            for option in ("--output", "--trace", "--audit"):
                path = Path(command[command.index(option) + 1])
                path.write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("manager.worker.subprocess.run", fake_run)
    assert run_once(store, settings, direct_only=True)["status"] == "PUBLISH_QUEUED"
    assert store.approval_for_task(task["task_id"]) is None
    assert run_once(store, settings, direct_only=True)["status"] == "SUCCEEDED"
    assert "generate" in calls[0] and "--write" not in calls[0]
    assert "publish" in calls[1] and "--write" in calls[1]
    assert run_once(store, settings, direct_only=True) is None
    assert store.get(legacy["task_id"])["status"] == "QUEUED"
    assert store.recent_tms_publications()[0]["actor"] == "local-user"


def test_review_task_needs_design_and_report_is_guarded(tmp_path):
    settings = _settings(tmp_path)
    client = TestClient(create_app(settings))
    headers = {"Authorization": "Bearer manager-secret", "Idempotency-Key": "request-004"}
    body = {**_body(), "kind": "review"}
    assert client.post("/v1/tasks", json=body, headers=headers).status_code == 422
    body["design_urls"] = ["https://example.feishu.cn/docx/design"]
    response = client.post("/v1/tasks", json=body, headers=headers)
    assert response.status_code == 201
    task_id = response.json()["task"]["task_id"]
    assert client.get(f"/v1/tasks/{task_id}/report").status_code == 401
    assert client.get(f"/v1/tasks/{task_id}/report", headers=headers).status_code == 404


def test_changed_draft_invalidates_approval(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    task, _ = store.create({**_body(), "platform_backend": "custom"},
                           idempotency_key="request-005", actor="local-user")
    def fake_run(command, **kwargs):
        for option in ("--output", "--trace", "--audit"):
            path = Path(command[command.index(option) + 1])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr("manager.worker.subprocess.run", fake_run)
    pending = run_once(store, settings)
    approval = store.approval_for_task(task["task_id"])
    Path(pending["artifacts"]["output"]).write_text('{"changed":true}', encoding="utf-8")
    client = TestClient(create_app(settings, store))
    response = client.post(f"/v1/approvals/{approval['approval_id']}/decision",
                           headers={"Authorization": "Bearer manager-secret"},
                           json={"decision": "approve", "revision": pending["state_version"]})
    assert response.status_code == 409
    assert store.get(task["task_id"])["status"] == "AWAITING_APPROVAL"


def test_failed_publication_retries_same_approved_content(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    task, _ = store.create({**_body(), "platform_backend": "custom"},
                           idempotency_key="request-006", actor="local-user")
    publishes = 0
    def fake_run(command, **kwargs):
        nonlocal publishes
        if "generate" in command:
            for option in ("--output", "--trace", "--audit"):
                path = Path(command[command.index(option) + 1])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        publishes += 1
        return SimpleNamespace(returncode=1 if publishes == 1 else 0)
    monkeypatch.setattr("manager.worker.subprocess.run", fake_run)
    pending = run_once(store, settings)
    approval = store.approval_for_task(task["task_id"])
    store.decide(approval["approval_id"], decision="approve", revision=pending["state_version"], reviewer="local-user")
    failed = run_once(store, settings)
    assert failed["status"] == "FAILED" and failed["error_code"] == "PUBLISH_FAILED"
    retried = store.retry(task["task_id"], expected_state_version=failed["state_version"],
                          actor="local-user", stale_after_seconds=10)
    assert retried["status"] == "PUBLISH_QUEUED"
    assert run_once(store, settings)["status"] == "SUCCEEDED"
    assert publishes == 2


def test_expired_approval_can_regenerate_draft(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    task, _ = store.create({**_body(), "platform_backend": "custom"},
                           idempotency_key="request-007", actor="local-user")
    def fake_run(command, **kwargs):
        for option in ("--output", "--trace", "--audit"):
            path = Path(command[command.index(option) + 1])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr("manager.worker.subprocess.run", fake_run)
    pending = run_once(store, settings)
    approval = store.approval_for_task(task["task_id"])
    with Session(store.engine) as session:
        row = session.get(Approval, approval["approval_id"])
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    client = TestClient(create_app(settings, store))
    response = client.post(f"/v1/approvals/{approval['approval_id']}/decision",
                           headers={"Authorization": "Bearer manager-secret"},
                           json={"decision": "approve", "revision": pending["state_version"]})
    assert response.status_code == 409
    failed = store.get(task["task_id"])
    assert failed["error_code"] == "APPROVAL_EXPIRED"
    store.retry(task["task_id"], expected_state_version=failed["state_version"],
                actor="local-user", stale_after_seconds=10)
    new_pending = run_once(store, settings)
    assert new_pending["status"] == "AWAITING_APPROVAL"
    assert store.approval_for_task(task["task_id"])["status"] == "PENDING"
