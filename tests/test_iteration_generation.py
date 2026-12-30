from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config import Settings
from manager import tms_target, requirement_sync
from manager.api import create_app
from manager.store import TaskStore
from tools.common import ToolFailure
from tools.feishu import read_feishu_doc_value, section_reference
from utils.context import AgentContext


DOCUMENT = "https://example.feishu.cn/wiki/Iteration"


def section(title, block, body):
    return {"title": title, "text": title + "\n" + body, "assets": [], "rows": [{"id": block}]}


def test_batch_queues_only_unambiguous_requirements_and_reuses_tasks(tmp_path, monkeypatch):
    sections = [
        section("【业务】订单", "Order", "支持创建订单"),
        section("【业务】退款", "Refund", "支持取消退款"),
        section("【业务】缺目录", "NoDirectory", "说明"),
        section("【业务】其他", "Other", "说明"),
        section("【业务】空需求", "Empty", ""),
    ]
    stories = [{"story_id": i, "story_name": name} for i, name in enumerate(
        ["【业务】订单", "【业务】退款", "【业务】缺目录", "【业务】空需求"], start=1)]
    monkeypatch.setattr(tms_target, "read_document", lambda *a, **kw: {"sections": sections})

    def list_stories(settings, iteration):
        assert iteration == 42
        return stories

    monkeypatch.setattr(tms_target, "iteration_stories", list_stories)

    class TmsClient:
        def __init__(self, settings):
            pass

        def request(self, method, route, *, body):
            assert (method, route) == ("POST", "/stories/tree")
            story_id = body["story_id"]
            children = []
            if story_id == 3:
                children = [{"type": "DIR", "id": id_, "story_id": story_id, "children": []}
                            for id_ in (201, 202)]
            return {"type": "DIR", "id": 100 + story_id, "story_id": story_id, "children": children}

        def close(self):
            pass

    monkeypatch.setattr(tms_target, "TmsClient", TmsClient)
    settings = Settings(_env_file=None, MANAGER_API_TOKEN="test-token",
                        MANAGER_DATABASE_URL=f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    client = TestClient(create_app(settings, store=store))
    headers = {"Authorization": "Bearer test-token"}
    body = {"document_url": DOCUMENT, "iteration_id": 42}
    route = "/v1/case-generation/iteration"
    assert client.post(route, json=body).status_code == 401
    first = client.post(route, headers=headers, json=body)
    assert first.status_code == 201
    data = first.json()
    assert [task["title"] for task in data["tasks"]] == ["【业务】订单", "【业务】退款"]
    assert {item["title"] for item in data["unmatched"]} == {"【业务】缺目录", "【业务】其他", "【业务】空需求"}
    for item, directory, chapter in zip(data["tasks"], ("101", "102"), sections):
        task = store.input_for_worker(item["task_id"])
        assert task["project_id"] == directory
        assert task["requirement_url"] == section_reference(DOCUMENT, chapter["rows"][0]["id"])
        assert task["expected_source_sha256"] == requirement_sync.digest(requirement_sync.effective(chapter))
    repeat = client.post(route, headers=headers, json=body).json()["tasks"]
    assert [task["task_id"] for task in repeat] == [task["task_id"] for task in data["tasks"]]
    assert all(not task["created"] for task in repeat)


def test_scoped_source_excludes_other_sections_and_detects_changes(monkeypatch):
    selected = section("订单", "Order", "创建订单")
    other = section("退款", "Refund", "禁止重复退款")
    source = {"sections": [selected, other]}
    monkeypatch.setattr(requirement_sync, "read_document", lambda *a, **kw: source)
    reference = section_reference(DOCUMENT, "Order")
    context = AgentContext(config=Settings(_env_file=None), requirement_source=reference)
    assert read_feishu_doc_value(reference, context=context) == "订单\n创建订单"
    assert context.document_hashes[reference] == requirement_sync.digest(requirement_sync.effective(selected))
    with pytest.raises(ToolFailure, match="只读取当前需求章节"):
        read_feishu_doc_value(DOCUMENT, context=context)
    other["text"] = "退款\n更新另一章"
    assert read_feishu_doc_value(reference, context=context) == "订单\n创建订单"
    selected["text"] = "订单\n更新了当前需求"
    with pytest.raises(ToolFailure, match="正文在本次任务中已变化"):
        read_feishu_doc_value(reference, context=context)


def test_iteration_document_can_split_plain_headings(monkeypatch):
    def block(id_, kind, text, children=(), parent="root"):
        return {"block_id": id_, "parent_id": parent, "children": list(children),
                kind: {"elements": [{"text_run": {"content": text}}]}}

    blocks = [
        block("root", "page", "", ["first", "detail", "second", "body"], parent=""),
        block("first", "heading1", "订单"),
        block("detail", "heading2", "发货状态"),
        block("second", "heading1", "退款"),
        block("body", "text", "支持部分退款"),
    ]
    monkeypatch.setattr(requirement_sync, "FeishuClient", lambda context: SimpleNamespace())
    monkeypatch.setattr(requirement_sync, "list_blocks", lambda *a: blocks)
    result = requirement_sync.read_document(Settings(_env_file=None), "DocToken", heading_fallback=True)
    assert [item["text"] for item in result["sections"]] == ["订单\n发货状态", "退款\n支持部分退款"]


def test_batch_rich_section_reads_only_its_assets_and_pins_bytes(monkeypatch):
    from tools import feishu, feishu_rich

    selected = section("订单", "Order", "创建订单")
    selected["assets"] = [
        {"kind": "file", "name": "prototype.html", "token": "Prototype"},
        {"kind": "image", "token": "Image"},
        {"kind": "embedded", "value": {"iframe": {}}},
    ]
    other = section("退款", "Refund", "禁止重复退款")
    other["assets"] = [{"kind": "file", "name": "refund.html", "token": "Refund"}]
    contents = {"Prototype": b"<h1>Order settings</h1>", "Image": b"synthetic"}
    downloads = []

    def download(api, client, token):
        downloads.append(token)
        return contents[token]

    monkeypatch.setattr(requirement_sync, "read_document", lambda *a, **kw: {"sections": [selected, other]})
    monkeypatch.setattr(feishu, "FeishuClient", lambda context: SimpleNamespace())
    monkeypatch.setattr(feishu_rich, "download", download)
    monkeypatch.setattr(feishu_rich, "image_text", lambda data: "[解析限制] OCR candidate")
    settings = Settings(_env_file=None)
    basic = section_reference(DOCUMENT, "Order")
    assert "Order settings" not in read_feishu_doc_value(basic, context=AgentContext(config=settings))
    assert not downloads
    rich = section_reference(DOCUMENT, "Order", include_assets=True)
    context = AgentContext(config=settings, requirement_source=rich)
    result = read_feishu_doc_value(rich, context=context)
    assert downloads == ["Prototype", "Image"]
    assert "Order settings" in result and "OCR candidate" in result
    assert "富文本解析缺口" in result
    contents["Prototype"] = b"<h1>Changed settings</h1>"
    with pytest.raises(ToolFailure, match="正文在本次任务中已变化"):
        read_feishu_doc_value(rich, context=context)
