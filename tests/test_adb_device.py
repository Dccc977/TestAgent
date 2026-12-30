import pytest

from manager.adb_device import AdbDevice


def device():
    instance = object.__new__(AdbDevice)
    instance.package = 'test.app'
    return instance


def test_adb_rejects_password_unknown_controls_and_shell_text():
    instance = device()
    instance.call = lambda *args, **kw: pytest.fail('invalid input must not reach device')
    with pytest.raises(ValueError):
        instance.act({'action': 'tap', 'target': 'missing'}, {})
    with pytest.raises(ValueError):
        instance.act({'action': 'fill', 'target': '1', 'value': '$(id)'}, {'1': {
            'enabled': 'true', 'password': 'false', 'class': 'android.widget.EditText', 'bounds': '[0,0][20,20]'}})
    with pytest.raises(ValueError):
        instance.act({'action': 'tap', 'target': '1'}, {'1': {'password': 'true'}})


def test_adb_operates_observed_bounds_and_encodes_spaces():
    instance = device()
    calls = []
    instance.call = lambda *args, **kw: calls.append(args)
    instance.act({'action': 'fill', 'target': '1', 'value': 'BOT 1209'}, {'1': {
        'enabled': 'true', 'password': 'false', 'class': 'android.widget.EditText',
        'bounds': '[10,20][30,60]', 'text': 'old'}})
    assert calls[0] == ('shell', 'input', 'tap', '20', '40')
    assert calls[-1] == ('shell', 'input', 'text', 'BOT%s1209')


def test_adb_rejects_foreground_outside_target():
    instance = device()
    instance.call = lambda *args, **kw: 'mCurrentFocus=Window{abc u0 com.android.settings/.Settings}'
    with pytest.raises(ValueError, match='目标 App'):
        instance.observe()
