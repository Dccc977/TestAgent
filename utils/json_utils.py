"""JSON 修复与测试用例校验工具。"""

import json
import re

from pydantic import ValidationError

from models.schemas import TestCase, TestCaseList


def fix_json(raw: str) -> str:
    """尝试修复常见的 JSON 格式错误。

    修复：
    - 去除 markdown 代码块标记 (```json ... ```)
    - 去除尾部多余逗号
    - 去除注释行

    Args:
        raw: 可能格式有误的 JSON 字符串

    Returns:
        修复后的 JSON 字符串
    """
    fixed = raw.strip()
    if fixed.startswith('```') and fixed.endswith('```'):
        fixed = re.sub(r"\A```(?:json)?\s*\n?", "", fixed, flags=re.IGNORECASE)[:-3].strip()
    # 只处理字符串之外的注释和逗号，保留步骤中的 URL、代码与标点。
    result: list[str] = []
    quoted = escaped = False
    index = 0
    while index < len(fixed):
        char = fixed[index]
        if quoted:
            result.append(char)
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            result.append(char)
        elif fixed.startswith('//', index) or char == '#':
            while index < len(fixed) and fixed[index] not in '\r\n':
                index += 1
            continue
        elif char == ',':
            following = index + 1
            while following < len(fixed):
                if fixed[following].isspace():
                    following += 1
                elif fixed.startswith('//', following) or fixed[following] == '#':
                    while following < len(fixed) and fixed[following] not in '\r\n':
                        following += 1
                else:
                    break
            if following >= len(fixed) or fixed[following] not in '}]':
                result.append(char)
        else:
            result.append(char)
        index += 1
    return ''.join(result).strip()


def validate_testcases(json_str: str) -> tuple[bool, TestCaseList | str]:
    """校验 JSON 字符串是否符合 TestCaseList Schema。

    Args:
        json_str: JSON 字符串

    Returns:
        (True, TestCaseList) 校验成功
        (False, error_message) 校验失败
    """
    try:
        data = json.loads(json_str)
        if isinstance(data, list):
            data = {"cases": data}
        return True, TestCaseList.model_validate(data)
    except (json.JSONDecodeError, ValidationError, TypeError) as direct_error:
        direct_error_message = f"{type(direct_error).__name__}: {direct_error}"
        repaired = fix_json(json_str)

    try:
        data = json.loads(repaired)
        if isinstance(data, list):
            data = {"cases": data}
        return True, TestCaseList.model_validate(data)
    except (json.JSONDecodeError, ValidationError, TypeError) as repaired_error:
        error_message = (
            "测试用例 JSON 校验失败。"
            f"原始内容解析错误：{direct_error_message}；"
            f"修复后解析错误：{type(repaired_error).__name__}: {repaired_error}"
        )
        return False, error_message
