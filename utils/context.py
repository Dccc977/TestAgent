"""上下文对象与工具函数。"""

from dataclasses import dataclass, field
from typing import Any

from config import Settings


@dataclass
class AgentContext:
    """Agent 运行上下文。"""

    config: Settings
    enable_mock: bool = False
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    preflight_events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    documents: set[str] = field(default_factory=set)
    document_hashes: dict[str, str] = field(default_factory=dict)
    document_visible_text: dict[str, str] = field(default_factory=dict, repr=False)
    document_parse_gaps: dict[str, list[str]] = field(default_factory=dict)
    source_changed: bool = False
    listed_paths: set[str] = field(default_factory=set)
    read_files: set[str] = field(default_factory=set)
    read_file_revisions: dict[str, str] = field(default_factory=dict)
    read_file_ranges: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    code_revision: str = ""
    git_ranges: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    existing_cases: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    feishu_token: str = field(default="", repr=False)
    feishu_token_expires_at: float = field(default=0, repr=False)
    requirement_source: str | None = None

    def reset_evidence(self) -> None:
        """每次工作流隔离证据，避免复用上下文绕过数据获取。"""
        self.tool_events[:] = self.preflight_events
        self.preflight_events.clear()
        self.documents.clear()
        self.document_hashes.clear()
        self.document_visible_text.clear()
        self.document_parse_gaps.clear()
        self.source_changed = False
        self.listed_paths.clear()
        self.read_files.clear()
        self.read_file_revisions.clear()
        self.read_file_ranges.clear()
        self.code_revision = ""
        self.git_ranges.clear()
        self.existing_cases.clear()


def truncate_content(text: str, max_chars: int = 50000) -> str:
    """截断过长的文本内容，防止超过 token 限制。

    Args:
        text: 原始文本
        max_chars: 最大字符数，默认 50000

    Returns:
        截断后的文本，如果被截断会附加提示
    """
    if len(text) <= max_chars:
        return text

    return (
        f"{text[:max_chars]}\n\n"
        f"[... 内容已截断，原文共 {len(text)} 字符，仅显示前 {max_chars} 字符]"
    )
