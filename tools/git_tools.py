"""Git 代码变更信息读取工具。"""

import os
import subprocess
from pathlib import Path

from agents import RunContextWrapper, function_tool

from config import get_settings
from tools.common import ToolFailure, invoke_tool, is_sensitive_path
from utils.context import AgentContext, truncate_content


def get_git_diff_value(ref: str = "HEAD", base: str = "HEAD~1", *, context: AgentContext | None = None) -> str:
    """获取 Git 变更的文件列表和 diff 摘要。

    Args:
        ref: 目标引用，默认 HEAD。
        base: 基准引用，默认 HEAD~1。

    Returns:
        变更文件列表和 diff 统计摘要；执行失败时返回可读错误信息。
    """
    try:
        settings = context.config if context else get_settings()
        if not ref.strip() or not base.strip() or ref.startswith('-') or base.startswith('-'):
            raise ToolFailure("INVALID_GIT_REF", "Git 引用为空或以 - 开头")
        code_root = str(Path(settings.CODE_ROOT).expanduser().resolve())
        if not os.path.isdir(code_root):
            raise ToolFailure("INVALID_CODE_ROOT", "CODE_ROOT 不是有效目录")

        common_options = {
            "cwd": code_root,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "check": True,
            "timeout": 30,
        }
        commits = []
        for revision in (base, ref):
            result = subprocess.run(["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"], **common_options)
            commits.append(result.stdout.strip())
        base_sha, ref_sha = commits
        if context and context.code_revision and context.code_revision != ref_sha:
            raise ToolFailure("SOURCE_CHANGED", "目标 Git 提交与本次任务锁定的版本不一致")
        files_result = subprocess.run(
            ["git", "-c", "core.quotePath=false", "diff", "--relative", "--name-only", "-z", base_sha, ref_sha, "--", "."],
            **common_options,
        )
        stat_result = subprocess.run(
            ["git", "diff", "--relative", "--stat", base_sha, ref_sha, "--", "."],
            **common_options,
        )

        patch_result = subprocess.run(
            ["git", "diff", "--relative", "--no-ext-diff", "--no-textconv", "--unified=5", base_sha, ref_sha, "--", ".",
             ":(icase,glob,exclude)**/.env", ":(icase,glob,exclude)**/.env.*",
             ":(icase,glob,exclude)**/.ssh/**",
             ":(icase,glob,exclude)**/*.pem", ":(icase,glob,exclude)**/*.key", ":(icase,glob,exclude)**/*.p12"],
            **common_options,
        )
        file_list = [path for path in files_result.stdout.split('\0') if path]
        text_changes = subprocess.run(
            ["git", "diff", "--relative", "--numstat", "-z", "--no-renames", "--diff-filter=ACMRT", base_sha, ref_sha, "--", "."],
            **common_options,
        )
        files = '\n'.join(file_list) or "（无变更文件）"
        stat = stat_result.stdout.strip() or "（无变更统计）"
        if context:
            readable = []
            for entry in text_changes.stdout.split('\0'):
                fields = entry.split('\t', 2)
                if len(fields) == 3 and fields[0] != '-' and not is_sensitive_path(fields[2]):
                    readable.append(fields[2])
            context.git_ranges[(base, ref)] = {"files": file_list, "readable_files": readable, "base_sha": base_sha, "ref_sha": ref_sha}
            context.code_revision = ref_sha
        limit = settings.MAX_TOOL_CHARS
        patch = truncate_content(patch_result.stdout.strip(), limit)
        return f"## 目标版本\nbase={base_sha}\nref={ref_sha}\n\n## 变更文件\n{files}\n\n## 变更统计\n{stat}\n\n## 实际 diff\n{patch}\n\n[凭据文件补丁已隐藏；如存在相关变更，需人工审核]"
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise ToolFailure("GIT_DIFF_FAILED", f"获取 Git 变更失败：{detail}") from exc
    except FileNotFoundError:
        raise ToolFailure("GIT_NOT_FOUND", "未找到 git 命令或工作目录")
    except subprocess.TimeoutExpired as exc:
        raise ToolFailure("GIT_TIMEOUT", "获取 Git 变更超时（30 秒）") from exc


def resolve_git_ref_value(ref: str, *, context: AgentContext) -> str:
    """在任务开始时把可变引用锁定为完整 Commit SHA。"""
    if not ref.strip() or ref.startswith("-"):
        raise ToolFailure("INVALID_GIT_REF", "Git 引用为空或以 - 开头")
    root = Path(context.config.CODE_ROOT).expanduser().resolve()
    if not root.is_dir():
        raise ToolFailure("INVALID_CODE_ROOT", "CODE_ROOT 不是有效目录")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=root, capture_output=True, check=True, timeout=30, text=True, encoding="utf-8",
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ToolFailure("GIT_REF_FAILED", "无法锁定 Git 提交；请检查 CODE_ROOT 和 --git-ref") from exc
    return result.stdout.strip()


def list_git_files_value(path: str, max_depth: int, *, context: AgentContext) -> str:
    """只列出固定提交中的文件，路径相对 CODE_ROOT。"""
    root = Path(context.config.CODE_ROOT).expanduser().resolve()
    relative_dir = Path(path).as_posix()
    relative_dir = "" if relative_dir == "." else relative_dir.rstrip("/")
    options = dict(cwd=root, capture_output=True, check=True, timeout=30)
    try:
        prefix = subprocess.run(["git", "rev-parse", "--show-prefix"], **options).stdout.decode("utf-8").strip()
        args = ["git", "ls-tree", "--full-tree", "-r", "-z", "--name-only", context.code_revision]
        if prefix or relative_dir:
            args.extend(["--", (prefix + relative_dir).rstrip("/")])
        result = subprocess.run(args, **options)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ToolFailure("GIT_TREE_FAILED", "无法列出固定 Git 提交中的文件") from exc
    entries = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        name = raw.decode("utf-8", errors="replace")
        if not name.startswith(prefix):
            continue
        name = name[len(prefix):]
        if relative_dir and not name.startswith(relative_dir.rstrip("/") + "/"):
            continue
        if is_sensitive_path(name):
            continue
        local = name[len(relative_dir.rstrip("/") + "/"):] if relative_dir else name
        if local.count("/") <= max_depth:
            entries.append(local)
    label = Path(relative_dir).name if relative_dir else root.name
    lines = [f"{label}/"]
    seen_dirs: set[str] = set()
    for name in sorted(entries):
        parts = name.split("/")
        for depth in range(1, len(parts)):
            directory = "/".join(parts[:depth])
            if directory not in seen_dirs:
                lines.append("    " * depth + parts[depth - 1] + "/")
                seen_dirs.add(directory)
        lines.append("    " * len(parts) + parts[-1])
    return truncate_content("\n".join(lines), context.config.MAX_TOOL_CHARS)


def read_git_file_value(file_path: str, context: AgentContext) -> tuple[str, str]:
    """读取目标提交的文件，避免工作树或其他分支内容污染分析。"""
    revision = context.code_revision
    if not revision or revision.startswith('-') or is_sensitive_path(file_path):
        raise ToolFailure("INVALID_GIT_REF", "Git 引用或文件路径无效")
    root = str(Path(context.config.CODE_ROOT).expanduser().resolve())
    options = dict(cwd=root, capture_output=True, check=True, timeout=30)
    try:
        commit = subprocess.run(['git', 'rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}'], **options).stdout.decode('utf-8').strip()
        prefix = subprocess.run(['git', 'rev-parse', '--show-prefix'], **options).stdout.decode('utf-8').strip()
        object_id = f'{commit}:{prefix}{file_path}'
        size = int(subprocess.run(['git', 'cat-file', '-s', object_id], **options).stdout)
        if size > 2_000_000:
            raise ToolFailure("FILE_TOO_LARGE", "Git 文件超过 2 MB")
        raw = subprocess.run(['git', 'show', '--no-ext-diff', '--no-textconv', object_id], **options).stdout
        return raw.decode('utf-8-sig'), commit
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise ToolFailure("GIT_FILE_FAILED", "目标 Git 版本中无法读取此文本文件") from exc


@function_tool
def get_git_diff(wrapper: RunContextWrapper[AgentContext], ref: str = "HEAD", base: str = "HEAD~1") -> str:
    """获取 Git 变更的文件列表和 diff 摘要。"""

    context = wrapper.context
    return invoke_tool(context, "get_git_diff", lambda: get_git_diff_value(ref, base, context=context)).model_dump_json()
