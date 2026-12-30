"""单机任务执行器：调用已校验的 CLI，固定保存结果与追踪记录。"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from config import Settings, get_settings
from manager.store import TaskStore
from tools.feishu import read_feishu_doc_value
from utils.context import AgentContext


def _command(task_id: str, data: dict, settings: Settings) -> tuple[list[str], dict[str, str]]:
    root = Path(__file__).resolve().parents[1]
    output_dir = root / "results" / "tasks" / task_id
    output_dir.mkdir(parents=True, exist_ok=True)
    artifacts = {
        "output": str(output_dir / "output.json"),
        "report": str(output_dir / "report.md"),
        "trace": str(output_dir / "trace.json"),
        "audit": str(output_dir / "audit.json"),
    }
    configured_path = Path(data["code_path"])
    code_root = str(configured_path) if configured_path.is_absolute() else settings.CODE_ROOT
    code_path = "." if configured_path.is_absolute() else data["code_path"]
    command = [sys.executable, str(root / "main.py"), data["kind"],
               "--doc", data["requirement_url"], "--code", code_path,
               "--code-root", code_root, "--git-ref", data["git_ref"]]
    provider = data.get("model_provider")
    if provider:
        model = settings.default_model_id(provider)
        if settings.MODEL_ID and provider != settings.AGENT_RUNTIME:
            model = settings.model_copy(update={"MODEL_ID": ""}).default_model_id(provider)
        command.extend(["--runtime", provider, "--model", data.get("model_id") or model])
    if data["kind"] == "generate":
        command.extend(["--project", data["project_id"], "--platform", data["platform_backend"]])
    else:
        for design in data["design_urls"]:
            command.extend(["--design", design])
    for key, value in artifacts.items():
        command.extend(["--" + key, value])
    return command, artifacts


def run_once(store: TaskStore, settings: Settings | None = None, *, direct_only: bool = False) -> dict | None:
    settings = settings or get_settings()
    database = store.engine.url
    knowledge_db = (Path(database.database).parent if database.get_backend_name() == "sqlite"
                    and database.database != ":memory:" else Path(__file__).resolve().parents[1] / "results") / "test_knowledge.sqlite3"
    publication = store.claim_outbox(lease_seconds=settings.MANAGER_WORKER_TIMEOUT_SECONDS + 60,
                                     direct_only=direct_only)
    if publication:
        try:
            data = store.publish_input(publication["outbox_id"])
            root = Path(__file__).resolve().parents[1]
            command = [sys.executable, str(root / "main.py"), "publish", "--platform", data["platform_backend"],
                       "--project", data["project_id"], "--cases", data["output"],
                       "--trace", data["trace"], "--write"]
            result = subprocess.run(command, cwd=root, env=os.environ.copy(),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=settings.MANAGER_WORKER_TIMEOUT_SECONDS, check=False)
            success = result.returncode == 0
        except Exception:
            success = False
        completed = store.complete_outbox(publication["outbox_id"], success=success,
                                          attempt=publication["attempt"])
        if success and knowledge_db.is_file():
            from manager.test_knowledge import TestKnowledge
            try:
                TestKnowledge(knowledge_db).remember_cases(Path(data["output"]), "用例平台目录 " + data["project_id"])
            except (OSError, ValueError, sqlite3.Error):
                pass
        return completed
    claimed = store.claim_next(direct_only=direct_only)
    if not claimed:
        return None
    task_id = claimed["task_id"]
    try:
        data = store.input_for_worker(task_id)
        expected = data.get("expected_source_sha256")
        if expected:
            source_context = AgentContext(config=settings)
            read_feishu_doc_value(data["requirement_url"], context=source_context)
            if source_context.document_hashes[data["requirement_url"]] != expected:
                raise ValueError("飞书需求在入队后变化")
        command, artifacts = _command(task_id, data, settings)
        if data["kind"] == "generate" and knowledge_db.is_file():
            command.extend(["--knowledge-db", str(knowledge_db.resolve())])
        environment = os.environ.copy()
        # Only the publication worker writes to the platform.
        environment["ENABLE_AUTO_WRITE"] = "false"
        environment["PYTHONIOENCODING"] = "utf-8"
        try:
            result = subprocess.run(command, cwd=Path(__file__).resolve().parents[1],
                                    env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=settings.MANAGER_WORKER_TIMEOUT_SECONDS, check=False)
            success = result.returncode == 0
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            success = False
            exit_code = -1
        verified = {key: value for key, value in artifacts.items() if Path(value).is_file()}
        verified["exit_code"] = exit_code
        if not all(key in verified for key in ("output", "trace", "audit")):
            success = False
        if success and expected:
            trace = json.loads(Path(artifacts["trace"]).read_text(encoding="utf-8"))
            if trace.get("documents", {}).get(data["requirement_url"]) != expected:
                success = False
        return store.finish(task_id, success=success, artifacts=verified,
                            expected_state_version=claimed["state_version"],
                            approval_ttl_hours=settings.MANAGER_APPROVAL_TTL_HOURS)
    except Exception:
        # 不保存原始异常或子进程输出，避免回显平台、模型或飞书凭据。
        return store.finish(task_id, success=False, artifacts={"exit_code": -2},
                            expected_state_version=claimed["state_version"])


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="AI QA 本地任务执行器")
    parser.add_argument("--once", action="store_true", help="只执行一个待处理任务")
    parser.add_argument("--interval", type=float, default=3, help="空队列轮询间隔（秒）")
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    settings = get_settings()
    store = TaskStore(settings.MANAGER_DATABASE_URL)
    if args.once:
        result = run_once(store, settings)
        print("无待处理任务" if result is None else f"任务 {result['task_id']}：{result['status']}")
        return
    while True:
        result = run_once(store, settings)
        if result is None:
            time.sleep(args.interval)
        else:
            print(f"任务 {result['task_id']}：{result['status']}", flush=True)


if __name__ == "__main__":
    main()
