"""测试平台写入结果测试。"""

import pytest

from tools.platform import PlatformWriteError, write_testcases_to_platform


def test_platform_write_can_raise_for_automation() -> None:
    with pytest.raises(PlatformWriteError, match="JSON 格式错误"):
        write_testcases_to_platform(
            "not-json",
            "project-1",
            raise_on_error=True,
        )


def test_platform_tool_keeps_readable_error_for_agent() -> None:
    result = write_testcases_to_platform("not-json", "project-1")

    assert result.startswith("测试用例校验失败")
