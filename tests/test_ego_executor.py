import pytest

from manager.ego_executor import action_source, observed_label


def test_only_observed_targets_and_documented_actions():
    assert action_source({'action': 'click', 'target': '@3'}, 'button [ref=3]') == 'await page.click("@3");'
    with pytest.raises(ValueError, match='target_not_observed'):
        action_source({'action': 'click', 'target': '@4'}, 'button [ref=3]')
    with pytest.raises(ValueError, match='unsupported_browser_action'):
        action_source({'action': 'evaluate', 'target': '@3'}, 'button [ref=3]')


def test_fill_value_is_json_escaped():
    source = action_source({'action': 'fill', 'target': '@3', 'value': '\");danger();//'}, 'textbox [ref=3]')
    assert source == 'await page.fill("@3", "\\\");danger();//");'


def test_clicks_only_unique_observed_menu_text_and_not_selector_fragments():
    snapshot = 'listboxoption "花名册"\n  text "花名册"\n  text "DEMO人事管理/人事/人员"'
    decision = {'action': 'click', 'target': 'text:DEMO人事管理/人事/人员'}
    assert observed_label(decision, snapshot) == 'DEMO人事管理/人事/人员'
    assert action_source(decision, snapshot) == 'await page.click("text=\\\"DEMO\\u4eba\\u4e8b\\u7ba1\\u7406/\\u4eba\\u4e8b/\\u4eba\\u5458\\\"");'
    for target in ['text:人员', 'text:不存在', 'text=DEMO人事管理/人事/人员']:
        with pytest.raises(ValueError, match='target_not_observed'):
            action_source({'action': 'click', 'target': target}, snapshot)
    with pytest.raises(ValueError, match='target_not_observed'):
        action_source(decision, snapshot + '\ntext "DEMO人事管理/人事/人员"')
    with pytest.raises(ValueError, match='target_not_observed'):
        action_source({'action': 'fill', 'target': 'text:花名册', 'value': 'x'}, snapshot)


def test_ref_prefix_cannot_match_a_different_reference():
    with pytest.raises(ValueError, match='target_not_observed'):
        action_source({'action': 'click', 'target': '@3'}, 'button [ref=30]')


def test_loading_zero_does_not_reach_model_or_trigger_test_data_recovery(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from config import Settings
    from manager import ego_executor as executor

    request = tmp_path / 'request.json'
    result = tmp_path / 'result.json'
    request.write_text(json.dumps({'url': 'https://test.example/', 'cases': [{'id': 1}]}), encoding='utf8')
    monkeypatch.setattr('sys.argv', ['ego_executor', '--request', str(request), '--result', str(result)])
    monkeypatch.setattr(executor, 'get_settings', lambda: Settings(_env_file=None, TEST_WEB_URL='https://test.example/',
                                                                 QA_MODEL_PROVIDER='qoder_proxy'))
    def model(**_):
        raise AssertionError('loading page must not go to model')
    monkeypatch.setattr(executor, 'qa_client', lambda _: (SimpleNamespace(responses=SimpleNamespace(create=model)), 'model'))
    rounds = []
    def cli(folder, index, source):
        rounds.append(source)
        if 'browser_state.json' in source:
            (folder / 'browser_state.json').write_text(json.dumps({
                'space': 7, 'page': 'p1', 'url': 'https://test.example/',
                'snapshot': 'loading\n共0条', 'loading': True}), encoding='utf8')
    monkeypatch.setattr(executor, 'cli_round', cli)
    executor.main()
    row = json.loads(result.read_text(encoding='utf8'))['cases'][0]
    assert row['status'] == 'blocked' and row['blocker'] == 'environment'
    assert '数据是否为空' in row['actual'] and not row.get('test_data_missing')
    assert len(rounds) == 4


def test_screenshot_failure_preserves_business_observation_and_continues_batch(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from config import Settings
    from manager import ego_executor as executor
    request = tmp_path / 'request.json'
    result = tmp_path / 'result.json'
    request.write_text(json.dumps({'url': 'https://test.example/', 'cases': [{'id': 1}, {'id': 2}]}), encoding='utf8')
    monkeypatch.setattr('sys.argv', ['ego_executor', '--request', str(request), '--result', str(result)])
    monkeypatch.setattr(executor, 'get_settings', lambda: Settings(_env_file=None, TEST_WEB_URL='https://test.example/', QA_MODEL_PROVIDER='qoder_proxy'))
    decisions = iter([{'action': 'failed', 'actual': '子公司错误'}, {'action': 'passed', 'actual': '第二条正确'}])
    monkeypatch.setattr(executor, 'qa_client', lambda _: (SimpleNamespace(responses=SimpleNamespace(
        create=lambda **_: SimpleNamespace(output_text=json.dumps(next(decisions))))), 'model'))
    def cli(folder, index, source):
        if 'case-1.png' in source:
            raise ValueError('screenshot_timeout')
        if 'browser_state.json' in source:
            (folder / 'browser_state.json').write_text(json.dumps({'space': 7, 'page': 'p1',
                'url': 'https://test.example/', 'snapshot': 'loaded', 'loading': False}), encoding='utf8')
    monkeypatch.setattr(executor, 'cli_round', cli)
    executor.main()
    rows = json.loads(result.read_text(encoding='utf8'))['cases']
    assert rows[0]['observed_status'] == 'failed' and '子公司错误' in rows[0]['actual']
    assert rows[0]['status'] == 'blocked' and rows[0]['evidence_error'] == 'ValueError'
    assert rows[1]['status'] == 'passed'
