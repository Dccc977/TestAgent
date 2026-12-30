import json
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI
from agents import OpenAIChatCompletionsModel
from config import Settings
from runtimes import build_runtime_selection, create_runtime
from runtimes.qoder_proxy_backend import ProxyResponses, proxy_options, qa_client


def test_runtime_is_separate_and_uses_chat():
    s = Settings(AGENT_RUNTIME='qoder_proxy', QODER_PROXY_MODEL_ID='qwen3.8-max',
                 OPENAI_API_KEY='unrelated-openai-key', _env_file=None)
    selection = build_runtime_selection(s)
    runtime = create_runtime(s, selection)
    assert selection.model_id == 'qwen3.8-max'
    assert isinstance(runtime._model(), OpenAIChatCompletionsModel)
    assert runtime._client.api_key == 'local-no-auth'
    assert str(runtime._client.base_url) == 'http://127.0.0.1:3000/v1/'


def test_response_translation_and_auth_never_use_responses_endpoint():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'id':'test', 'object':'chat.completion', 'created':0,
            'model':'proxy-model', 'choices':[{'index':0, 'message':{'role':'assistant','content':'{"action":"blocked"}'}, 'finish_reason':'stop'}]})
    client = OpenAI(base_url='http://127.0.0.1:3000/v1', api_key='proxy-only-key',
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    out=ProxyResponses(client).create(model='proxy-model', instructions='决定下一步', input='{}',
        text={'format':{'type':'json_schema','schema':{'type':'object'}}}, max_output_tokens=40)
    assert json.loads(out.output_text)['action']=='blocked'
    request=seen[0]; body=json.loads(request.content)
    assert request.url.path=='/v1/chat/completions'
    assert request.headers['authorization']=='Bearer proxy-only-key'
    assert body['max_tokens']==40 and body['stream'] is False
    assert 'JSON Schema' in body['messages'][0]['content']
    assert 'response_format' not in body
    client.close()


@pytest.mark.parametrize('url', ['http://example.com/v1','https://user:pass@host/v1','file:///tmp/x'])
def test_proxy_rejects_invalid_addresses(url):
    with pytest.raises(RuntimeError):
        proxy_options(Settings(QODER_PROXY_API_BASE=url,_env_file=None))


def test_openai_provider_does_not_fallback_to_proxy():
    with pytest.raises(ValueError,match='not_configured'):
        qa_client(Settings(OPENAI_API_KEY='',QA_MODEL_PROVIDER='openai',_env_file=None))


def test_invalid_model_decision_retries_before_returning_json():
    requests = []

    def complete(**kwargs):
        requests.append(kwargs['messages'][0]['content'])
        content = '缺少测试数据' if len(requests) == 1 else '```json\n{"action":"blocked"}\n```'
        message = SimpleNamespace(content=content, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    result = ProxyResponses(client).create(model='qoder-cn', instructions='决定下一步', input='{}',
                                           text={'format': {'type': 'json_object'}})
    assert json.loads(result.output_text) == {'action': 'blocked'}
    assert len(requests) == 2 and '重新回答' in requests[1]


def test_qa_review_uses_proxy_without_openai_key(monkeypatch):
    from manager import qa_pipeline
    calls=[]
    class Responses:
        def create(self,**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(output_text='{"summary":"通过","findings":[],"coverage_gaps":[]}')
    monkeypatch.setattr(qa_pipeline,'qa_client',lambda *a,**kw:(SimpleNamespace(responses=Responses()),'proxy-model'))
    result=qa_pipeline.review(Settings(QA_MODEL_PROVIDER='qoder_proxy',OPENAI_API_KEY='',
        REVIEW_EXTERNAL_ALLOWED=True,_env_file=None), {'requirement':'test','repositories':[]})
    assert result['findings']==[] and calls[0]['model']=='proxy-model'


@pytest.mark.parametrize('provider', ['qoder_proxy', 'magpie'])
def test_runner_tool_roundtrip_and_schema_without_openai_tracing(provider, monkeypatch):
    from agents import Agent, Runner, RunConfig, function_tool
    from pydantic import BaseModel
    from openai import AsyncOpenAI
    from runtimes import qoder_proxy_backend as backend
    requests=[]
    @function_tool
    def read_value() -> str:
        return 'verified-value'
    class Output(BaseModel):
        value: str
    def handler(request):
        body=json.loads(request.content); requests.append(body)
        assert request.url.path=='/v1/chat/completions'
        assert 'response_format' not in body
        assert 'Schema' in body['messages'][0]['content']
        if len(requests)==1:
            message={'role':'assistant','content':None,'tool_calls':[{'id':'call1','type':'function',
                'function':{'name':'read_value','arguments':'{}'}}]}
            reason='tool_calls'
        else:
            assert any(m['role']=='tool' and m['content']=='verified-value' for m in body['messages'])
            message={'role':'assistant','content':'{"value":"verified-value"}'}; reason='stop'
        return httpx.Response(200,json={'id':'x','object':'chat.completion','created':0,'model':'qoder-cn',
            'choices':[{'index':0,'message':message,'finish_reason':reason}]})
    def mock_async_openai(*, http_client, **kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(backend, 'AsyncOpenAI', mock_async_openai)
    settings = Settings(MAGPIE_API_KEY='gateway-key', _env_file=None)
    selection = build_runtime_selection(settings, runtime=provider, model_id='vendor/sample')
    runtime = create_runtime(settings, selection)
    agent=Agent(name='test',instructions='Read value',tools=[read_value],output_type=Output,
        model=runtime._model())
    result=Runner.run_sync(agent,'Read value',run_config=RunConfig(tracing_disabled=True))
    assert result.final_output.value=='verified-value' and len(requests)==2
    assert all(request['model'] == 'vendor/sample' for request in requests)
