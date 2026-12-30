import json
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config import Settings
from manager import exploratory, qa_pipeline
from manager.api import create_app
from manager.collaborative_review import ReviewPacket
from manager.ego_executor import https_origin


@pytest.mark.parametrize(("target", "interrupted"), [("ego", False), ("app", False), ("ego", True)])
def test_exploratory_workflow_checks_evidence_and_executes_only_matched_cases(tmp_path, monkeypatch, target, interrupted):
    test_url = "https://test.example.invalid/app"
    commit = "a" * 40
    source = "历史订单仍可使用当前状态筛选"
    quote = "return filterByStatus(orders);"
    path = "src/orders.ts"
    evidence = ReviewPacket("demo", "orders", "20261130", "test", commit, "订单筛选", source, (commit,), (path,),
                            f"COMMIT {commit}\ndiff --git a/{path} b/{path}\n@@ -1 +1 @@\n+{quote}\n")
    case = {"case_name": "存量订单状态筛选", "precondition_name": "有历史订单",
            "action_name": "查询历史订单并筛选已取消", "expected_name": "只显示已取消的历史订单",
            "impact": "订单状态过滤被旧入口复用", "path": path, "code_quote": quote, "requirement_quote": source}
    valid_cases = [
        {**case, "case_name": f"历史订单按{status}筛选", "action_name": f"筛选{status}的历史订单",
         "expected_name": f"只显示{status}的历史订单"}
        for status in ("待支付", "已支付", "已取消", "已完成", "已退款")
    ]
    proposal = {"cases": [*valid_cases, {**case, "case_name": "无证据场景", "code_quote": "invented quote"}],
                "notes": []}
    monkeypatch.setattr(exploratory, "run_iteration_review", lambda *args, **kwargs: {})
    monkeypatch.setattr(exploratory, "build_review_packet", lambda *args, **kwargs: evidence)
    client = SimpleNamespace(responses=SimpleNamespace(
        create=lambda **kwargs: SimpleNamespace(output_text=json.dumps(proposal))))
    monkeypatch.setattr(exploratory, "qa_client", lambda *args, **kwargs: (client, "synthetic"))
    monkeypatch.setattr(exploratory, "EXPLORATORY_ROOT", tmp_path / "evidence")

    def runner(request, folder):
        assert request["exploratory"] is True
        if target == "ego":
            assert request["url"] == test_url
        else:
            assert request["udid"] == "emulator-5554" and request["package"] == "example.test.app"
        assert request["cases"] == [{"id": index, **case} for index, case in enumerate(valid_cases, 1)]
        (folder / "case.png").write_bytes(b"synthetic screenshot")
        rows = [{"id": case["id"], "status": "passed", "actual": case["expected_name"],
                 "screenshots": ["case.png"]} for case in request["cases"]]
        if interrupted:
            (folder / "ego_result.json").write_text(json.dumps({"cases": rows[:2]}), encoding="utf-8")
            raise subprocess.TimeoutExpired("synthetic-ego", 1800)
        return {"cases": rows}

    monkeypatch.setattr(qa_pipeline, "run_ego", lambda _command, request, folder: runner(request, folder))
    monkeypatch.setattr("manager.app_executor.execute", lambda request, folder, _settings: runner(request, folder))
    settings = Settings(_env_file=None, MANAGER_ALLOW_LOCAL_TOKEN=True, MANAGER_API_TOKEN="mock-admin",
                        REVIEW_EXTERNAL_ALLOWED=True, OPENAI_API_KEY="fake", TEST_WEB_URL=test_url,
                        MANAGER_DATABASE_URL=f"sqlite:///{(tmp_path / 'qa.sqlite3').as_posix()}")
    response = TestClient(create_app(settings)).post("/v1/business-lines/demo/exploratory-tests",
        json={"repository": "orders", "iteration": "20261130", "requirement_title": "订单筛选", "target": target,
              "udid": "emulator-5554", "package": "example.test.app"},
        headers={"Authorization": "Bearer mock-admin"})
    assert response.status_code == 200
    result = response.json()
    expected_statuses = ["passed", "passed", "blocked", "blocked", "blocked"] if interrupted else ["passed"] * 5
    assert [case["status"] for case in result["cases"]] == expected_statuses
    assert "无证据场景" in result["notes"][0]
    folder = tmp_path / "evidence" / result["run_id"]
    assert (folder / "plan.json").is_file() and (folder / "result.json").is_file()


def test_exploratory_actions_and_unverifiable_outcomes_are_blocked(tmp_path):
    assert exploratory.exploratory_action_allowed("tap", "查看详情")
    assert not exploratory.exploratory_action_allowed("click", "查询并提交")
    assert not exploratory.exploratory_action_allowed("press", "搜索")
    assert https_origin("http://test.example.invalid") is None
    assert https_origin("https://test.example.invalid:bad") is None
    rows = exploratory.observed_results([{"id": 1}, {"id": 2}],
        {"cases": [{"id": 1, "status": "passed", "actual": "已看到结果", "screenshots": ["../other.png"]}]}, tmp_path)
    assert [row["status"] for row in rows] == ["blocked", "blocked"]
