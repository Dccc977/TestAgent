"""Resolve repositories for read-only Git workflows without requiring a checkout."""

import hashlib
import os
import subprocess
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit


_cache_lock = Lock()


def validate_git_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or not parsed.path.endswith(".git") or any(char.isspace() for char in url)):
        raise ValueError("请填写不含凭据的 HTTPS Git 地址")


def repository_path(repo: dict, cache_root: Path) -> Path:
    if repo.get("local_path"):
        path = Path(repo["local_path"]).resolve()
        if path.is_dir():
            return path
    url = repo["git_url"]
    validate_git_url(url)
    path = cache_root / "git_cache" / hashlib.sha256(url.encode()).hexdigest()
    with _cache_lock:
        if not (path / "HEAD").is_file():
            path.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--bare", "--quiet", str(path)],
                           capture_output=True, timeout=20, check=True)
        subprocess.run(["git", "-C", str(path), "config", "--local", "remote.origin.url", url],
                       capture_output=True, timeout=20, check=True)
    return path


def git_environment() -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
