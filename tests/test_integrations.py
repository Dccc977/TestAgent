import json

import httpx
import pytest

from tools.common import ToolFailure, invoke_tool
from tools.feishu import _extract_document_id, read_feishu_doc_value
from tools.notify import send_feishu_msg_value
from tools.platform import PlatformWriteError, get_existing_testcases_value, write_testcases_to_platform


@pytest.fixture
def http_mock(monkeypatch):
    real_client = httpx.Client
    calls = []

    def install(handler):
        def wrapped(request):
            calls.append(request)
            return handler(request)
        transport = httpx.MockTransport(wrapped)
        monkeypatch.setattr(httpx, 'Client', lambda **kwargs: real_client(transport=transport, **kwargs))
        return calls
    monkeypatch.setattr('tools.common.time.sleep', lambda seconds: None)
    return install


def configure(context):
    context.enable_mock = False
    context.config = context.config.model_copy(update={
        'FEISHU_APP_ID': 'app', 'FEISHU_APP_SECRET': 'secret',
        'PLATFORM_API_BASE': 'https://platform.test/api', 'PLATFORM_TOKEN': 'platform-secret',
    })


def test_missing_feishu_config_never_falls_back_to_mock(context):
    context.enable_mock = False
    result = invoke_tool(context, 'read_feishu_doc', lambda: read_feishu_doc_value('doc', context=context))
    assert not result.ok
    assert result.error.code == 'FEISHU_CONFIG_MISSING'
    assert not context.documents


def test_mock_ignores_live_credentials_and_never_makes_request(context, http_mock):
    configure(context)
    context.enable_mock = True
    calls = http_mock(lambda request: pytest.fail('Mock 模式不应访问外部服务'))
    assert 'PRD' in read_feishu_doc_value('doc', context=context)
    assert json.loads(get_existing_testcases_value('p1', context=context))
    assert '[Mock]' in send_feishu_msg_value('chat', 'hello', context=context)
    assert calls == []


@pytest.mark.parametrize('value', ['https://evil.test/docx/doc', 'https://feishu.cn.evil.test/docx/doc', 'https://team.feishu.cn/docs/old', '../doc', ''])
def test_reject_invalid_document_reference(value):
    with pytest.raises(ToolFailure):
        _extract_document_id(value)


def test_feishu_wiki_resolves_docx_and_reuses_token(context, http_mock):
    configure(context)
    def handler(request):
        if request.url.path.endswith('/internal'):
            assert json.loads(request.content)['app_secret'] == 'secret'
            return httpx.Response(200, json={'code': 0, 'tenant_access_token': 'tenant-token', 'expire': 7200})
        assert request.headers['Authorization'] == 'Bearer tenant-token'
        if request.url.path.endswith('get_node'):
            assert request.url.params['token'] == 'wiki-1'
            return httpx.Response(200, json={'code': 0, 'data': {'node': {'obj_type': 'docx', 'obj_token': 'doc-1'}}})
        if request.url.path.endswith('/blocks'):
            return httpx.Response(200, json={'code':0,'data':{'items':[], 'has_more':False}})
        return httpx.Response(200, json={'code': 0, 'data': {'content': '真实 PRD 内容'}})
    calls = http_mock(handler)
    url = 'https://team.feishu.cn/wiki/wiki-1?from=share'
    assert read_feishu_doc_value(url, context=context) == '真实 PRD 内容'
    assert read_feishu_doc_value('doc-1', context=context) == '真实 PRD 内容'
    assert len(calls) == 6
    assert len([call for call in calls if call.url.path.endswith('internal')]) == 1
    assert url in context.documents


def test_feishu_business_failure_and_secret_redaction(context, http_mock):
    configure(context)
    http_mock(lambda request: httpx.Response(200, json={'code': 999, 'msg': 'secret permission denied'}))
    result = invoke_tool(context, 'read_feishu_doc', lambda: read_feishu_doc_value('doc', context=context))
    assert not result.ok
    assert 'secret' not in result.error.message
    assert '[REDACTED]' in result.error.message
    assert not context.documents


def test_feishu_notification_has_correct_content(context, http_mock):
    configure(context)
    context.feishu_token = 'cached'
    context.feishu_token_expires_at = float('inf')
    def handler(request):
        body = json.loads(request.content)
        assert body['receive_id'] == 'chat-1'
        assert json.loads(body['content']) == {'text': '已生成 4 条用例'}
        return httpx.Response(200, json={'code': 0, 'data': {'message_id': 'message-1'}})
    calls = http_mock(handler)
    assert 'message-1' in send_feishu_msg_value('chat-1', '已生成 4 条用例', context=context)
    assert len(calls) == 1


def test_platform_missing_config_is_error(context):
    context.enable_mock = False
    with pytest.raises(ToolFailure, match='缺少 PLATFORM'):
        get_existing_testcases_value('p1', context=context)


def test_platform_handles_wrapped_paginated_cases(context, case_data, http_mock):
    configure(context)
    second = {**case_data, 'case_id': 'TC-LOGIN-002', 'steps': ['输入错误密码'], 'expected': '拒绝登录'}
    def handler(request):
        assert request.headers['Authorization'] == 'Bearer platform-secret'
        if request.url.params.get('page_token') == 'next':
            data = {'items': [second], 'has_more': False, 'total': 2}
        else:
            data = {'items': [{**case_data, 'db_id': 10}], 'has_more': True, 'next_page_token': 'next', 'total': 2}
        return httpx.Response(200, json={'code': 0, 'data': data})
    calls = http_mock(handler)
    cases = json.loads(get_existing_testcases_value('p1', context=context))
    assert len(cases) == 2
    assert len(calls) == 2
    assert 'db_id' not in cases[0]
    assert len(context.existing_cases['p1']) == 2


def test_platform_rejects_incomplete_pagination(context, case_data, http_mock):
    configure(context)
    http_mock(lambda request: httpx.Response(200, json={'items': [case_data], 'has_more': True}))
    with pytest.raises(ToolFailure, match='分页 token 缺失'):
        get_existing_testcases_value('p1', context=context)
    assert 'p1' not in context.existing_cases


def test_platform_read_retries_transient_failures(context, case_data, http_mock):
    configure(context)
    count = 0
    def handler(request):
        nonlocal count
        count += 1
        return httpx.Response(503) if count == 1 else httpx.Response(200, json=[case_data])
    calls = http_mock(handler)
    assert len(json.loads(get_existing_testcases_value('p1', context=context))) == 1
    assert len(calls) == 2


def test_platform_preview_never_posts(context, case_data, http_mock):
    configure(context)
    calls = http_mock(lambda request: pytest.fail('预览不得写入'))
    result = write_testcases_to_platform(json.dumps([case_data]), 'p1', context=context)
    assert '预览模式' in result
    assert calls == []


def test_platform_write_uses_context_and_idempotency(context, case_data, http_mock):
    configure(context)
    context.config = context.config.model_copy(update={'ENABLE_AUTO_WRITE': True, 'PLATFORM_WRITE_PATH': '/custom/batch'})
    def handler(request):
        assert request.url.path == '/api/custom/batch'
        assert json.loads(request.content)['project_id'] == 'p1'
        assert len(request.headers['Idempotency-Key']) == 64
        return httpx.Response(200, json={'success': True})
    calls = http_mock(handler)
    for _ in range(2):
        assert '成功' in write_testcases_to_platform(json.dumps([case_data]), 'p1', context=context, raise_on_error=True)
    assert calls[0].headers['Idempotency-Key'] == calls[1].headers['Idempotency-Key']


def test_platform_write_http_200_business_error_fails(context, case_data, http_mock):
    configure(context)
    context.config = context.config.model_copy(update={'ENABLE_AUTO_WRITE': True})
    calls = http_mock(lambda request: httpx.Response(200, json={'code': 500, 'message': 'failed'}))
    with pytest.raises(PlatformWriteError, match='业务失败'):
        write_testcases_to_platform(json.dumps([case_data]), 'p1', context=context, raise_on_error=True)
    assert len(calls) == 1


def test_platform_write_does_not_retry_unknown_outcome(context, case_data, http_mock):
    configure(context)
    context.config = context.config.model_copy(update={'ENABLE_AUTO_WRITE': True})
    def handler(request):
        raise httpx.ReadTimeout('timeout', request=request)
    calls = http_mock(handler)
    with pytest.raises(PlatformWriteError, match='写入状态未知'):
        write_testcases_to_platform(json.dumps([case_data]), 'p1', context=context, raise_on_error=True)
    assert len(calls) == 1


@pytest.mark.parametrize('payload', [{}, {'error': 'failed'}, {'code': 0, 'data': {'success': False}}, {'success': True, 'failed_count': 1}, {'success': True, 'written_count': 0}])
def test_platform_rejects_ambiguous_or_partial_success(context, case_data, http_mock, payload):
    configure(context)
    context.config = context.config.model_copy(update={'ENABLE_AUTO_WRITE': True})
    http_mock(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(PlatformWriteError):
        write_testcases_to_platform(json.dumps([case_data]), 'p1', context=context, raise_on_error=True)


def test_pagination_inside_cases_wrapper_is_not_lost(context, case_data, http_mock):
    configure(context)
    second = {**case_data, 'case_id': 'TC-LOGIN-002', 'steps': ['输入错误密码'], 'expected': '拒绝登录'}
    def handler(request):
        if request.url.params.get('page_token'):
            page = {'items': [second], 'has_more': False, 'total': 2}
        else:
            page = {'items': [case_data], 'has_more': True, 'next_page_token': 'next', 'total': 2}
        return httpx.Response(200, json={'code': 0, 'cases': page})
    calls = http_mock(handler)
    assert len(json.loads(get_existing_testcases_value('p1', context=context))) == 2
    assert len(calls) == 2
