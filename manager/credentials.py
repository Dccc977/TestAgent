"""Persist workbench credentials in the existing local dotenv configuration."""

import os
from io import StringIO
from pathlib import Path

from dotenv.parser import parse_stream

from utils.artifacts import write_text_atomic


CREDENTIAL_FIELDS = {
    "tms": "TMS_TOKEN",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "qoder": "QODER_PROXY_API_KEY",
    "magpie": "MAGPIE_API_KEY",
    "magpie-url": "MAGPIE_API_BASE",
}


class CredentialError(ValueError):
    """An input error safe to show in the configuration page."""


def save_credential(path: Path, field: str, value: str) -> None:
    if field not in CREDENTIAL_FIELDS.values():
        raise CredentialError("不支持此配置项")
    if (not value or len(value) > 4096 or any(not char.isprintable() or char.isspace() for char in value)
            or "${" in value):
        raise CredentialError("令牌或密钥格式无效，请输入单行值")

    override = next((item for key, item in os.environ.items() if key.upper() == field and item), None)
    if override is not None and override != value:
        raise CredentialError("此配置由进程环境变量覆盖，请先移除该项覆盖")

    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    line = f"{field}='{escaped}'\n"
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    bindings = parse_stream(StringIO(original[len(bom):]))
    parts = []
    found = False
    for binding in bindings:
        if binding.key and binding.key.upper() == field:
            parts.append(line)
            found = True
        else:
            parts.append(binding.original.string)
    content = "".join(parts)
    if not found:
        separator = "\n" if content and not content.endswith("\n") else ""
        content += separator + line
    write_text_atomic(str(path), bom + content)
