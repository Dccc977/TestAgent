"""Operate only the selected Android device through ADB."""

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET


class AdbDevice:
    def __init__(self, url, udid, package, *, system_port=None):
        self.adb = shutil.which('adb')
        if not self.adb:
            raise ValueError('ADB 未安装或不在 PATH 中')
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', udid) or not re.fullmatch(r'[A-Za-z0-9_.]+', package):
            raise ValueError('模拟器 ID 或 App 包名无效')
        self.udid, self.package = udid, package
        if self.call('get-state').strip() != 'device':
            raise ValueError('指定模拟器尚未连接')
        if not self.call('shell', 'pm', 'path', package).startswith('package:'):
            raise ValueError('模拟器未安装目标 App')
        self.call('shell', 'monkey', '-p', package, '-c', 'android.intent.category.LAUNCHER', '1')

    def call(self, *args, binary=False):
        output = subprocess.run([self.adb, '-s', self.udid, *args], shell=False,
                                capture_output=True, timeout=30, check=True).stdout
        return output if binary else output.decode('utf-8', errors='replace')

    def observe(self):
        focus = self.call('shell', 'dumpsys', 'window', 'windows')
        focused = re.search(r'mCurrentFocus=.*?\s([\w.]+)/', focus)
        if not focused or focused[1] != self.package:
            raise ValueError('当前页面不在目标 App 内')
        self.call('shell', 'uiautomator', 'dump', '/sdcard/testagent-window.xml')
        root = ET.fromstring(self.call('shell', 'cat', '/sdcard/testagent-window.xml'))
        nodes = {}
        for element in root.iter('node'):
            attr = element.attrib
            if attr.get('package') == self.package and (attr.get('text') or attr.get('content-desc')
                    or attr.get('clickable') == 'true' or attr.get('class', '').endswith('EditText')):
                nodes[str(len(nodes) + 1)] = dict(attr)
        return nodes

    def act(self, decision, nodes):
        action = decision.get('action')
        if action == 'back':
            return self.call('shell', 'input', 'keyevent', '4')
        if action in {'scroll_down', 'scroll_up'}:
            sizes = re.findall(r'(\d+)x(\d+)', self.call('shell', 'wm', 'size'))
            if not sizes:
                raise ValueError('无法读取模拟器屏幕尺寸')
            width, height = map(int, sizes[-1])
            start, end = int(height * .75), int(height * .3)
            if action == 'scroll_up':
                start, end = end, start
            return self.call('shell', 'input', 'swipe', str(width // 2), str(start), str(width // 2), str(end), '500')
        node = nodes.get(str(decision.get('target')))
        if action not in {'tap', 'fill', 'search'} or not node:
            raise ValueError('只能操作当前已观察到的控件')
        if node.get('password') == 'true' or node.get('enabled') == 'false':
            raise ValueError('密码或禁用控件需要人工处理')
        bounds = re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', node.get('bounds', ''))
        if not bounds:
            raise ValueError('控件缺少有效坐标')
        if action != 'tap' and not node.get('class', '').endswith('EditText'):
            raise ValueError('只能在输入框填写或搜索')
        value = decision.get('value', '')
        if action == 'fill' and (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9 @._:+,/-]{0,300}', value)):
            raise ValueError('ADB 原生输入不支持该文本，请配置 Appium 执行此用例')
        left, top, right, bottom = map(int, bounds.groups())
        self.call('shell', 'input', 'tap', str((left + right) // 2), str((top + bottom) // 2))
        if action == 'search':
            return self.call('shell', 'input', 'keyevent', '66')
        if action == 'fill':
            self.call('shell', 'input', 'keyevent', '123')
            if node.get('text'):
                self.call('shell', 'input', 'keyevent', *(['67'] * len(node['text'])))
            if value:
                self.call('shell', 'input', 'text', value.replace(' ', '%s'))

    def screenshot(self, path):
        raw = self.call('exec-out', 'screencap', '-p', binary=True)
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('模拟器截图无效')
        path.write_bytes(raw)

    def close(self):
        pass
