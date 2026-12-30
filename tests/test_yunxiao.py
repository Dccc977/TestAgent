"""按云效官方 OAPI 响应验证查询、转换、写入与 CLI；不访问真实账号。"""

import html
import hashlib
import json

import httpx
import pytest

from config import Settings
from main import build_parser, run_doctor, run_platform_fields, run_publish
from models.schemas import TestCase as Case
from models.schemas import TestCaseList as Cases
from runtimes.base import RuntimeConfigurationError
from tools.common import ToolFailure, invoke_tool
from tools.platform import PlatformWriteError, get_existing_testcases_value, write_testcases_to_platform
from tools.yunxiao import YunxiaoPlatform
from utils.artifacts import save_trace


@pytest.fixture
def cloud(context):
    context.enable_mock = False
    context.config = context.config.model_copy(update={
        'PLATFORM_BACKEND': 'yunxiao', 'YUNXIAO_TOKEN': 'cloud-secret',
        'YUNXIAO_ORGANIZATION_ID': 'org-1', 'ENABLE_AUTO_WRITE': True,
    })
    return context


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
    monkeypatch.setattr('tools.yunxiao.time.sleep', lambda seconds: None)
    return install


def rich(value):
    return '<article>' + ''.join('<p>' + html.escape(line) + '</p>' for line in value.splitlines()) + '</article>'


def remote(payload, identifier='cloud-1'):
    result = {'id': identifier, 'customCode': 'TEST-1', 'subject': payload['subject'],
              'preCondition': rich(payload['preCondition']),
              'testSteps': {key: rich(value) if key != 'contentType' else value for key, value in payload['testSteps'].items()}}
    return result


def empty_page():
    return httpx.Response(200, json=[], headers={'x-next-page': '0', 'x-total': '0', 'x-total-pages': '0'})


@pytest.mark.parametrize('edition,path', [
    ('center', '/oapi/v1/testhub/organizations/org-1/testRepos/repo-1/testcases:search'),
    ('region', '/oapi/v1/testhub/testRepos/repo-1/testcases:search'),
])
def test_search_auth_paths_and_evidence(cloud, http_mock, edition, path):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_EDITION': edition})
    def handler(request):
        assert request.method == 'POST' and request.url.path == path
        assert request.headers['x-yunxiao-token'] == 'cloud-secret'
        assert 'Authorization' not in request.headers
        assert json.loads(request.content)['perPage'] == 100
        return empty_page()
    calls = http_mock(handler)
    assert json.loads(get_existing_testcases_value('repo-1', context=cloud)) == []
    assert cloud.existing_cases['repo-1'] == [] and len(calls) == 1


def test_native_table_and_unknown_fields_are_preserved(cloud, http_mock):
    row = {'id': 'native', 'customCode': 'MANUAL-3', 'subject': '人工用例',
           'preCondition': '<article><p>已登录 &amp; 未锁定</p></article>', 'directory': {'name': '支付'},
           'testSteps': {'contentType': 'TABLE', 'content': [
               {'step': '进入结算页', 'expected': '显示金额'}, {'step': '付款', 'expected': '成功'}]},
           'customFieldValues': [{'fieldId': 'priority', 'fieldName': '优先级', 'values': [{'identifier': 'low', 'displayValue': 'P3'}]}]}
    http_mock(lambda request: httpx.Response(200, json=[row], headers={'x-total': '1'}))
    value = json.loads(get_existing_testcases_value('repo', context=cloud))[0]
    assert value['steps'] == ['进入结算页', '付款'] and value['expected'] == '显示金额\n成功'
    assert value['precondition'] == '已登录 & 未锁定'
    assert value['priority'] == 'P3' and value['type'] is None and value['module'] == '支付'


def test_pagination_uses_response_headers(cloud, http_mock):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_PAGE_SIZE': 1})
    def handler(request):
        page = json.loads(request.content)['page']
        return httpx.Response(200, json=[{'id': f'id-{page}', 'subject': str(page)}], headers={
            'x-page': str(page), 'x-per-page': '1', 'x-next-page': '2' if page == 1 else '',
            'x-total': '2', 'x-total-pages': '2',
        })
    calls = http_mock(handler)
    assert len(json.loads(get_existing_testcases_value('repo', context=cloud))) == 2
    assert len(calls) == 2


@pytest.mark.parametrize('headers', [
    {}, {'x-next-page': '1'}, {'x-next-page': '3'}, {'x-page': '2'},
    {'x-next-page': '0', 'x-total': '2'}, {'x-total': 'zero'}, {'x-total': '0'},
])
def test_rejects_incomplete_or_contradictory_pagination(cloud, http_mock, headers):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_PAGE_SIZE': 1})
    http_mock(lambda request: httpx.Response(200, json=[{'id': 'one', 'subject': '一'}], headers=headers))
    with pytest.raises(ToolFailure, match='云效'):
        get_existing_testcases_value('repo', context=cloud)
    assert 'repo' not in cloud.existing_cases


def test_duplicate_ids_rejected_and_read_post_can_retry(cloud, http_mock):
    count = 0
    def handler(request):
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(503)
        page = json.loads(request.content)['page']
        return httpx.Response(200, json=[{'id': 'duplicate', 'subject': '一'}], headers={'x-next-page': '2' if page == 1 else '0'})
    calls = http_mock(handler)
    with pytest.raises(ToolFailure, match='重复用例'):
        get_existing_testcases_value('repo', context=cloud)
    assert len(calls) == 3


@pytest.mark.parametrize('base', ['http://openapi.test', 'https://user:pass@host', 'https://host/path', 'https://host?key=secret'])
def test_invalid_origin_never_sends_token(cloud, http_mock, base):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_API_BASE': base})
    calls = http_mock(lambda request: pytest.fail('invalid address'))
    with pytest.raises(ToolFailure, match='HTTPS'):
        get_existing_testcases_value('repo', context=cloud)
    assert not calls


def test_publish_then_repeat_skips_existing_and_restores_origin(cloud, case_data, http_mock):
    case = Case.model_validate({**case_data, 'precondition': '已注册\n\n余额 > 0',
                               'steps': ['输入 <b>literal</b>\n含多行值', '提交 & 验证'], 'expected': '显示 <b>literal</b>'})
    rows = []
    def handler(request):
        if request.url.path.endswith(':search'):
            return httpx.Response(200, json=rows, headers={'x-total': str(len(rows)), 'x-next-page': '0'})
        payload = json.loads(request.content)
        assert payload['testSteps']['contentType'] == 'TEXT'
        assert payload['subject'] == case.title and payload['preConditionFormat'] == 'TEXT'
        assert 'Idempotency-Key' not in request.headers
        rows.append(remote(payload))
        return httpx.Response(201, json={'id': 'cloud-1'})
    calls = http_mock(handler)
    first = write_testcases_to_platform(json.dumps([case.model_dump()]), 'repo', context=cloud, raise_on_error=True)
    assert '新建 1 条' in first and 'cloud-1' in first
    second = write_testcases_to_platform(json.dumps([case.model_dump()]), 'repo', context=cloud, raise_on_error=True)
    assert '新建 0 条，跳过已发布 1 条' in second
    assert len([call for call in calls if not call.url.path.endswith(':search')]) == 1
    normalized = json.loads(get_existing_testcases_value('repo', context=cloud))[0]
    assert {key: normalized[key] for key in Case.model_fields} == case.model_dump()
    rows[0]['subject'] = '人工修改过'
    with pytest.raises(PlatformWriteError, match='内容不同'):
        write_testcases_to_platform(json.dumps([case.model_dump()]), 'repo', context=cloud, raise_on_error=True)


def test_partial_timeout_has_receipts_stops_and_never_retries(cloud, case_data, http_mock):
    cases = [{**case_data, 'case_id': f'TC-LOGIN-{index:03d}', 'steps': [f'步骤{index}']} for index in range(1, 4)]
    writes = 0
    def handler(request):
        nonlocal writes
        if request.url.path.endswith(':search'):
            return empty_page()
        writes += 1
        if writes == 2:
            raise httpx.ReadTimeout('cloud-secret', request=request)
        return httpx.Response(200, json={'id': 'created-1'})
    http_mock(handler)
    with pytest.raises(PlatformWriteError) as error:
        write_testcases_to_platform(json.dumps(cases), 'repo', context=cloud, raise_on_error=True)
    message = str(error.value)
    assert 'TC-LOGIN-002' in message and '状态未知' in message and 'created-1' in message and 'TC-LOGIN-001' in message
    assert 'cloud-secret' not in message and writes == 2


def test_appending_precondition_preserves_identity_and_blocks_duplicate(cloud, case_data, http_mock):
    case = Case.model_validate(case_data)
    row = remote(YunxiaoPlatform(cloud.config).create_payload(case))
    row['preCondition'] = row['preCondition'].replace('</article>', '<p>人工追加前置条件</p></article>')
    calls = http_mock(lambda request: httpx.Response(200, json=[row], headers={'x-total': '1'}))
    normalized = json.loads(get_existing_testcases_value('repo', context=cloud))[0]
    assert normalized['case_id'] == case.case_id
    assert '人工追加前置条件' in normalized['precondition']
    with pytest.raises(PlatformWriteError, match='内容不同'):
        write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud, raise_on_error=True)
    assert all(request.url.path.endswith(':search') for request in calls)


def test_damaged_annotation_stops_publish_instead_of_losing_agent_id(cloud, case_data, http_mock):
    row = remote(YunxiaoPlatform(cloud.config).create_payload(Case.model_validate(case_data)))
    row['preCondition'] = row['preCondition'].replace('&quot;case_id&quot;', '&quot;broken_case_id&quot;')
    calls = http_mock(lambda request: httpx.Response(200, json=[row], headers={'x-total': '1'}))
    with pytest.raises(PlatformWriteError, match='溯源记录损坏'):
        write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud, raise_on_error=True)
    assert len(calls) == 1


@pytest.mark.parametrize('separator', [' ', '\n', ''])
def test_reformatted_annotation_retains_identity_and_never_creates_duplicate(cloud, case_data, http_mock, separator):
    payload = YunxiaoPlatform(cloud.config).create_payload(Case.model_validate(case_data))
    row = remote(payload)
    value = payload['preCondition'].replace('\n', ' ').replace('[test-agent:v1] ', '[test-agent:v1]' + separator)
    row['preCondition'] = rich(value)
    calls = http_mock(lambda request: httpx.Response(200, json=[row], headers={'x-total': '1'}))
    assert json.loads(get_existing_testcases_value('repo', context=cloud))[0]['case_id'] == case_data['case_id']
    message = write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud, raise_on_error=True)
    assert '跳过已发布 1 条' in message
    assert all(request.url.path.endswith(':search') for request in calls)


def test_empty_optional_native_field_is_equivalent_to_empty_array(cloud, case_data):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_FIELD_MAP': {'related_req': 'req-field'}})
    case = Case.model_validate({**case_data, 'related_req': ''})
    row = remote(YunxiaoPlatform(cloud.config).create_payload(case))
    row['customFieldValues'] = [{'fieldId': 'req-field', 'values': []}]
    assert YunxiaoPlatform(cloud.config).normalize_case(row)['agent_content_matches']


def test_marker_in_case_content_does_not_hide_actual_annotation(cloud, case_data):
    case = Case.model_validate({**case_data, 'title': '验证 [test-agent:v1] 标记',
                               'precondition': '输入 [test-agent:v1] 字符',
                               'expected': '显示 [test-agent:v1] 原文', 'related_req': '[test-agent:v1] 需求'})
    adapter = YunxiaoPlatform(cloud.config)
    row = remote(adapter.create_payload(case))
    normalized = adapter.normalize_case(row)
    assert normalized['case_id'] == case.case_id and normalized['agent_content_matches']


def test_mapped_sources_show_current_native_values_but_keep_agent_identity(cloud, case_data, http_mock):
    cloud.config = cloud.config.model_copy(update={'YUNXIAO_FIELD_MAP': {
        'related_req': 'req-field', 'related_code': 'code-field', 'case_id': 'id-field'}})
    adapter = YunxiaoPlatform(cloud.config)
    row = remote(adapter.create_payload(Case.model_validate(case_data)))
    row['customFieldValues'] = [
        {'fieldId': 'req-field', 'values': [{'identifier': 'new requirement', 'displayValue': '新需求'}]},
        {'fieldId': 'code-field', 'values': [{'identifier': 'new.py', 'displayValue': 'new.py'}]},
        {'fieldId': 'id-field', 'values': [{'identifier': 'TC-CHANGED-002', 'displayValue': 'TC-CHANGED-002'}]},
    ]
    http_mock(lambda request: httpx.Response(200, json=[row], headers={'x-total': '1'}))
    normalized = json.loads(get_existing_testcases_value('repo', context=cloud))[0]
    assert normalized['case_id'] == case_data['case_id'] and normalized['native_case_id'] == 'TC-CHANGED-002'
    assert normalized['related_req'] == '新需求' and normalized['related_code'] == ['new.py']
    with pytest.raises(PlatformWriteError, match='内容不同'):
        write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud, raise_on_error=True)
    row['customFieldValues'] = []
    cleared = json.loads(get_existing_testcases_value('repo', context=cloud))[0]
    assert cleared['related_req'] == '' and cleared['related_code'] == [] and cleared['native_case_id'] == ''


def test_ambiguous_annotation_rejected_before_any_cloud_request(cloud, case_data, http_mock):
    embedded = '[test-agent:v1] ' + Case.model_validate(case_data).model_dump_json()
    case = {**case_data, 'precondition': '粘贴另一份溯源\n' + embedded}
    calls = http_mock(lambda request: pytest.fail('歧义记录不得写入云效'))
    with pytest.raises(PlatformWriteError, match='多个记录'):
        write_testcases_to_platform(json.dumps([case]), 'repo', context=cloud, raise_on_error=True)
    assert not calls


@pytest.mark.parametrize('status,payload,unknown', [
    (400, {}, False), (500, {}, True), (200, {}, True), (200, {'success': False}, False),
    (200, {'code': False, 'id': 'ambiguous'}, True), (200, {'success': 'true', 'id': 'ambiguous'}, True),
])
def test_failed_create_is_not_success(cloud, case_data, http_mock, status, payload, unknown):
    calls = http_mock(lambda request: empty_page() if request.url.path.endswith(':search') else httpx.Response(status, json=payload))
    with pytest.raises(PlatformWriteError) as error:
        write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud, raise_on_error=True)
    assert ('状态未知' in str(error.value)) == unknown and len(calls) == 2


@pytest.mark.parametrize('bad', [{'testSteps': []}, {'testSteps': {'content': {}}}, {'directory': 'bad'}, {'customFieldValues': {}}])
def test_malformed_native_fields_do_not_become_empty_coverage(cloud, http_mock, bad):
    http_mock(lambda request: httpx.Response(200, json=[{'id': 'bad', 'subject': '坏数据', **bad}], headers={'x-total': '1'}))
    with pytest.raises(ToolFailure):
        get_existing_testcases_value('repo', context=cloud)
    assert 'repo' not in cloud.existing_cases


def test_priority_mapping_and_preflight(cloud, case_data, http_mock):
    cloud.config = cloud.config.model_copy(update={
        'YUNXIAO_FIELD_MAP': {'priority': 'field-1', 'type': 'field-2'},
        'YUNXIAO_OPTION_MAP': {'priority': {'P0': ['p0-id']}, 'type': {'功能': ['functional-id']}},
        'YUNXIAO_DIRECTORY_ID': 'dir', 'YUNXIAO_ASSIGNED_TO': 'user',
    })
    adapter = YunxiaoPlatform(cloud.config)
    payload = adapter.create_payload(Case.model_validate(case_data))
    assert payload['customFieldValues'] == {'field-1': ['p0-id'], 'field-2': ['functional-id']}
    assert payload['directoryId'] == 'dir' and payload['assignedTo'] == 'user'
    row = remote(payload)
    row['customFieldValues'] = [
        {'fieldId': field_id, 'values': [{'identifier': value[0], 'displayValue': '显示值'}]}
        for field_id, value in payload['customFieldValues'].items()]
    assert adapter.normalize_case(row)['agent_content_matches']
    row['customFieldValues'][0]['values'][0]['identifier'] = 'changed'
    assert not adapter.normalize_case(row)['agent_content_matches']
    calls = http_mock(lambda request: pytest.fail('映射错误应在请求前失败'))
    other = {
        **case_data, 'case_id': 'TC-LOGIN-002', 'steps': ['另一步骤'],
        'priority': 'P1', 'smoke': False,
    }
    with pytest.raises(PlatformWriteError, match='priority=P1'):
        write_testcases_to_platform(json.dumps([case_data, other]), 'repo', context=cloud, raise_on_error=True)
    assert not calls


def test_preview_and_explicit_mock_never_use_real_cloud(cloud, case_data, http_mock):
    calls = http_mock(lambda request: pytest.fail('preview/mock'))
    cloud.config = cloud.config.model_copy(update={'ENABLE_AUTO_WRITE': False})
    assert '[预览模式]' in write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud)
    cloud.config = cloud.config.model_copy(update={'ENABLE_AUTO_WRITE': True})
    cloud.enable_mock = True
    assert '[Mock]' in write_testcases_to_platform(json.dumps([case_data]), 'repo', context=cloud)
    assert json.loads(get_existing_testcases_value('repo', context=cloud))
    assert not calls


def test_cli_platform_before_and_after_command(cloud, case_data, http_mock, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr('main.get_settings', lambda: cloud.config.model_copy(update={'PLATFORM_BACKEND': 'custom'}))
    calls = http_mock(lambda request: empty_page() if request.url.path.endswith(':search') else httpx.Response(200, json={'id': 'new-id'}))
    cases_path = tmp_path / 'cases.json'
    cases_path.write_text(json.dumps([case_data]), encoding='utf-8')
    trace_path = tmp_path / 'trace.json'
    cloud.document_hashes['doc'] = hashlib.sha256(b'body').hexdigest()
    cloud.code_revision = 'a' * 40
    cloud.read_file_revisions['login.py'] = cloud.code_revision
    save_trace(str(trace_path), cloud, Cases(cases=[case_data]), runtime='openai', model_id='test-model', project_id='repo')
    monkeypatch.setattr('main._verify_document_unchanged', lambda *args: None)
    parser = build_parser()
    args = parser.parse_args(['--platform', 'yunxiao', 'publish', '--project', 'repo', '--cases', str(cases_path), '--trace', str(trace_path), '--write'])
    assert args.platform == 'yunxiao'
    run_publish(args)
    assert '新建 1 条' in capsys.readouterr().out and len(calls) == 2
    args = parser.parse_args(['doctor', '--platform', 'yunxiao', '--mock'])
    run_doctor(args)
    assert json.loads(capsys.readouterr().out)['platform'] == 'yunxiao'


def test_field_command_saves_actual_configs_without_runtime(cloud, http_mock, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr('main.get_settings', lambda: cloud.config)
    fields = [{'id': 'field-1', 'name': '优先级', 'options': [{'id': 'p0', 'value': 'P0'}]}]
    def handler(request):
        assert request.method == 'GET' and request.url.path.endswith('/testcases/fields')
        return httpx.Response(200, json=fields)
    http_mock(handler)
    output = tmp_path / 'fields.json'
    args = build_parser().parse_args(['platform-fields', '--project', 'repo', '--output', str(output)])
    run_platform_fields(args)
    assert json.loads(output.read_text(encoding='utf-8')) == fields
    assert 'field-1' in capsys.readouterr().out
    args.mock = True
    with pytest.raises(RuntimeConfigurationError, match='不提供 Mock'):
        run_platform_fields(args)


def test_token_redaction_and_missing_cloud_config(context):
    context.enable_mock = False
    context.config = context.config.model_copy(update={'PLATFORM_BACKEND': 'yunxiao', 'YUNXIAO_TOKEN': ''})
    result = invoke_tool(context, 'query', lambda: get_existing_testcases_value('repo', context=context))
    assert not result.ok and result.error.code == 'YUNXIAO_CONFIG_MISSING'
    context.config = context.config.model_copy(update={'YUNXIAO_TOKEN': 'secret-token'})
    def fail():
        raise ToolFailure('test', 'failed secret-token')
    assert invoke_tool(context, 'query', fail).error.message == 'failed [REDACTED]'


def test_settings_json_maps_from_environment(monkeypatch):
    monkeypatch.setenv('YUNXIAO_FIELD_MAP', '{"priority":"field-1"}')
    monkeypatch.setenv('YUNXIAO_OPTION_MAP', '{"priority":{"P0":["p0"]}}')
    settings = Settings(_env_file=None)
    assert settings.YUNXIAO_FIELD_MAP == {'priority': 'field-1'}
    assert settings.YUNXIAO_OPTION_MAP == {'priority': {'P0': ['p0']}}
