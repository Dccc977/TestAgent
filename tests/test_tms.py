"""用例平台节点映射、研发冒烟和写入保护；使用模拟 HTTP。"""

import json

import httpx
import pytest

from config import Settings
from models.schemas import TestCase as Case
from tools.common import ToolFailure
from tools.tms import TmsPlatform


@pytest.fixture
def case():
    return Case(case_id="TC-PAY-1", module="支付", title="支付成功", precondition="已登录",
                    steps=["进入收银台", "提交支付"], expected="显示成功", priority="P0", smoke=True, type="功能")


@pytest.fixture
def platform():
    return TmsPlatform(Settings(TMS_API_BASE="https://tms.example.test", TMS_TOKEN="test-secret", HTTP_READ_RETRIES=0))


def _node(identifier, name, kind, subtype=None, children=None, **extra):
    return {"id": identifier, "name": name, "type": kind, "sub_type": subtype,
            "children": children or [], **extra}


def _response(data):
    return httpx.Response(200, json={"code": 0, "msg": "success", "data": data})


def _install(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))


def test_list_native_case_and_auth_header(platform, monkeypatch):
    case_node = _node(90, "人工用例", "CASE", children=[
        _node(91, "已登录", "STEP", "PREPARE"),
        _node(92, "提交支付", "STEP", "OPERATE"),
        _node(93, "显示成功", "STEP", "RESULT"),
    ], case_level="L1", tags=[])
    def handler(request):
        assert request.method == "POST" and request.url.path == "/v1/folders/children"
        assert request.headers["Authorization"] == "test-secret"
        assert json.loads(request.content) == {"id": 12}
        return _response(_node(12, "支付", "DIR", children=[case_node]))
    _install(monkeypatch, handler)
    result = platform.list_cases("12")
    assert len(result) == 1
    assert result[0]["case_id"] == "TMS-90"
    assert result[0]["module"] == "支付"
    assert result[0]["steps"] == ["提交支付"]
    assert result[0]["priority"] == "P1"
    assert result[0]["smoke"] is False


def test_reject_parent_directory(platform, monkeypatch):
    _install(monkeypatch, lambda request: _response(_node(12, "父目录", "DIR", children=[_node(13, "子目录", "DIR")])))
    with pytest.raises(ToolFailure) as exc:
        platform.list_cases("12")
    assert exc.value.code == "TMS_DIRECTORY_NOT_LEAF"


def test_create_then_skip_identical_case(platform, monkeypatch, case):
    calls = []
    saved = []
    selected_ids = {777}
    roots = [_node(101, "预置数据", "STEP", "PREPARE"), _node(102, "操作步骤", "STEP", "OPERATE"),
             _node(103, "预期结果", "STEP", "RESULT")]
    def handler(request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        calls.append((path, body))
        if path.endswith("folders/children"):
            return _response(_node(12, "支付", "DIR", children=saved, story_id=700))
        if path.endswith("stories/tree"):
            return _response(_node(12, "支付", "DIR", children=saved, story_id=700))
        if path.endswith("plans/list"):
            assert request.method == "GET" and request.url.params["story_id"] == "700"
            return _response([{"id": 701, "type": "DEVELOP_SMOKE"}])
        if path.endswith("plans/701/cases") and request.method == "GET":
            return _response({"case_list": [{"id": value} for value in selected_ids]})
        if path.endswith("plans/701/cases") and request.method == "POST":
            selected_ids.clear()
            selected_ids.update(body["case_ids"])
            return _response(None)
        if path.endswith("users/me"):
            return _response({"id": "user-7", "name": "tester"})
        if path.endswith("cases/add"):
            assert body["story_id"] == 700
            saved.append(_node(
                90, body["name"], "CASE", case_level=body["case_level"], children=[],
                story_id=700, category="STORY",
            ))
            return _response({"id": 90, "name": body["name"]})
        if path.endswith("steps/initialize"):
            saved[0]["children"] = roots
            return _response({"init_step_nodes": roots})
        if path.endswith("steps/rename"):
            next(root for root in roots if root["id"] == body["id"])["name"] = body["name"]
            return _response({"id": body["id"]})
        if path.endswith("steps/add"):
            new_id = 104 + len(roots[1]["children"])
            roots[1]["children"].append(_node(new_id, body["name"], "STEP"))
            return _response({"id": new_id})
        raise AssertionError(path)
    _install(monkeypatch, handler)
    assert "新建 1 条" in platform._create_cases_unchecked([case], "12")
    assert "研发冒烟 1 条" in platform._create_cases_unchecked([case], "12")
    assert selected_ids == {90, 777}
    assert len([call for call in calls if call[0].endswith("steps/add")]) == 2
    assert platform.list_cases("12")[0]["agent_content_matches"] is True
    before_create_count = len([call for call in calls if call[0].endswith("cases/add")])
    assert "跳过已发布 1 条" in platform._create_cases_unchecked([case], "12")
    assert len([call for call in calls if call[0].endswith("cases/add")]) == before_create_count


def test_partial_case_blocks_retry(platform, monkeypatch, case):
    existing = _node(90, "[TC-PAY-1] 支付成功", "CASE", case_level="L0")
    def handler(request):
        if request.url.path.endswith("plans/list"):
            return _response([{"id": 701, "type": "DEVELOP_SMOKE"}])
        if request.url.path.endswith("plans/701/cases"):
            return _response({"case_list": []})
        return _response(_node(12, "支付", "DIR", children=[
            {**existing, "story_id": 700, "category": "STORY"}
        ], story_id=700))
    _install(monkeypatch, handler)
    with pytest.raises(ToolFailure) as exc:
        platform._create_cases_unchecked([case], "12")
    assert exc.value.code == "TMS_CASE_CONFLICT"


def test_write_stops_after_partial_case_and_does_not_retry(platform, monkeypatch, case):
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("folders/children"):
            return _response(_node(12, "支付", "DIR", story_id=700))
        if request.url.path.endswith("stories/tree"):
            return _response(_node(12, "支付", "DIR", story_id=700))
        if request.url.path.endswith("plans/list"):
            return _response([{"id": 701, "type": "DEVELOP_SMOKE"}])
        if request.url.path.endswith("plans/701/cases"):
            return _response({"case_list": []})
        if request.url.path.endswith("users/me"):
            return _response({"id": "user-7", "name": "tester"})
        if request.url.path.endswith("cases/add"):
            return _response({"id": 90})
        if request.url.path.endswith("steps/initialize"):
            return httpx.Response(503)
        raise AssertionError(request.url.path)
    _install(monkeypatch, handler)
    with pytest.raises(ToolFailure) as exc:
        platform._create_cases_unchecked([case], "12")
    assert exc.value.code == "TMS_PARTIAL_WRITE"
    assert calls.count("/v1/steps/initialize") == 1
    assert "状态未知" in str(exc.value)


def test_readback_mismatch_reports_written_case(platform, monkeypatch, case):
    reads = 0
    selected_ids = set()
    roots = [_node(101, "预置数据", "STEP", "PREPARE"), _node(102, "操作步骤", "STEP", "OPERATE"),
             _node(103, "预期结果", "STEP", "RESULT")]
    def handler(request):
        nonlocal reads
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        if path.endswith("folders/children"):
            reads += 1
            children = [] if reads == 1 else [_node(
                90, "[TC-PAY-1] 被人工修改", "CASE", children=roots, case_level="L0",
                story_id=700, category="STORY",
            )]
            return _response(_node(12, "支付", "DIR", children=children, story_id=700))
        if path.endswith("stories/tree"):
            children = [] if reads <= 1 else [_node(
                90, "[TC-PAY-1] 被人工修改", "CASE", children=roots, case_level="L0",
                story_id=700, category="STORY",
            )]
            return _response(_node(12, "支付", "DIR", children=children, story_id=700))
        if path.endswith("plans/list"):
            return _response([{"id": 701, "type": "DEVELOP_SMOKE"}])
        if path.endswith("plans/701/cases") and request.method == "GET":
            return _response({"case_list": [{"id": value} for value in selected_ids]})
        if path.endswith("plans/701/cases") and request.method == "POST":
            selected_ids.clear()
            selected_ids.update(body["case_ids"])
            return _response(None)
        if path.endswith("users/me"):
            return _response({"id": "user-7", "name": "tester"})
        if path.endswith("cases/add"):
            return _response({"id": 90})
        if path.endswith("steps/initialize"):
            return _response({"init_step_nodes": roots})
        if path.endswith("steps/rename"):
            next(root for root in roots if root["id"] == body["id"])["name"] = body["name"]
            return _response({"id": body["id"]})
        if path.endswith("steps/add"):
            return _response({"id": 104})
        raise AssertionError(path)
    _install(monkeypatch, handler)
    with pytest.raises(ToolFailure) as exc:
        platform._create_cases_unchecked([case], "12")
    assert exc.value.code == "TMS_READBACK_FAILED"
    assert '"id": 90' in str(exc.value)


def test_public_tms_write_uses_checked_writer(platform, monkeypatch, case):
    monkeypatch.setattr(platform, "_create_cases_unchecked", lambda cases, project_id: f"{project_id}:{len(cases)}")
    assert platform.create_cases([case], "12") == "12:1"
