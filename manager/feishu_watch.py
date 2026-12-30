"""定时读取已登记的飞书文档；正文变化时入队草稿任务。"""

import argparse
import hashlib
import sys
import time

import httpx

from config import Settings, get_settings
from manager.store import TaskStore
from tools.common import ToolFailure
from tools.feishu import read_feishu_doc_value
from tools.feishu_iteration import discover_iteration
from utils.context import AgentContext


def check_once(store: TaskStore, settings: Settings | None = None) -> dict[str, int]:
    settings = settings or get_settings()
    context = AgentContext(config=settings)
    counts = {"checked": 0, "enqueued": 0, "failed": 0}
    for watch in store.active_watches():
        counts["checked"] += 1
        document = watch["requirement_url"]
        context.document_hashes.pop(document, None)
        context.document_visible_text.pop(document, None)
        try:
            read_feishu_doc_value(document, context=context)
            digest = context.document_hashes[document]
            _, created = store.enqueue_watch_version(watch["watch_id"], digest)
            counts["enqueued"] += int(created)
        except ToolFailure as exc:
            store.update_watch_check(watch["watch_id"], error_code=exc.code)
            counts["failed"] += 1
        except httpx.HTTPError:
            store.update_watch_check(watch["watch_id"], error_code="NETWORK_ERROR")
            counts["failed"] += 1
    for watch in store.active_iteration_watches():
        counts["checked"] += 1
        try:
            found = discover_iteration(watch["root_url"], watch["iteration"], context=context)
            document = found["requirement_url"]
            context.document_hashes.pop(document, None)
            read_feishu_doc_value(document, context=context)
            digest = context.document_hashes[document]
            created = False
            if watch["kind"] != "read":
                fields = {"project_id": watch["project_id"], "requirement_url": document,
                          "design_urls": watch["design_urls"], "git_ref": watch["git_ref"],
                          "code_path": watch["code_path"], "kind": watch["kind"],
                          "platform_backend": watch["platform_backend"]}
                key = hashlib.sha256((watch["watch_id"] + document + digest).encode("utf-8")).hexdigest()
                _, created = store.create(fields, idempotency_key=key, actor="feishu-iteration",
                                          expected_source_sha256=digest)
            store.update_iteration_watch(watch["watch_id"], iteration=found["iteration"],
                                         document_url=document, content_sha256=digest)
            counts["enqueued"] += int(created)
        except ToolFailure as exc:
            store.update_iteration_watch(watch["watch_id"], error_code=exc.code)
            counts["failed"] += 1
        except httpx.HTTPError:
            store.update_iteration_watch(watch["watch_id"], error_code="NETWORK_ERROR")
            counts["failed"] += 1
    return counts


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="飞书文档自动读取")
    parser.add_argument("--once", action="store_true", help="仅扫描一次")
    args = parser.parse_args()
    settings = get_settings()
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    if args.once:
        print(check_once(store, settings))
        return
    while True:
        counts = check_once(store, settings)
        print(f"飞书检查 {counts['checked']}；新任务 {counts['enqueued']}；失败 {counts['failed']}", flush=True)
        time.sleep(settings.FEISHU_WATCH_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
