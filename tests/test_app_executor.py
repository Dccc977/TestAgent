from types import SimpleNamespace

import httpx
import pytest

from manager.app_executor import AppiumDevice, execute


def test_missing_device_blocks_without_connecting(tmp_path):
    def forbidden(*a):
        pytest.fail('不得连接设备')
    out = execute({'cases': [{'id': 1}]}, tmp_path, SimpleNamespace(), device_factory=forbidden)
    assert out['cases'][0]['status'] == 'blocked'


def test_password_unknown_targets_and_remote_server_rejected():
    with pytest.raises(ValueError):
        AppiumDevice('http://example.com:4723', 'device', 'package')
    device = object.__new__(AppiumDevice)
    with pytest.raises(ValueError):
        device.act({'action': 'tap', 'target': '2'}, {})
    with pytest.raises(ValueError):
        device.act({'action': 'fill', 'target': '1'}, {'1': {'password': 'true', 'enabled': 'true'}})


def test_success_records_steps_screenshot_and_closes(tmp_path):
    calls = []
    class Device:
        def __init__(self, *a): pass
        def observe(self): return {'1': {'text': '提交'}}
        def act(self, decision, nodes): calls.append('tap')
        def screenshot(self, path): path.write_bytes(b'image')
        def close(self): calls.append('close')
    decisions = iter([{'action': 'tap', 'target': '1'}, {'action': 'passed', 'actual': '页面显示提交成功'}])
    output = execute({'udid': 'test', 'package': 'test.app', 'cases': [{'id': 1}]}, tmp_path,
                     SimpleNamespace(), device_factory=Device, decide=lambda p: next(decisions))
    assert output['cases'][0]['status'] == 'passed'
    assert (tmp_path / output['cases'][0]['screenshots'][0]).is_file()
    assert len(output['cases'][0]['steps']) == 1
    assert calls == ['tap', 'close']


def test_appium_disconnect_on_cleanup_preserves_case_result(tmp_path):
    class Device:
        def __init__(self, *args):
            pass

        def observe(self):
            return {'1': {'text': '测试页面'}}

        def close(self):
            raise httpx.ReadError('device disconnected')

    result = execute({'udid': 'test', 'package': 'test.app', 'cases': [{'id': 1}]}, tmp_path,
                     SimpleNamespace(), device_factory=Device,
                     decide=lambda _: {'action': 'blocked', 'actual': '测试账号未就绪'})
    assert result['cases'][0]['actual'] == '测试账号未就绪'
    assert result['cleanup_error'].startswith('关闭 Appium 会话失败')


def test_search_field_without_resource_id_uses_observed_label(monkeypatch):
    device = object.__new__(AppiumDevice)
    calls = []

    def command(method, path, body):
        calls.append((path, body))
        if path == 'elements':
            return [{'element-6066-11e4-a52e-4f735466cecf': 'field'}]

    monkeypatch.setattr(device, 'command', command)
    nodes = {'1': {'text': '搜索门店名称', 'class': 'android.widget.EditText',
                   'resource-id': '', 'content-desc': '', 'password': 'false', 'enabled': 'true'}}
    device.act({'action': 'search', 'target': '1'}, nodes)
    assert calls[0][1]['value'] == "//*[@text='搜索门店名称' and @class='android.widget.EditText']"
    assert calls[-1][1] == {'script': 'mobile: performEditorAction', 'args': [{'action': 'search'}]}
