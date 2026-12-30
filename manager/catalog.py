"""本机业务线与代码仓库配置。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class BusinessCatalog:
    def __init__(self, path: Path | None = None):
        self.path = path or Path(__file__).resolve().parents[1] / "results" / "business_lines.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def list(self) -> list[dict]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, lines: list[dict]) -> None:
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(lines, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, self.path)

    def upsert_line(self, key: str, name: str, iteration_root_url: str) -> dict:
        with self._lock:
            lines = self.list()
            row = next((item for item in lines if item["key"] == key), None)
            if row is None:
                row = {"key": key, "name": name, "iteration_root_url": iteration_root_url,
                       "repositories": []}
                lines.append(row)
            else:
                row.update(name=name, iteration_root_url=iteration_root_url)
            self._save(lines)
            return row

    def upsert_repository(self, line_key: str, name: str, git_url: str, local_path: str,
                          *, review_notification: dict | None = None) -> dict:
        with self._lock:
            lines = self.list()
            line = next((item for item in lines if item["key"] == line_key), None)
            if line is None:
                raise KeyError(line_key)
            repo = next((item for item in line["repositories"] if item["name"] == name), None)
            if repo is None:
                repo = {"name": name, "git_url": git_url, "local_path": local_path}
                line["repositories"].append(repo)
            else:
                repo.update(git_url=git_url, local_path=local_path)
            if review_notification is not None:
                repo["review_notification"] = review_notification
            self._save(lines)
            return repo
