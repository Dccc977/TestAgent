"""协作 Review 的证据和外发边界。"""

import pytest
from fastapi.testclient import TestClient

from config import Settings
from manager.collaborative_review import Finding, ReviewPacket, run_collaborative_review
from manager.review_flow import build_review_packet, demo_collaborative_review, run_live_collaborative_review
from manager.api import create_app
from manager.catalog import BusinessCatalog


def packet():
    return ReviewPacket(
        business_line="DEMO", repository="service", iteration="20270116",
        branch="iter-service-I20270116", branch_sha="a" * 40,
        requirement_title="零值参数", requirement_text="配置为零时必须拒绝执行任务。",
        commit_shas=("b" * 40,), changed_files=("src/Job.java",),
        patch="diff --git a/src/Job.java b/src/Job.java\n@@ -1 +1 @@\n+if (days > 0) { run(); }",
    )


def finding(**updates):
    data = dict(
        severity="P1", title="零值未拒绝", trigger="参数为零", impact="任务错误执行",
        fix="入口校验并补测试", code_path="src/Job.java",
        requirement_quote="配置为零时必须拒绝执行任务", code_quote="if (days > 0)",
    )
    data.update(updates)
    return Finding(**data)


class FakeModel:
    def __init__(self, name, proposals, verdict):
        self.name, self.proposals, self.verdict = name, proposals, verdict

    def propose(self, source):
        return self.proposals

    def verify(self, source, peers):
        return [{"finding_id": row["finding_id"], "verdict": self.verdict,
                 "reason": "重新核对补丁", "code_quote": "if (days > 0)"}
                for row in peers]


def test_peer_support_confirms_only_with_valid_source_evidence():
    result = run_collaborative_review(packet(), [
        FakeModel("A", [finding()], "支持"), FakeModel("B", [], "支持"),
    ])
    assert result["counts"]["交叉确认"] == 1
    assert result["findings"][0]["peer_checks"][0]["model"] == "B"
    assert result["tms_write_enabled"] is False


def test_disagreement_and_missing_evidence_never_confirm():
    disputed = run_collaborative_review(packet(), [
        FakeModel("A", [finding()], "支持"), FakeModel("B", [], "反对"),
    ])
    assert disputed["findings"][0]["status"] == "有分歧"
    unproven = run_collaborative_review(packet(), [
        FakeModel("A", [finding(code_path="src/Other.java")], "支持"),
        FakeModel("B", [], "支持"),
    ])
    assert unproven["findings"][0]["status"] == "证据不足"


def test_same_issue_from_two_models_is_consolidated():
    result = run_collaborative_review(packet(), [
        FakeModel("A", [finding()], "支持"), FakeModel("B", [finding()], "支持"),
    ])
    assert len(result["findings"]) == 1
    assert result["findings"][0]["proposed_by_models"] == ["A", "B"]
    assert result["counts"]["交叉确认"] == 1


def test_merge_keeps_valid_evidence_and_filename_is_not_code_evidence():
    result = run_collaborative_review(packet(), [
        FakeModel("A", [finding(requirement_quote="不存在的需求文本片段")], "支持"),
        FakeModel("B", [finding()], "支持"),
    ])
    assert result["findings"][0]["finding"]["requirement_quote"] == "配置为零时必须拒绝执行任务"
    assert result["findings"][0]["status"] == "交叉确认"
    invalid = run_collaborative_review(packet(), [
        FakeModel("A", [finding(code_quote="src/Job.java")], "支持"),
        FakeModel("B", [], "支持"),
    ])
    assert invalid["findings"][0]["status"] == "证据不足"


def test_rejects_single_model_and_duplicate_model_names():
    with pytest.raises(ValueError, match="至少需要两个"):
        run_collaborative_review(packet(), [FakeModel("A", [], "支持")])
    with pytest.raises(ValueError, match="至少需要两个"):
        run_collaborative_review(packet(), [FakeModel("A", [], "支持"), FakeModel("A", [], "支持")])


def test_private_sources_not_read_before_external_authorization(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("private source read")
    monkeypatch.setattr("manager.review_flow.run_iteration_review", forbidden)
    settings = Settings(REVIEW_EXTERNAL_ALLOWED=False, OPENAI_API_KEY="test",
                        DEEPSEEK_API_KEY="test", _env_file=None)
    with pytest.raises(PermissionError, match="尚未允许"):
        run_live_collaborative_review("DEMO", "demo", "20270116", "test",
                                      ["openai", "deepseek"], settings=settings)


def test_truncated_requirement_never_enters_review(tmp_path, monkeypatch):
    catalog = BusinessCatalog(tmp_path / "business_lines.json")
    catalog.upsert_line("DEMO", "Demo", "https://example.com/wiki/root")
    catalog.upsert_repository("DEMO", "service", "https://example.com/service.git", str(tmp_path))
    report = {
        "business_line": "DEMO", "repository": "service", "requirement_url": "https://example.com/wiki/doc",
        "branch_selection": {"status": "selected", "branch": "iter-service-I20270116"},
        "requirements": [{"title": "【接口】示例", "status": "matched",
                          "commits": [{"sha": "a" * 40, "changed_files": ["src/Job.java"]}]}],
    }
    monkeypatch.setattr("manager.review_flow.read_feishu_doc_value",
                        lambda *args, **kwargs: "【接口】示例\n[... 内容已截断，原文共 60000 字符，仅显示前 50000 字符]")
    with pytest.raises(ValueError, match="已截断"):
        build_review_packet(report, "【接口】示例", catalog=catalog,
                            settings=Settings(_env_file=None))


def test_demo_is_explicitly_synthetic():
    result = demo_collaborative_review()
    assert result["simulation"] is True
    assert result["business_line"] == "DEMO"
    assert result["counts"]["交叉确认"] == 1


def test_api_demo_and_private_review_gate(tmp_path):
    settings = Settings(MANAGER_API_TOKEN="local-test", REVIEW_EXTERNAL_ALLOWED=False,
                        OPENAI_API_KEY="test", DEEPSEEK_API_KEY="test", _env_file=None)
    from manager.store import TaskStore
    app = create_app(settings=settings, store=TaskStore("sqlite:///" + (tmp_path / "review.db").as_posix()),
                     catalog=BusinessCatalog(tmp_path / "business_lines.json"))
    client = TestClient(app)
    assert client.get("/v1/collaborative-review/demo").status_code == 401
    headers = {"Authorization": "Bearer local-test"}
    demo = client.get("/v1/collaborative-review/demo", headers=headers)
    assert demo.status_code == 200 and demo.json()["simulation"] is True
    live = client.post("/v1/business-lines/DEMO/collaborative-review", headers=headers, json={
        "repository": "demo", "iteration": "20270116", "requirement_title": "示例",
        "models": ["openai", "deepseek"],
    })
    assert live.status_code == 403
