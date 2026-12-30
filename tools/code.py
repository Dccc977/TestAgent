"""本地代码目录浏览与文件读取工具。"""

import os
from pathlib import Path

from agents import RunContextWrapper, function_tool

from config import get_settings
from tools.common import invoke_tool, is_sensitive_path
from tools.git_tools import list_git_files_value, read_git_file_value
from utils.context import AgentContext, truncate_content


_IGNORED_DIRECTORIES = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
}


def _resolve_code_path(path: str, context: AgentContext | None = None) -> tuple[Path | None, str | None]:
    """解析代码路径，并确保它没有越过 CODE_ROOT。"""

    settings = context.config if context else get_settings()
    root = Path(settings.CODE_ROOT).expanduser().resolve()
    requested = Path(path).expanduser()
    candidate = (
        requested.resolve()
        if requested.is_absolute()
        else (root / requested).resolve()
    )
    if candidate != root and root not in candidate.parents:
        return None, f"错误：路径超出 CODE_ROOT：{path}"
    if requested.is_absolute():
        return None, "错误：只接受相对 CODE_ROOT 的路径"
    return candidate, None


def list_code_files_value(path: str, max_depth: int = 3, *, context: AgentContext | None = None) -> str:
    """列出指定路径下的文件目录树。

    Args:
        path: 要列出的目录路径。
        max_depth: 最大递归深度，默认 3。

    Returns:
        缩进格式的文件树字符串；路径无效或读取失败时返回错误信息。
    """
    try:
        resolved_path, error = _resolve_code_path(path, context)
        if error:
            return error
        assert resolved_path is not None
        if context and context.code_revision:
            tree = list_git_files_value(path, max(0, max_depth), context=context)
            context.listed_paths.add(path)
            return tree
        root_path = str(resolved_path)
        if not os.path.exists(root_path):
            return f"错误：目录不存在：{path}"
        if not os.path.isdir(root_path):
            return f"错误：指定路径不是目录：{path}"

        depth_limit = max(0, max_depth)
        root_name = os.path.basename(os.path.normpath(root_path)) or root_path
        tree_lines = [f"{root_name}/"]

        for current_root, directories, files in os.walk(root_path):
            relative_path = os.path.relpath(current_root, root_path)
            current_depth = (
                0 if relative_path == "." else len(relative_path.split(os.sep))
            )

            directories[:] = sorted(
                directory
                for directory in directories
                if directory not in _IGNORED_DIRECTORIES
            )
            files.sort()

            if current_depth > depth_limit:
                directories.clear()
                continue

            if relative_path != ".":
                tree_lines.append(
                    f"{'    ' * current_depth}{os.path.basename(current_root)}/"
                )

            file_indent = "    " * (current_depth + 1)
            tree_lines.extend(f"{file_indent}{file_name}" for file_name in files)

            if current_depth >= depth_limit:
                directories.clear()

        if context:
            context.listed_paths.add(path)
        limit = context.config.MAX_TOOL_CHARS if context else 50000
        return truncate_content("\n".join(tree_lines), limit)
    except Exception as exc:
        return f"读取目录失败：{exc}"


def read_code_file_value(file_path: str, start_line: int = 1, end_line: int = 500, *, context: AgentContext | None = None) -> str:
    """读取指定代码文件的内容。

    Args:
        file_path: 文件路径。

    Returns:
        文件内容字符串，超过 500 行会截断；读取失败时返回错误信息。
    """
    if start_line < 1 or end_line < start_line or end_line - start_line >= 1000:
        return "错误：行范围无效；每次最多读取 1000 行"
    resolved_path, error = _resolve_code_path(file_path, context)
    if error:
        return error
    assert resolved_path is not None
    resolved_file_path = str(resolved_path)
    if is_sensitive_path(file_path) or is_sensitive_path(str(resolved_path)):
        return "错误：拒绝读取凭据文件"

    from_git = bool(context and context.code_revision)
    if not from_git and not os.path.exists(resolved_file_path):
        return f"错误：文件不存在：{file_path}"
    if not from_git and not os.path.isfile(resolved_file_path):
        return f"错误：指定路径不是文件：{file_path}"

    try:
        revision = ''
        if from_git:
            root = Path(context.config.CODE_ROOT).expanduser().resolve()
            text, revision = read_git_file_value(resolved_path.relative_to(root).as_posix(), context)
            lines = text.splitlines()
        else:
            if resolved_path.stat().st_size > 2_000_000:
                return "错误：文件超过 2 MB，请缩小输入文件"
            with open(resolved_file_path, "r", encoding="utf-8-sig") as file:
                lines = file.read().splitlines()

        total_lines = len(lines)
        if total_lines and start_line > total_lines:
            return f"错误：start_line 超出文件行数 {total_lines}"
        selected_lines = lines[start_line - 1:end_line]
        content = "\n".join(selected_lines)
        limit = context.config.MAX_TOOL_CHARS if context else 50000
        visible_lines = len(selected_lines) if len(content) <= limit else content[:limit].count("\n")
        if context:
            root = Path(context.config.CODE_ROOT).expanduser().resolve()
            relative = resolved_path.relative_to(root).as_posix()
            context.read_files.add(relative)
            context.read_file_revisions[relative] = revision
            if visible_lines:
                context.read_file_ranges.setdefault(relative, []).append((start_line, start_line + visible_lines - 1))
        if total_lines > end_line or start_line > 1:
            truncation_notice = (
                f"[文件共 {total_lines} 行，当前显示 {start_line}-{min(end_line, total_lines)} 行；可调整 start_line/end_line 继续读取]"
            )
            content = f"{content}\n{truncation_notice}"
        return truncate_content(content, limit)
    except Exception as exc:
        return f"读取文件失败：{exc}"


@function_tool
def list_code_files(wrapper: RunContextWrapper[AgentContext], path: str, max_depth: int = 3) -> str:
    """列出指定路径下的文件目录树。"""

    context = wrapper.context
    return invoke_tool(context, "list_code_files", lambda: list_code_files_value(path, max_depth, context=context)).model_dump_json()


@function_tool
def read_code_file(wrapper: RunContextWrapper[AgentContext], file_path: str, start_line: int = 1, end_line: int = 500) -> str:
    """读取 CODE_ROOT 内代码；分析任务自动读取目标 Git 版本。行号从 1 开始，每次最多 1000 行。"""
    context = wrapper.context
    return invoke_tool(context, "read_code_file", lambda: read_code_file_value(file_path, start_line, end_line, context=context)).model_dump_json()
