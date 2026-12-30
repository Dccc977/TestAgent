"""Requirement item provenance and fixed-commit evidence gates."""

import hashlib

from fastapi.testclient import TestClient

from config import Settings
from manager.api import create_app
from manager.store import TaskStore
from manager.catalog import BusinessCatalog
from manager.collaborative_review import Finding, ReviewPacket, SourceLink, run_collaborative_review
from manager.evidence_chain import build_evidence_chain, patch_lines, split_requirement_items
from manager.review_flow import build_review_packet


def test_split_preserves_atomic_source_quotes_and_lines():
    text = "【接口】零值规则\n配置为零时必须拒绝执行任务。配置为正数时正常执行。\n"
    items = split_requirement_items(text, "【接口】零值规则", "https://example.com/doc", 20)
    assert len(items) == 2
    assert items[0]["source_line"] == 21
    assert items[0]["source_quote"] == "配置为零时必须拒绝执行任务。"
    assert all(item["source_quote"] in text for item in items)
    assert items[0]["item_key"] != items[1]["item_key"]
    assert all(item["acceptance"] == "" for item in items)


def test_background_and_interface_label_are_context_not_requirement_items():
    text = ("【接口】组织查询\n背景：\n已有流程需要迁移。\n内容：\n"
            "组织查询接口新增组织编码出参\n"
            "接口名称：example.demo.client.organization.findByName\n"
            "调整内容：新增出参code，对应organization表的code")
    items = split_requirement_items(text, "【接口】组织查询", "https://example.com/doc", 10)
    assert [item["source_line"] for item in items] == [14, 16]
    assert all("背景" not in item["statement"] for item in items)
    assert all("findByName" in item["context"] for item in items)
    assert all(item["source_quote"] in text for item in items)


def test_design_and_code_links_remain_source_anchored_candidates():
    section = "【接口】配置规则\n配置 days 为零时必须拒绝执行任务。"
    items = split_requirement_items(section, "【接口】配置规则", "https://example.com/doc")
    document = {"url": "https://example.com/design", "sha256": "d" * 64,
                "text": "概要\n配置 days 为零时，入口拒绝执行任务。"}
    sha = "a" * 40
    patch = f"COMMIT {sha}\ndiff --git a/src/Job.java b/src/Job.java\n@@ -3,1 +3,2 @@\n+if (days > 0) {{ run(); }}\n+log(days);"
    chain = build_evidence_chain(items, [document], patch, ("src/Job.java",), (sha,))
    assert chain[0]["design_status"] == "候选"
    assert chain[0]["design_links"][0]["quote"] in document["text"]
    assert chain[0]["code_status"] == "未定位"  # 词面重合不足，不能假称已找到实现。
    lines = patch_lines(patch)
    assert lines[0]["line"] == 3 and lines[0]["commit_sha"] == sha
    assert lines[1]["line"] == 4


class StaticModel:
    def __init__(self, name, findings):
        self.name, self.findings = name, findings

    def propose(self, packet):
        return self.findings

    def verify(self, packet, peers):
        return [{"finding_id": row["finding_id"], "verdict": "支持",
                 "reason": "核对固定提交", "code_quote": "if (days > 0)"} for row in peers]


def test_item_commit_and_design_quotes_must_match_sources():
    first, second = "a" * 40, "b" * 40
    item = {"item_key": "REQ-001", "statement": "配置为零时必须拒绝执行任务。"}
    packet = ReviewPacket(
        business_line="DEMO", repository="service", iteration="20270116",
        branch="iter-service-I20270116", branch_sha=second,
        requirement_title="零值", requirement_text=item["statement"],
        commit_shas=(first, second), changed_files=("src/Job.java",),
        patch=f"COMMIT {first}\ndiff --git a/src/Job.java b/src/Job.java\n@@ -1 +1 @@\n+if (days > 0) {{ run(); }}\n"
              f"COMMIT {second}\ndiff --git a/src/Job.java b/src/Job.java\n@@ -1 +1 @@\n+return false;",
        requirement_items=(item,),
        design_documents=({"url": "https://example.com/design", "sha256": "c" * 64,
                           "text": "零值由入口拒绝执行任务。"},),
    )
    base = dict(severity="P1", title="零值校验", trigger="零值", impact="错误执行", fix="入口拒绝零值",
                code_path="src/Job.java", requirement_quote="配置为零时必须拒绝执行任务",
                code_quote="if (days > 0)", requirement_item_id="REQ-001",
                design_url="https://example.com/design", design_quote="零值由入口拒绝执行任务")
    good = Finding(**base, commit_sha=first)
    confirmed = run_collaborative_review(packet, [StaticModel("A", [good]), StaticModel("B", [])])
    assert confirmed["findings"][0]["status"] == "交叉确认"
    bad_commit = run_collaborative_review(packet, [StaticModel("A", [Finding(**base, commit_sha=second)]), StaticModel("B", [])])
    assert bad_commit["findings"][0]["status"] == "证据不足"
    bad_design = run_collaborative_review(packet, [StaticModel("A", [Finding(**{**base, "design_quote": "设计中不存在的规则"}, commit_sha=first)]), StaticModel("B", [])])
    assert bad_design["findings"][0]["status"] == "证据不足"


def test_model_mapping_keeps_only_quotes_in_fixed_sources():
    sha = "a" * 40
    item = {"item_key": "REQ-001", "statement": "配置 days 为零时必须拒绝执行任务。"}
    packet = ReviewPacket(
        business_line="DEMO", repository="service", iteration="20270116",
        branch="iter-service-I20270116", branch_sha=sha,
        requirement_title="零值", requirement_text=item["statement"],
        commit_shas=(sha,), changed_files=("src/Job.java",),
        patch=f"COMMIT {sha}\ndiff --git a/src/Job.java b/src/Job.java\n@@ -1 +1 @@\n+if (days > 0) {{ run(); }}",
        requirement_items=(item,),
        evidence_chain=({"item_key": "REQ-001", "statement": item["statement"],
                         "code_evidence": [], "code_status": "未定位",
                         "design_links": [], "design_status": "未定位"},),
    )

    class MappingModel(StaticModel):
        def __init__(self, name, quote):
            super().__init__(name, [])
            self.quote = quote

        def map_sources(self, packet):
            return [SourceLink(requirement_item_id="REQ-001", requirement_quote="配置 days 为零时必须拒绝执行任务",
                               commit_sha=sha, code_path="src/Job.java", code_quote=self.quote,
                               explanation="零值分支")]

    report = run_collaborative_review(packet, [MappingModel("A", "if (days > 0)"),
                                               MappingModel("B", "invented();")])
    links = report["requirement_items"][0]["code_evidence"]
    assert len(links) == 1
    assert links[0]["line"] == 1
    assert links[0]["models"] == ["A"]
    assert report["requirement_items"][0]["code_status"] == "摘录核验"


def test_packet_reads_design_and_pins_item_code_sources(tmp_path, monkeypatch):
    catalog = BusinessCatalog(tmp_path / "business_lines.json")
    catalog.upsert_line("DEMO", "Demo", "https://example.com/wiki/root")
    catalog.upsert_repository("DEMO", "service", "https://example.com/service.git", str(tmp_path))
    requirement_url = "https://example.com/wiki/requirement"
    design_url = "https://example.com/wiki/design"
    title = "【接口】零值规则（1112上线）"
    story_title = "【接口】零值规则"
    requirement = title + "\n配置 days 为零时必须拒绝执行任务。"
    design = "概要\n配置 days 为零时入口必须拒绝执行任务。"
    sha = "a" * 40
    report = {"business_line": "DEMO", "repository": "service", "iteration": "20270116",
              "requirement_url": requirement_url,
              "content_sha256": hashlib.sha256(requirement.encode()).hexdigest(),
              "branch_selection": {"status": "selected", "branch": "iter-service-I20270116"},
              "branch_sha": sha,
              "requirements": [{"title": title, "match_title": story_title, "status": "matched",
                                "commits": [{"sha": sha, "changed_files": ["src/Job.java"]}]}]}

    def fake_read(url, *, context):
        text = {requirement_url: requirement, design_url: design}[url]
        context.document_hashes[url] = hashlib.sha256(text.encode()).hexdigest()
        return text

    monkeypatch.setattr("manager.review_flow.read_feishu_doc_value", fake_read)
    monkeypatch.setattr("manager.review_flow._git", lambda *args: (
        "diff --git a/src/Job.java b/src/Job.java\n@@ -1 +1 @@\n"
        "+// 配置 days 为零时必须拒绝执行任务。"))
    packet = build_review_packet(report, story_title, catalog=catalog,
                                 settings=Settings(_env_file=None), design_urls=[design_url])
    assert packet.requirement_title == title
    assert len(packet.requirement_items) == 1
    assert packet.design_documents[0]["sha256"] == hashlib.sha256(design.encode()).hexdigest()
    assert packet.evidence_chain[0]["design_status"] == "候选"
    assert packet.evidence_chain[0]["code_status"] == "候选"
    assert packet.evidence_chain[0]["code_evidence"][0]["commit_sha"] == sha


def test_local_evidence_api_does_not_require_external_model_gate(tmp_path, monkeypatch):
    settings = Settings(MANAGER_API_TOKEN="local-test", REVIEW_EXTERNAL_ALLOWED=False,
                        OPENAI_API_KEY="", DEEPSEEK_API_KEY="", _env_file=None)
    app = create_app(settings=settings, store=TaskStore("sqlite:///" + (tmp_path / "tasks.sqlite3").as_posix()),
                     catalog=BusinessCatalog(tmp_path / "business_lines.json"))
    calls = []

    def fake_chain(*args, **kwargs):
        calls.append(kwargs["design_urls"])
        return {"requirement_items": [], "model_calls": 0, "tms_write_enabled": False}

    monkeypatch.setattr("manager.api.run_local_evidence_chain", fake_chain)
    response = TestClient(app).post(
        "/v1/business-lines/DEMO/evidence-chain",
        headers={"Authorization": "Bearer local-test"},
        json={"repository": "demo", "iteration": "20270116", "requirement_title": "示例",
              "design_urls": ["https://example.com/design"]},
    )
    assert response.status_code == 200
    assert calls == [["https://example.com/design"]]
    assert response.json()["model_calls"] == 0
