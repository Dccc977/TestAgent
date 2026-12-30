import json

import httpx
import pytest
from openai import OpenAI

from config import Settings
from manager.workflow_models import WorkflowModels
from runtimes import build_runtime_selection, create_runtime
from runtimes import qoder_proxy_backend as backend


def test_magpie_models_and_independent_decisions_share_one_gateway(monkeypatch, tmp_path):
    model_ids = {name: f'vendor/{name}' for name in ('generate', 'review', 'ego', 'app')}
    prefs = WorkflowModels(generate='magpie', review='magpie', ego='magpie', app='magpie', magpie_models=model_ids)
    config = Settings(MAGPIE_API_KEY='fake-gateway-key', _env_file=None)
    path = tmp_path / 'workflow_models.json'
    prefs.save(path)
    prefs = WorkflowModels.load(path, config)
    seen = []

    def handler(request):
        assert request.url.host == '127.0.0.1'
        assert request.headers['Authorization'] == 'Bearer fake-gateway-key'
        if request.url.path == '/v1/models':
            return httpx.Response(200, json={'object': 'list', 'data': [
                {'id': value, 'object': 'model', 'owned_by': 'vendor', 'created': 0}
                for value in model_ids.values()]})
        assert request.url.path == '/v1/chat/completions'
        body = json.loads(request.content)
        seen.append(body['model'])
        return httpx.Response(200, json={'id': 'test', 'object': 'chat.completion', 'created': 0,
            'model': body['model'], 'choices': [{'index': 0, 'finish_reason': 'stop',
            'message': {'role': 'assistant', 'content': '{"action":"blocked"}'}}]})

    def mock_openai(*, http_client, **kwargs):
        http_client.close()
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(backend, 'OpenAI', mock_openai)
    assert {item.model_id for item in backend.magpie_models(config)} == set(model_ids.values())
    for workflow, expected in model_ids.items():
        selected = prefs.for_workflow(config, workflow)
        client, model = backend.qa_client(selected, review=(workflow == 'review'))
        assert model == expected
        response = client.responses.create(model=model, instructions='JSON', input='{}', text={'format': {'type': 'json_object'}})
        assert json.loads(response.output_text) == {'action': 'blocked'}
    assert seen == list(model_ids.values())
    assert 'fake-gateway-key' not in path.read_text(encoding='utf-8')


def test_magpie_generation_runtime_uses_tool_capable_chat_adapter():
    settings = Settings(MAGPIE_API_KEY='fake', _env_file=None)
    selection = build_runtime_selection(settings, runtime='magpie', model_id='vendor/generate')
    runtime = create_runtime(settings, selection)
    assert isinstance(runtime._model(), backend.ProxyChatModel)
    assert str(runtime._client.base_url) == 'http://127.0.0.1:3425/v1/'


@pytest.mark.parametrize('url', ['http://gateway.example', 'https://user:password@gateway.example', 'https://gateway.example?q=token'])
def test_magpie_rejects_unsafe_addresses(url):
    with pytest.raises(RuntimeError):
        backend.magpie_base_url(url)
