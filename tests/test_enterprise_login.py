from urllib.parse import parse_qs, urlsplit
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi.testclient import TestClient

from config import Settings
from manager.api import create_app
from manager.enterprise_login import EnterpriseLogin


def test_feishu_login_roles_csrf_and_operator_audit(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, MANAGER_ALLOW_LOCAL_TOKEN=False, MANAGER_API_TOKEN="disabled-test-token",
        MANAGER_DATABASE_URL="sqlite:///" + (tmp_path / "workbench.db").as_posix(),
        FEISHU_APP_ID="app-test", FEISHU_APP_SECRET="secret-test",
        MANAGER_FEISHU_REDIRECT_URI="https://workbench.example/auth/feishu/callback",
        MANAGER_FEISHU_TENANT_KEY="tenant-test", MANAGER_FEISHU_ADMIN_OPEN_IDS=["ou_admin"],
    )
    app = create_app(settings)
    base_url = "https://workbench.example"
    admin = TestClient(app, base_url=base_url)
    tester = TestClient(app, base_url=base_url)
    headers = {"Origin": base_url, "X-Workbench-Request": "1"}

    def identity(_, code):
        return {"open_id": f"ou_{code}", "name": code,
                "tenant_key": "external" if code == "external" else "tenant-test"}

    monkeypatch.setattr(EnterpriseLogin, "fetch_identity", identity)

    def callback(client, code):
        entry = client.get("/auth/feishu", follow_redirects=False)
        state = parse_qs(urlsplit(entry.headers["location"]).query)["state"][0]
        query = {"code": code, "state": state}
        assert client.get("/auth/feishu/callback", params={**query, "state": "invalid"}).status_code == 400
        result = client.get("/auth/feishu/callback", params=query, follow_redirects=False)
        assert client.get("/auth/feishu/callback", params=query, follow_redirects=False).status_code == 400
        return result

    assert callback(tester, "external").status_code == 403
    assert tester.get("/v1/health", headers={"Authorization": "Bearer disabled-test-token"}).status_code == 401
    logged_in = callback(admin, "admin")
    assert logged_in.status_code == 303 and "HttpOnly" in logged_in.headers["set-cookie"]
    assert callback(tester, "tester").status_code == 303
    assert tester.get("/auth/session").json()["member"]["role"] == "viewer"
    assert tester.get("/v1/health").status_code == 200

    sync_payload = {"document_url": "https://example.feishu.cn/docx/testdoc", "iteration_id": 1}
    sync_path = "/v1/requirement-sync/jobs"
    assert tester.post(sync_path, json=sync_payload, headers=headers).status_code == 403
    assert admin.put("/v1/access/members/ou_tester?role=qa").status_code == 403
    assert admin.put("/v1/access/members/ou_tester?role=qa", headers=headers).status_code == 200
    assert tester.put("/v1/config/credentials/tms", json={"value": "sample"}, headers=headers).status_code == 403
    preferences = {"generate": "deepseek", "review": "qoder_proxy", "app": "openai", "ego": "deepseek"}
    assert tester.put("/v1/config/workflow-models", json=preferences, headers=headers).status_code == 403
    assert admin.put("/v1/config/workflow-models", json=preferences, headers=headers).json() == preferences
    assert tester.get("/v1/config/workflow-models").json() == preferences
    task = tester.post("/v1/tasks", json={
        "project_id": "123", "requirement_url": sync_payload["document_url"],
    }, headers={**headers, "Idempotency-Key": "workflow-test"}).json()["task"]
    from manager.store import TaskStore
    data = TaskStore(settings.MANAGER_DATABASE_URL).input_for_worker(task["task_id"])
    assert data["model_provider"] == "deepseek"
    monkeypatch.setattr("manager.api.run_live_collaborative_review", lambda *args, **kwargs: {"models": args[4]})
    review = tester.post("/v1/business-lines/demo/collaborative-review", headers=headers, json={
        "repository": "demo", "iteration": "latest", "requirement_title": "test",
    })
    assert review.json() == {"models": ["qoder_proxy"]}
    assert tester.post(sync_path, json=sync_payload).status_code == 403
    monkeypatch.setattr(app.state.requirement_sync, "start", lambda body: body)
    sync_job = tester.post(sync_path, json=sync_payload, headers=headers).json()
    assert sync_job["operator"] == "feishu:ou_tester" and sync_job["model_provider"] == "deepseek"

    monkeypatch.setattr("manager.qa_pipeline.read_cases", lambda *_: [
        {"id": 2, "case_name": "demo"},
        {"id": 3, "case_name": "[Web] 网页用例"},
        {"id": 4, "case_name": "[App] 应用用例"},
        {"id": 5, "case_name": "[接口] 接口用例"},
        {"id": 6, "case_name": "[App] 研发冒烟用例"},
    ])
    membership = {2: {"TEST", "TEST_SMOKE"}, 3: {"TEST"}, 4: {"TEST"}, 5: {"TEST"}}
    monkeypatch.setattr("manager.qa_pipeline.execution_plan_membership", lambda *_: membership)
    monkeypatch.setattr("tools.tms_execution.execution_plan_membership", lambda *_: membership)
    assert [row["id"] for row in tester.get("/v1/manual-execution/app/stories/1/cases").json()["cases"]] == [2, 4]
    assert [row["id"] for row in tester.get("/v1/manual-execution/ego/stories/1/cases").json()["cases"]] == [2, 3]
    assert tester.post("/v1/manual-execution/ego", json={"story_id": 1, "case_id": 4},
                       headers=headers).status_code == 422
    app_cases = tester.get("/v1/manual-execution/app/stories/1/cases").json()["cases"]
    assert app_cases[0]["plans"] == ["TEST_SMOKE", "TEST"]
    assert tester.post("/v1/manual-execution/app", json={
        "story_id": 1, "case_id": 6, "udid": "device", "package": "app.test",
    }, headers=headers).status_code == 422
    monkeypatch.setattr("manager.app_executor.execute",
                        lambda *_: {"cases": [{"id": 2, "status": "blocked", "actual": "simulated"}]})
    monkeypatch.setattr("utils.artifacts.write_text_atomic", lambda *_: None)
    response = tester.post("/v1/manual-execution/app", json={
        "story_id": 1, "case_id": 2, "udid": "device", "package": "app.test",
    }, headers=headers)
    assert response.status_code == 200
    audit = admin.get("/v1/access/audit").json()["events"]
    assert audit[0]["action"] == "test.execute" and audit[0]["status"] == "blocked"
    assert audit[0]["actor"] == "feishu:ou_tester" and audit[0]["target"]["case_id"] == 2
    assert audit[0]["target"]["model_provider"] == "openai"
    def ego(command, *_):
        assert command[-2:] == ["--provider", "deepseek"]
        return {"status": "blocked"}
    monkeypatch.setattr("manager.qa_pipeline.run_ego", ego)
    assert tester.post("/v1/manual-execution/ego", json={"story_id": 1, "case_id": 2},
                       headers=headers).status_code == 200
    assert tester.get("/v1/access/audit").status_code == 403
    assert tester.post("/auth/logout", headers=headers).status_code == 200
    assert tester.get("/v1/health").status_code == 401


def test_different_requirements_can_run_in_parallel(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, MANAGER_API_TOKEN="manager-test",
        MANAGER_DATABASE_URL="sqlite:///" + (tmp_path / "workbench.db").as_posix(),
    )
    app = create_app(settings)
    monkeypatch.setattr("manager.api.__file__", str(tmp_path / "manager" / "api.py"))
    jobs = [("app", 1, "device-a"), ("app", 2, "device-b"), ("ego", 1, ""), ("ego", 2, "")]
    entered = {(target, story): Event() for target, story, _ in jobs}
    ports = {}
    release = Event()

    def execute(target, payload):
        story = payload["cases"][0]["id"]
        if target == "app":
            ports[story] = payload["system_port"]
        entered[target, story].set()
        assert release.wait(10)
        return {"cases": [{"id": story, "status": "blocked", "actual": "simulated"}]}

    monkeypatch.setattr("manager.qa_pipeline.read_cases",
                        lambda _, story: [{"id": story, "case_name": "测试用例"}])
    monkeypatch.setattr("tools.tms_execution.execution_plan_membership",
                        lambda _, story: {story: {"TEST"}})
    monkeypatch.setattr("manager.app_executor.execute", lambda payload, *_: execute("app", payload))
    monkeypatch.setattr("manager.qa_pipeline.run_ego", lambda _, payload, __: execute("ego", payload))

    def request(target, story, device):
        body = {"story_id": story, "case_id": story, "udid": device, "package": "app.test"}
        with TestClient(app) as client:
            return client.post("/v1/manual-execution/" + target, json=body,
                               headers={"Authorization": "Bearer manager-test"})

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        active = [pool.submit(request, *job) for job in jobs]
        try:
            assert all(event.wait(5) for event in entered.values())
            assert request("app", 3, "device-a").status_code == 409
            assert request("ego", 1, "").status_code == 409
        finally:
            release.set()
        results = [job.result(timeout=5) for job in active]
    assert all(result.status_code == 200 for result in results)
    assert len({result.json()["result_folder"] for result in results}) == len(jobs)
    assert len(set(ports.values())) == 2
