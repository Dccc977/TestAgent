"""本地任务 API 和最小管理界面。"""

import hmac
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field, model_validator

from config import ModelProvider, Settings, get_settings
from manager.store import TaskConflict, TaskNotFound, TaskStore
from manager.catalog import BusinessCatalog
from manager.credentials import CREDENTIAL_FIELDS, CredentialError, save_credential
from manager.enterprise_login import EnterpriseLogin, ROLE_LEVEL, SESSION_COOKIE, SESSION_SECONDS, STATE_COOKIE
from manager.workflow_models import WorkflowModels
from manager.workflow_jobs import WorkflowJobs
from manager.repositories import validate_git_url
from manager.qa_scan import QAScan, iteration_stories
from manager.tms_target import plan_iteration_generation, resolve_tms_target
from manager.requirement_sync import digest
from manager.qa_pipeline import case_execution_platform
from manager.test_knowledge import TestKnowledge
from manager.test_data_profiles import TestDataProfile, TestDataProfiles
from manager.preflight import run_preflight
from manager.iteration_review import match_qa_commits, run_iteration_review
from manager.review_flow import (demo_collaborative_review, run_live_collaborative_review,
                                 run_local_evidence_chain)
from tools.common import ToolFailure
from tools.feishu import _parse_document_reference
from tools.feishu_iteration import discover_iteration


class CreateTask(BaseModel):
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
    tms_iteration_id: int | None = Field(default=None, gt=0, exclude=True)
    requirement_url: str = Field(min_length=1, max_length=2048)
    design_urls: list[str] = Field(default_factory=list, max_length=20)
    git_ref: str = Field(default="HEAD", min_length=1, max_length=256)
    code_path: str = Field(default=".", min_length=1, max_length=256)
    kind: Literal["generate", "review"] = "generate"
    platform_backend: Literal["custom", "yunxiao", "tms"] = "tms"
    direct_publish: bool = False

    @model_validator(mode="after")
    def check_review(self):
        if self.direct_publish and (self.kind != "generate" or self.platform_backend != "tms"):
            raise ValueError("仅支持直接生成并发布平台用例")
        if self.tms_iteration_id is not None:
            if not self.direct_publish or self.project_id is not None:
                raise ValueError("按迭代自动匹配仅用于直接生成并写入用例平台")
        elif not self.project_id:
            raise ValueError("请选择用例平台迭代或填写目标目录")
        if self.kind == "review" and not self.design_urls:
            raise ValueError("评审任务至少需要一个设计文档")
        if any(not value.strip() for value in self.design_urls):
            raise ValueError("设计文档地址不能为空")
        return self


class BatchGenerateRequest(BaseModel):
    document_url: str = Field(min_length=1, max_length=2048)
    iteration_id: int = Field(gt=0)
    git_ref: str = Field(default="HEAD", min_length=1, max_length=256)
    code_path: str = Field(default=".", min_length=1, max_length=256)
    include_assets: bool = False


class RetryTask(BaseModel):
    expected_state_version: int = Field(ge=0)
    node_id: str | None = None


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    revision: int = Field(ge=0)
    comment: str = Field(default="", max_length=2000)


class WatchState(BaseModel):
    active: bool
    expected_state_version: int = Field(ge=0)


class CreateIterationWatch(BaseModel):
    project_id: str = Field(min_length=1, max_length=128)
    root_url: str = Field(min_length=1, max_length=2048)
    iteration: str = Field(default="latest", pattern=r"^(latest|20\d{6})$")
    design_urls: list[str] = Field(default_factory=list, max_length=20)
    git_ref: str = Field(default="HEAD", min_length=1, max_length=256)
    code_path: str = Field(default=".", min_length=1, max_length=256)
    kind: Literal["read", "generate", "review"] = "read"
    platform_backend: Literal["custom", "yunxiao", "tms"] = "tms"

    @model_validator(mode="after")
    def check_review(self):
        if self.kind == "review" and not self.design_urls:
            raise ValueError("评审任务至少需要一个设计文档")
        return self


class BusinessLineConfig(BaseModel):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=128)
    iteration_root_url: str = Field(min_length=1, max_length=2048)


class ReviewNotificationConfig(BaseModel):
    role: Literal['frontend', 'backend'] | None = None
    emails: list[str] = Field(default_factory=list, max_length=10)
    qa_emails: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode='after')
    def check_recipients(self):
        self.emails = list(dict.fromkeys(email.strip().lower() for email in self.emails))
        self.qa_emails = list(dict.fromkeys(email.strip().lower() for email in self.qa_emails))
        if bool(self.role) != bool(self.emails):
            raise ValueError('请同时配置 Review 归属和飞书邮箱')
        for email in self.emails + self.qa_emails:
            if len(email) > 254 or not re.fullmatch(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}', email):
                raise ValueError('请输入有效的负责人飞书邮箱')
        return self


class RepositoryConfig(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    git_url: str = Field(min_length=1, max_length=2048)
    local_path: str = Field(default="", max_length=512)
    review_notification: ReviewNotificationConfig | None = None


class EvidenceChainRequest(BaseModel):
    repository: str = Field(min_length=1, max_length=128)
    iteration: str = Field(pattern=r"^(latest|20\d{6})$")
    branch_iteration: str | None = Field(default=None, pattern=r"^20\d{6}$")
    requirement_title: str = Field(min_length=1, max_length=500)
    design_urls: list[str] = Field(default_factory=list, max_length=5)


class CollaborativeReviewRequest(EvidenceChainRequest):
    models: list[ModelProvider] | None = Field(default=None, min_length=1, max_length=3)
    tms_iteration_id: int | None = Field(default=None, gt=0)


class RequirementSyncRequest(BaseModel):
    document_url: str = Field(min_length=1,max_length=2048)
    iteration_id: int = Field(gt=0)
    confirmed_rules: str | None = Field(default=None,max_length=20000)

    @model_validator(mode='after')
    def check_source(self):
        try:_parse_document_reference(self.document_url)
        except ToolFailure as exc:raise ValueError(str(exc)) from exc
        return self


def _artifact(task: dict, key: str) -> Path | None:
    value = task["artifacts"].get(key)
    if not isinstance(value, str):
        return None
    root = (Path(__file__).resolve().parents[1] / "results" / "tasks" / task["task_id"]).resolve()
    path = Path(value).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


class ManualExecutionRequest(BaseModel):
    story_id: int = Field(gt=0)
    case_id: int = Field(gt=0)
    udid: str = Field(default="", max_length=128)
    package: str = Field(default="", max_length=255)
    defect_id: int | None = Field(default=None, gt=0)
    resume_run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ExploratoryRequest(EvidenceChainRequest):
    target: Literal["app", "ego"]
    udid: str = Field(default="", max_length=128)
    package: str = Field(default="", max_length=255)


class TmsDefectRequest(BaseModel):
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=10000)
    assignee_id: str = Field(min_length=1, max_length=128)
    level: Literal["BLOCKER", "CRITICAL", "MAJOR", "MINOR"]
    prob: Literal["ALWAYS", "LIKELY", "UNLIKELY"]


class FixedWorkflowRequest(BaseModel):
    story_id: int = Field(gt=0, lt=2**63)
    deployed_commits: dict[str, str] = Field(default_factory=dict)
    app_deployed_commits: dict[str, str] = Field(default_factory=dict)
    assignee_id: str = Field(default='', max_length=128)


class WorkflowResumeRequest(BaseModel):
    confirmed_case_ids: list[int] = Field(default_factory=list, max_length=1000)


class PublishExecutionRequest(BaseModel):
    plan_types: list[Literal['TEST', 'TEST_SMOKE']] = Field(min_length=1, max_length=2)

    @model_validator(mode='after')
    def unique_plans(self):
        if len(set(self.plan_types)) != len(self.plan_types):
            raise ValueError('请勿重复选择执行计划')
        return self


class KnowledgeEntry(BaseModel):
    kind: Literal["case", "defect", "rule"]
    title: str = Field(min_length=1, max_length=250)
    content: str = Field(min_length=1, max_length=4000)
    source: str = Field(default="", max_length=1000)


class AutomationRequest(EvidenceChainRequest):
    ui_target: Literal["web", "app"] = "web"
    story_id: int | None = Field(default=None, gt=0)


class QAReviewScope(BaseModel):
    line_key: str = Field(min_length=1, max_length=80)
    iteration: str = Field(pattern=r"^(latest|20\d{6})$")
    branch_iteration: str | None = Field(default=None, pattern=r"^20\d{6}$")


class QAScanSchedule(BaseModel):
    start_date: date | None = Field(...)
    review_scope: QAReviewScope | None = None


def create_app(settings: Settings | None = None, store: TaskStore | None = None,
               catalog: BusinessCatalog | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.MANAGER_ALLOW_LOCAL_TOKEN and not settings.MANAGER_API_TOKEN:
        raise RuntimeError("缺少 MANAGER_API_TOKEN；任务服务拒绝启动")
    store = store or TaskStore(settings.MANAGER_DATABASE_URL)
    catalog = catalog or BusinessCatalog()
    from manager.requirement_sync import RequirementSync
    sync_path = Path(store.engine.url.database).parent / 'requirement_sync.sqlite3' if store.engine.url.get_backend_name()=='sqlite' and store.engine.url.database!=':memory:' else None
    sync_service = RequirementSync(settings,path=sync_path)
    knowledge = TestKnowledge(sync_service.path.with_name("test_knowledge.sqlite3"))
    data_profiles = TestDataProfiles(sync_service.path.with_name("test_data_profiles.sqlite3"))
    sync_service.knowledge = knowledge
    qa_scan = QAScan(sync_service.path.with_name("qa_scan.sqlite3"), settings,
                     lambda stories, scope: match_qa_commits(stories, scope, catalog=catalog, settings=settings))

    @asynccontextmanager
    async def lifespan(_app):
        stop = Event()
        from manager.worker import run_once

        def scan_loop():
            while not stop.is_set():
                try:
                    qa_scan.run_due()
                except Exception:
                    logging.getLogger(__name__).error("Scheduled QA scan could not complete")
                stop.wait(15)

        def direct_publish_loop():
            while not stop.is_set():
                try:
                    if run_once(store, settings, direct_only=True) is not None:
                        continue
                except Exception:
                    logging.getLogger(__name__).error("Direct TmsClient publication worker could not complete a task")
                stop.wait(3)

        def retry_loop():
            while not stop.wait(2):
                try:
                    workflow_jobs.retry_due(run_workflow_job)
                except Exception:
                    logging.getLogger(__name__).exception('Could not resume queued QA workflows')

        workers = [
            Thread(target=retry_loop, name='qa-workflow-retries', daemon=True),
            Thread(target=scan_loop, name="qa-scan", daemon=True),
            Thread(target=direct_publish_loop, name="tms-direct-publish", daemon=True),
        ]
        for worker in workers:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            for worker in workers:
                await run_in_threadpool(worker.join, 2)

    app = FastAPI(title="AI QA Manager", version="0.1", lifespan=lifespan)
    workflow_models_path = sync_service.path.with_name("workflow_models.json")
    enterprise = EnterpriseLogin(settings, sync_service.path.with_name("workbench_access.sqlite3"))
    if not settings.MANAGER_ALLOW_LOCAL_TOKEN and not enterprise.ready:
        raise RuntimeError("飞书企业登录配置不完整")
    sync_service.operator_audit = enterprise.audit
    app.state.requirement_sync = sync_service
    from manager.project_schedule import ProjectSchedule, ScheduleRequest
    project_schedule = ProjectSchedule(sync_service.path.parent / 'project_schedule')
    app.state.project_schedule = project_schedule
    execution_slot_lock = Lock()
    publication_lock = Lock()
    execution_slots: dict[str, dict[str, int]] = {"app": {}, "ego": {}}
    credential_lock = Lock()

    def authorize(request: Request, minimum: str) -> str:
        authorization = request.headers.get("authorization", "")
        prefix = "Bearer "
        if authorization:
            if (settings.MANAGER_ALLOW_LOCAL_TOKEN and settings.MANAGER_API_TOKEN
                    and authorization.startswith(prefix) and hmac.compare_digest(
                        authorization[len(prefix):].encode(), settings.MANAGER_API_TOKEN.encode())):
                return "local-user"
            raise HTTPException(status_code=401, detail="访问令牌无效")
        member = enterprise.session(request.cookies.get(SESSION_COOKIE))
        if not member:
            raise HTTPException(status_code=401, detail="请登录工作台")
        if ROLE_LEVEL[member["role"]] < ROLE_LEVEL[minimum]:
            raise HTTPException(status_code=403, detail="当前角色无权执行此操作")
        if request.method not in {"GET", "HEAD"} and (
            request.headers.get("origin") != enterprise.origin
            or request.headers.get("x-workbench-request") != "1"
        ):
            raise HTTPException(status_code=403, detail="请求来源无效")
        return "feishu:" + member["open_id"]

    def auth(request: Request) -> str:
        return authorize(request, "viewer")

    def qa_auth(request: Request) -> str:
        return authorize(request, "qa")

    def admin_auth(request: Request) -> str:
        return authorize(request, "admin")

    def provider_preferences():
        return WorkflowModels.load(workflow_models_path, settings)

    @app.get('/project-schedule.js')
    def project_schedule_script():
        return Response(Path(__file__).with_name('project_schedule_ui.js').read_text(encoding='utf-8'),
                        media_type='application/javascript')

    @app.post('/v1/project-schedule/preview')
    def preview_project_schedule(body: ScheduleRequest, actor: str = Depends(qa_auth)):
        try:
            result = project_schedule.preview(body, actor)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        enterprise.audit(actor, 'project_schedule.preview', 'completed', {'plan_id': result['id']})
        return result

    @app.post('/v1/project-schedule/{plan_id}/apply')
    def apply_project_schedule(plan_id: str, accept_linked: bool = False, actor: str = Depends(qa_auth)):
        try:
            result = project_schedule.apply(plan_id, actor, accept_linked)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        enterprise.audit(actor, 'project_schedule.apply', result['state'], {'plan_id': plan_id})
        return result

    def is_safe_magpie_url(value):
        from runtimes.qoder_proxy_backend import magpie_base_url
        try:
            magpie_base_url(value)
            return True
        except (ValueError, RuntimeError):
            return False

    def provider_ready(provider):
        return {
            "openai": bool(settings.OPENAI_API_KEY),
            "deepseek": bool(settings.DEEPSEEK_API_KEY),
            "qoder_proxy": bool(settings.QODER_PROXY_API_BASE),
            "magpie": bool(settings.MAGPIE_API_KEY and settings.MAGPIE_API_BASE),
        }[provider]

    @app.get("/v1/config/test-data")
    def list_test_data(actor: str = Depends(admin_auth)):
        return {"profiles": data_profiles.list(), "adapter_ready": bool(settings.QA_TEST_DATA_COMMAND)}

    @app.put("/v1/config/test-data")
    def save_test_data(body: TestDataProfile, actor: str = Depends(admin_auth)):
        data_profiles.save(body)
        enterprise.audit(actor, "test_data.save", "completed",
                         {"story_id": body.story_id, "case_id": body.case_id, "target": body.target})
        return {"saved": True}

    @app.delete("/v1/config/test-data/{story_id}/{target}")
    def delete_test_data(story_id: int, target: Literal["app", "ego"],
                         case_id: int | None = Query(None, gt=0), actor: str = Depends(admin_auth)):
        if not data_profiles.delete(story_id, case_id, target):
            raise HTTPException(status_code=404, detail="测试数据配置已不存在")
        enterprise.audit(actor, "test_data.delete", "completed",
                         {"story_id": story_id, "case_id": case_id, "target": target})
        return {"deleted": True}

    @app.get("/v1/config/workflow-models", response_model_exclude_defaults=True)
    def get_workflow_models(actor: str = Depends(auth)):
        body = provider_preferences()
        return body.model_dump(exclude=None if body.magpie_models else {'magpie_models'})

    @app.put("/v1/config/workflow-models", response_model_exclude_defaults=True)
    def update_workflow_models(body: WorkflowModels, actor: str = Depends(admin_auth)):
        if any(getattr(body, name) == "magpie" and name not in body.magpie_models
               for name in ("generate", "review", "app", "ego")):
            raise HTTPException(status_code=422, detail="请选择各流程的 Magpie 模型")
        body.save(workflow_models_path)
        return body.model_dump(exclude=None if body.magpie_models else {'magpie_models'})

    @app.get("/v1/config/magpie/models")
    def list_magpie_models(actor: str = Depends(admin_auth)):
        from runtimes.qoder_proxy_backend import magpie_models
        try:
            return {"models": [model.model_id for model in magpie_models(settings)]}
        except Exception:
            raise HTTPException(status_code=502, detail="无法读取 Magpie 模型，请检查网关地址、Key 和服务状态") from None

    @app.get("/auth/session")
    def login_status(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"feishu_enabled": enterprise.ready, "local_token_enabled": settings.MANAGER_ALLOW_LOCAL_TOKEN,
                "member": enterprise.session(request.cookies.get(SESSION_COOKIE))}

    @app.get("/auth/feishu")
    def feishu_login():
        if not enterprise.ready:
            raise HTTPException(status_code=503, detail="飞书企业登录尚未配置")
        state, url = enterprise.begin()
        response = RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store"})
        response.set_cookie(STATE_COOKIE, state, max_age=300, httponly=True, samesite="lax", secure=enterprise.secure)
        return response

    @app.get("/auth/feishu/callback")
    def feishu_callback(request: Request, code: str = "", state: str = ""):
        browser_state = request.cookies.get(STATE_COOKIE, "")
        if (not enterprise.ready or not code or len(code) > 2048 or not state or len(state) > 128 or
                not hmac.compare_digest(state.encode(), browser_state.encode()) or not enterprise.consume_state(state)):
            raise HTTPException(status_code=400, detail="飞书登录未完成，请从工作台重新登录")
        try:
            token = enterprise.issue(enterprise.fetch_identity(code))
        except PermissionError:
            raise HTTPException(status_code=403, detail="此飞书账号不属于已配置企业") from None
        except Exception:
            raise HTTPException(status_code=502, detail="飞书身份校验失败，请检查应用授权与回调地址") from None
        enterprise.logout(request.cookies.get(SESSION_COOKIE))
        response = RedirectResponse("/#workspace", status_code=303, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        })
        response.delete_cookie(STATE_COOKIE)
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                            samesite="lax", secure=enterprise.secure)
        return response

    @app.post("/auth/logout")
    def logout(request: Request, actor: str = Depends(auth)):
        enterprise.logout(request.cookies.get(SESSION_COOKIE))
        response = PlainTextResponse("已退出")
        response.delete_cookie(SESSION_COOKIE, secure=enterprise.secure, httponly=True)
        return response

    @app.get("/v1/access/members")
    def list_members(actor: str = Depends(admin_auth)):
        return {"members": enterprise.members()}

    @app.put("/v1/access/members/{open_id}")
    def assign_role(open_id: str, role: Literal["viewer", "qa", "admin"], actor: str = Depends(admin_auth)):
        if "feishu:" + open_id == actor:
            raise HTTPException(status_code=409, detail="请由其他管理员修改你的角色")
        if not enterprise.set_role(open_id, role):
            raise HTTPException(status_code=409, detail="该成员未登录或属于预设管理员")
        enterprise.audit(actor, "access.role", "completed", {"open_id": open_id, "role": role})
        return {"role": role}

    @app.get("/v1/access/audit")
    def operator_audit(actor: str = Depends(admin_auth)):
        names = {"feishu:" + member["open_id"]: member["name"] for member in enterprise.members()}
        events = enterprise.recent_audit() + store.recent_tms_publications()
        for event in events:
            event["name"] = names.get(event["actor"], event["actor"])
        return {"events": sorted(events, key=lambda event: event["timestamp"], reverse=True)[:100]}

    def task_or_404(task_id: str) -> dict:
        try:
            return store.get(task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        page = Path(__file__).with_name("index.html").read_text(encoding="utf-8")
        loopback_hosts = {"127.0.0.1", "::1"}
        defaults = {}
        if (request.client and request.client.host in loopback_hosts
                and request.url.hostname in loopback_hosts | {"localhost"}):
            saved = sync_service.defaults()
            defaults = {key: saved[key] for key in ("document_url", "iteration_id", "iteration_name") if key in saved}
        page = page.replace("<!--SYNC_DEFAULTS-->", json.dumps(defaults).replace("<", "\\u003c"), 1)
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    @app.get("/v1/health")
    def health(actor: str = Depends(auth)):
        providers = provider_preferences()
        runtime_ready = provider_ready(providers.generate)
        return {"database": "ready", "feishu_config_ready": bool(settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET),
                "runtime_config_ready": runtime_ready, "code_root_ready": Path(settings.CODE_ROOT).is_dir(),
                "platform_config_ready": bool(settings.TMS_TOKEN) if settings.PLATFORM_BACKEND == "tms" else None,
                "tms_token_configured": bool(settings.TMS_TOKEN),
                "model_keys_configured": {
                    "OpenAI": bool(settings.OPENAI_API_KEY),
                    "DeepSeek": bool(settings.DEEPSEEK_API_KEY),
                    "Qoder 反代": bool(settings.QODER_PROXY_API_KEY),
                    "Magpie": bool(settings.MAGPIE_API_KEY),
                },
                "magpie_base_url": settings.MAGPIE_API_BASE if is_safe_magpie_url(settings.MAGPIE_API_BASE) else "",
                "review_model_ready": settings.REVIEW_EXTERNAL_ALLOWED and provider_ready(providers.review),
                "review_external_allowed": settings.REVIEW_EXTERNAL_ALLOWED,
                "workflow_models": providers.model_dump(),
                "collaborative_review_ready": bool(settings.REVIEW_EXTERNAL_ALLOWED and
                                                   settings.OPENAI_API_KEY and settings.DEEPSEEK_API_KEY)}

    @app.get("/v1/manual-execution/iterations/{iteration_id}/stories")
    def execution_stories(iteration_id: int, actor: str = Depends(qa_auth)):
        if iteration_id <= 0:
            raise HTTPException(status_code=422, detail="请选择用例平台迭代")
        try:
            return {"stories": [{"id": row["story_id"], "name": row["story_name"]}
                                for row in iteration_stories(settings, iteration_id)]}
        except Exception:
            raise HTTPException(status_code=502, detail="读取用例平台需求失败，请检查平台连接") from None

    def scan_iteration_id(iteration_id: int) -> int:
        if iteration_id <= 0:
            raise HTTPException(status_code=422, detail="请选择用例平台迭代")
        return iteration_id

    @app.get("/v1/qa-scan/{iteration_id}")
    def qa_scan_status(iteration_id: int = Depends(scan_iteration_id), actor: str = Depends(qa_auth)):
        return qa_scan.status(iteration_id)

    @app.put("/v1/qa-scan/{iteration_id}/schedule")
    def configure_qa_scan(body: QAScanSchedule, iteration_id: int = Depends(scan_iteration_id),
                          actor: str = Depends(admin_auth)):
        return qa_scan.schedule(iteration_id, body.start_date,
                                body.review_scope.model_dump() if body.review_scope else None)

    @app.post("/v1/qa-scan/{iteration_id}/scan")
    def scan_qa_nodes(review_scope: QAReviewScope | None = None, iteration_id: int = Depends(scan_iteration_id),
                      actor: str = Depends(qa_auth)):
        qa_scan.scan(iteration_id, review_scope=review_scope.model_dump() if review_scope else None)
        return qa_scan.status(iteration_id)

    @app.get("/v1/manual-execution/{target}/stories/{story_id}/cases")
    def execution_cases(target: Literal["app", "ego"], story_id: int, actor: str = Depends(qa_auth)):
        from manager.qa_pipeline import read_planned_cases

        if story_id <= 0:
            raise HTTPException(status_code=422, detail="请选择需求")
        try:
            cases = read_planned_cases(settings, story_id)
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc) == "cases_missing":
                return {"cases": []}
            raise HTTPException(status_code=502, detail="读取平台用例或执行计划失败，请检查平台连接") from None
        rows = []
        for case in cases:
            platform = case_execution_platform(case)
            if platform in (None, target):
                rows.append({"id": case["id"], "name": case["case_name"], "tagged": platform is not None,
                             "plans": case["execution_plans"]})
        return {"cases": sorted(rows, key=lambda row: ("TEST_SMOKE" not in row["plans"], not row["tagged"]))}

    @app.get("/v1/test-knowledge")
    def list_knowledge(kind: Literal["case", "defect", "rule"] | None = None,
                       page: int = Query(1, ge=1, le=100000), actor: str = Depends(qa_auth)):
        return {**knowledge.page(kind, page), "defects": [
            {"id": item["id"], "title": item["title"]} for item in knowledge.recent("defect", limit=200)
        ]}

    @app.get('/v1/review-status/{story_id}')
    def review_status(story_id: int, repository: str | None = None, actor: str = Depends(qa_auth)):
        from manager.review_threads import ReviewThreads
        if story_id <= 0:
            raise HTTPException(status_code=422, detail='请提供有效需求 ID')
        discussions = ReviewThreads().statuses(settings.FEISHU_APP_ID, story_id, repository)
        return {'story_id': story_id, 'discussions': discussions,
                'note': '无需修改是处理决定，非代码已修复；本接口不重新拉取代码或核验部署。'}

    @app.post("/v1/test-knowledge", status_code=201)
    def add_knowledge(body: KnowledgeEntry, actor: str = Depends(qa_auth)):
        if not body.title.strip() or not body.content.strip():
            raise HTTPException(status_code=422, detail="请填写标题和内容")
        knowledge.add(body.kind, body.title.strip(), body.content.strip(), body.source.strip())
        return {"saved": True}

    @app.post("/v1/test-knowledge/import-tms/{iteration_id}")
    def import_tms_knowledge(iteration_id: int = Depends(scan_iteration_id), actor: str = Depends(qa_auth)):
        from manager.qa_pipeline import read_cases

        try:
            stories = iteration_stories(settings, iteration_id)
        except Exception:
            raise HTTPException(status_code=502, detail="读取用例平台迭代失败") from None
        if len(stories) > 60:
            raise HTTPException(status_code=422, detail="迭代超过 60 项需求，请缩小导入范围")
        imported = skipped = 0
        for story in stories:
            try:
                cases = read_cases(settings, story["story_id"])
            except ValueError as exc:
                if str(exc) == "cases_missing":
                    continue
                skipped += 1
                continue
            except Exception:
                skipped += 1
                continue
            for item in cases:
                knowledge.add("case", item["case_name"][:250],
                              json.dumps(item, ensure_ascii=False)[:4000],
                              f"用例平台需求 {story['story_id']} / 用例 {item['id']}")
                imported += 1
        return {"imported": imported, "unreadable_stories": skipped}

    @app.get("/v1/test-knowledge/defects/{defect_id}/regression")
    def defect_regressions(defect_id: int, actor: str = Depends(qa_auth)):
        if not knowledge.get_defect(defect_id):
            raise HTTPException(status_code=404, detail="未找到缺陷")
        return {"runs": knowledge.regression_history(defect_id)}

    def make_execution_runner(target, payload, body, preferences, slot, resume_space=None):
        from manager.app_executor import execute
        from manager.qa_pipeline import run_ego

        execution_settings = preferences.for_workflow(settings, target)
        if target == "app":
            payload.update(udid=body.udid.strip(), package=body.package.strip(), system_port=8200 + slot)
            return lambda request, directory: execute(request, directory, execution_settings)
        payload["url"] = settings.TEST_WEB_URL
        command = [sys.executable, "-m", "manager.ego_executor", "--provider", preferences.ego]
        if preferences.ego == "magpie":
            command.extend(["--model", execution_settings.default_model_id("magpie")])
        if resume_space is not None:
            command.extend(["--resume-space", str(resume_space)])
        return lambda request, directory: run_ego(command, request, directory)

    class ExecutionBusy(HTTPException):
        pass

    def reserve_execution(target, resource):
        active = execution_slots[target]
        with execution_slot_lock:
            if resource in active:
                label = "该模拟器" if target == "app" else "该需求"
                raise ExecutionBusy(status_code=409, detail=f"{label}正在执行用例，请等待当前用例结束")
            slot = next((index for index in range(3) if index not in active.values()), None)
            if slot is None:
                raise ExecutionBusy(status_code=409, detail="当前执行端已有 3 个任务运行，请稍后重试")
            active[resource] = slot
        return slot

    workflow_jobs = WorkflowJobs(catalog.path.with_name('fixed_qa_workflow.sqlite3'))

    def run_fixed_workflow(line_key, body, actor, **options):
        from manager.qa_pipeline import cycle

        if not any(line['key'] == line_key for line in catalog.list()):
            raise HTTPException(status_code=404, detail='业务线不存在')
        path = catalog.path.with_name('qa_pipeline_config.json')
        configured = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        # Environment and recipient settings persist; workflow stages are fixed in code.
        config = {**configured, 'line': line_key, 'stories': [body.story_id]}
        for target, commits in (('browser', body.deployed_commits), ('app', body.app_deployed_commits)):
            config[target] = {**configured.get(target, {})}
            if commits:
                config[target]['deployed_commits'] = commits
        config['defects'] = {**configured.get('defects', {})}
        if body.assignee_id.strip():
            config['defects']['assignee_id'] = body.assignee_id.strip()
        resource = (config['app'].get('udid') or 'emulator-5554').casefold()
        reserve_execution('app', resource)
        try:
            reserve_execution('ego', str(body.story_id))
        except Exception:
            with execution_slot_lock:
                del execution_slots['app'][resource]
            raise
        try:
            enterprise.audit(actor, 'qa.workflow', 'started', {'story_id': body.story_id})
            with sqlite3.connect(path.with_name('fixed_qa_workflow.sqlite3')) as connection:
                connection.execute('create table if not exists runs(id text primary key,status text not null)')
                results = cycle(config, settings, catalog, connection, workflow_preferences=provider_preferences(),
                                knowledge=knowledge, **options)
                connection.execute('''create table if not exists evidence_access (
                    actor text, story_id integer, run_id text, primary key(actor, story_id, run_id))''')
                connection.executemany('insert or ignore into evidence_access values (?, ?, ?)',
                    [(actor, body.story_id, result['run_id']) for result in results if result.get('run_id')])
            status = results[0].get('status', 'blocked') if results else 'blocked'
            enterprise.audit(actor, 'qa.workflow', status, {'story_id': body.story_id})
            return {'results': results}
        finally:
            with execution_slot_lock:
                del execution_slots['app'][resource]
                del execution_slots['ego'][str(body.story_id)]

    @app.post('/v1/business-lines/{line_key}/qa-workflow')
    def fixed_qa_workflow(line_key: str, body: FixedWorkflowRequest, actor: str = Depends(qa_auth)):
        return run_fixed_workflow(line_key, body, actor)

    def run_workflow_job(job, payload):
        body = FixedWorkflowRequest.model_validate(job['request'])
        try:
            workflow_jobs.update(job, 'running', 'review_input', {})
            response = run_fixed_workflow(job['line'], body, job['actor'], pinned_run_id=job['artifact_run_id'],
                progress=lambda stage, result: workflow_jobs.update(job, 'running', stage, result),
                confirmed=payload.get('confirmed_case_ids', []))
            result = next((row for row in response['results'] if row.get('story_id') == body.story_id), {})
        except HTTPException as exc:
            reason = 'execution_resource_busy' if isinstance(exc, ExecutionBusy) else str(exc.detail)
            result = {'status': 'blocked', 'reason': reason}
        workflow_jobs.finish(job, result or {'reason': 'workflow_result_missing'},
                             automatic=job['state'] == 'retrying', confirmed=bool(payload.get('confirmed_case_ids')))

    def public_workflow_job(job):
        if not job:
            return None
        return {key: job[key] for key in ('id', 'line', 'story_id', 'state', 'stage', 'result')}

    @app.post('/v1/business-lines/{line_key}/qa-workflow/runs', status_code=202)
    def start_fixed_workflow(line_key: str, body: FixedWorkflowRequest, actor: str = Depends(qa_auth)):
        if not any(line['key'] == line_key for line in catalog.list()):
            raise HTTPException(status_code=404, detail='业务线不存在')
        job = workflow_jobs.submit(actor, line_key, body.story_id, body.model_dump(), run_workflow_job)
        if not job:
            raise HTTPException(status_code=409, detail='正在启动验收，请稍后查看进度')
        return {'run': public_workflow_job(job)}

    @app.get('/v1/business-lines/{line_key}/qa-workflow/runs/latest')
    def latest_fixed_workflow(line_key: str, story_id: int = Query(gt=0, lt=2**63), actor: str = Depends(qa_auth)):
        return {'run': public_workflow_job(workflow_jobs.get(actor, line_key, story_id=story_id))}

    @app.get('/v1/business-lines/{line_key}/qa-workflow/runs/{job_id}')
    def get_fixed_workflow(line_key: str, job_id: str, actor: str = Depends(qa_auth)):
        job = workflow_jobs.get(actor, line_key, job_id=job_id)
        if not job:
            raise HTTPException(status_code=404, detail='未找到验收运行')
        return {'run': public_workflow_job(job)}

    @app.post('/v1/business-lines/{line_key}/qa-workflow/runs/{job_id}/resume', status_code=202)
    def resume_fixed_workflow(line_key: str, job_id: str, body: WorkflowResumeRequest, actor: str = Depends(qa_auth)):
        job = workflow_jobs.get(actor, line_key, job_id=job_id)
        if not job:
            raise HTTPException(status_code=404, detail='未找到验收运行')
        allowed = {row['id'] for row in job['result'].get('case_details', [])
                   if row['reason'] == 'execution_interrupted_check_required'}
        if not set(body.confirmed_case_ids) <= allowed:
            raise HTTPException(status_code=422, detail='只能确认本次运行中状态待核对的用例')
        if job['result'].get('reason') == 'workflow_inputs_changed':
            raise HTTPException(status_code=409, detail='运行输入已变化，请发起新一轮验收')
        return {'run': public_workflow_job(workflow_jobs.submit(actor, line_key, job['story_id'], body.model_dump(),
                                                              run_workflow_job, job_id=job_id))}

    @app.get('/v1/qa-workflow/{story_id}/{run_id}/cases/{case_id}/screenshots/{index}')
    def fixed_workflow_screenshot(story_id: int, run_id: str, case_id: int, index: int,
                                  actor: str = Depends(qa_auth)):
        from manager.qa_pipeline import workflow_result_directory

        missing = HTTPException(status_code=404, detail='未找到该用例截图')
        database = catalog.path.with_name('fixed_qa_workflow.sqlite3')
        if (not 0 < story_id < 2**63 or case_id <= 0 or index < 0 or not re.fullmatch('[0-9a-f]{64}', run_id)
                or not database.is_file()):
            raise missing
        with sqlite3.connect(database) as connection:
            if not connection.execute("select 1 from sqlite_master where name='evidence_access'").fetchone():
                raise missing
            if not connection.execute('select 1 from evidence_access where actor=? and story_id=? and run_id=?',
                                      (actor, story_id, run_id)).fetchone():
                raise missing
            progress = None
            if connection.execute("select 1 from sqlite_master where name='workflow_jobs'").fetchone():
                progress = connection.execute('''select result from workflow_jobs where actor=? and story_id=?
                    and artifact_run_id=? order by rowid desc limit 1''', (actor, story_id, run_id)).fetchone()
        run_path = workflow_result_directory(story_id, run_id)
        try:
            folder = run_path.resolve()
            if folder != run_path.parent.parent.resolve() / str(story_id) / run_id:
                raise missing
            result = json.loads(progress[0]) if progress else {}
            if 'case_details' not in result:
                result = json.loads((folder / 'result.json').read_text(encoding='utf-8'))
            case = next(row for row in result['case_details'] if row['id'] == case_id)
            base = folder / 'app' if case['target'] == 'app' else folder
            directory = base / f'case-{case_id}'
            screenshot = (base / case['screenshots'][index]).resolve()
            if not screenshot.is_relative_to(directory) or not screenshot.is_file():
                raise missing
            with screenshot.open('rb') as image:
                signature = image.read(8)
        except (OSError, ValueError, TypeError, KeyError, IndexError, StopIteration, RuntimeError):
            raise missing from None
        if signature == b'\x89PNG\r\n\x1a\n':
            media_type = 'image/png'
        elif signature.startswith(b'\xff\xd8\xff'):
            media_type = 'image/jpeg'
        else:
            raise missing
        return FileResponse(screenshot, media_type=media_type,
                            headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    @app.post("/v1/manual-execution/{target}")
    def manual_execution(target: Literal["app", "ego"], body: ManualExecutionRequest,
                         actor: str = Depends(qa_auth)):
        from manager.qa_pipeline import read_cases
        from manager.test_data_recovery import run_with_test_data
        from tools.tms_execution import execution_plan_membership
        from utils.artifacts import write_text_atomic

        if target == "app" and not (body.udid.strip() and body.package.strip()):
            raise HTTPException(status_code=422, detail="请填写模拟器设备 ID 和 App 包名")
        if body.defect_id:
            defect = knowledge.get_defect(body.defect_id)
            if not defect:
                raise HTTPException(status_code=404, detail="未找到关联缺陷")
            if defect.get('case_id') and (defect['case_id'] != body.case_id or defect['story_id'] != body.story_id
                                          or defect.get('executor') not in (None, '', target)):
                raise HTTPException(status_code=409, detail="请使用缺陷关联的原需求、用例及执行端回归")
        resume_space = None
        if body.resume_run_id:
            previous = load_execution_receipt(body.resume_run_id)
            waiting = any(row.get("status") == "blocked" and
                          (row.get("login_required") or row.get("actual") == "测试环境需要用户登录")
                          for row in previous.get("cases", []))
            if (target != "ego" or previous.get("executor") != target or not waiting
                    or previous.get("operator") != actor or previous["story_id"] != body.story_id
                    or previous["case_id"] != body.case_id or previous.get("defect_id") != body.defect_id):
                raise HTTPException(status_code=409, detail="只能继续本人尚在等待登录的同一个用例")
            browser_state = execution_receipt_path(body.resume_run_id).with_name("browser_state.json")
            try:
                resume_space = json.loads(browser_state.read_text(encoding="utf-8"))["space"]
                if type(resume_space) is not int or resume_space < 0:
                    raise ValueError("invalid browser space")
            except (OSError, ValueError, KeyError, TypeError):
                raise HTTPException(status_code=409, detail="找不到待登录的 Ego 标签页，请重新执行用例") from None
        preferences = provider_preferences()
        provider = getattr(preferences, target)
        resource = body.udid.strip().casefold() if target == "app" else str(body.story_id)
        slot = reserve_execution(target, resource)
        run_id = uuid4().hex
        audit_target = {"run_id": run_id, "story_id": body.story_id, "case_id": body.case_id,
                        "executor": target, "model_provider": provider}
        if body.defect_id:
            audit_target["defect_id"] = body.defect_id
        started = False
        outcome = "failed"
        try:
            try:
                cases = read_cases(settings, body.story_id)
            except Exception as exc:
                raise HTTPException(status_code=502, detail="读取平台用例失败，请核对需求 ID 和用例平台令牌") from exc
            case = next((case for case in cases if case["id"] == body.case_id), None)
            if case is None:
                raise HTTPException(status_code=404, detail="该需求下找不到指定的用例")
            if case_execution_platform(case) not in (None, target):
                raise HTTPException(status_code=422, detail="该用例不适用于当前执行端")
            try:
                membership = execution_plan_membership(settings, body.story_id)
            except Exception:
                raise HTTPException(status_code=502, detail="读取用例平台执行计划失败") from None
            if body.case_id not in membership:
                raise HTTPException(status_code=422, detail="该用例未纳入测试冒烟或 TEST 测试")
            enterprise.audit(actor, "test.execute", "started", audit_target)
            started = True
            if body.defect_id:
                knowledge.record(body.defect_id, actor, target, body.story_id, body.case_id, run_id, "running")
            folder = Path(__file__).resolve().parents[1] / "results" / "manual_execution" / run_id
            folder.mkdir(parents=True)
            payload = {"story_id": body.story_id, "cases": [case]}
            runner = make_execution_runner(target, payload, body, preferences, slot, resume_space)
            output = run_with_test_data(runner, payload, folder, settings, target=target, knowledge=knowledge,
                                        profiles=data_profiles)
            outcome = next((row.get("status", "failed") for row in output.get("cases", [])
                            if row.get("id") == body.case_id), output.get("status", "failed"))
            write_text_atomic(str(folder / "result.json"), json.dumps(
                {**output, "operator": actor, **audit_target, "case_snapshot": case, "plans": sorted(membership[body.case_id])}, ensure_ascii=False, indent=2))
            return {**output, "run_id": run_id, "case_name": case["case_name"], "result_folder": str(folder), "plans": sorted(membership[body.case_id])}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=502, detail="执行中断，请检查本机执行环境和模型配置") from exc
        finally:
            try:
                if started:
                    enterprise.audit(actor, "test.execute", outcome, audit_target)
                    if body.defect_id:
                        knowledge.record(body.defect_id, actor, target, body.story_id, body.case_id, run_id, outcome)
            finally:
                with execution_slot_lock:
                    del execution_slots[target][resource]

    @app.post("/v1/business-lines/{line_key}/exploratory-tests")
    def run_exploratory_tests(line_key: str, body: ExploratoryRequest, actor: str = Depends(qa_auth)):
        from manager.exploratory import EXPLORATORY_ROOT, observed_results, plan_exploration
        from utils.artifacts import write_text_atomic

        if not settings.REVIEW_EXTERNAL_ALLOWED:
            raise HTTPException(status_code=403, detail="请先授权 Review 模型处理私有需求和代码")
        target = body.target
        if target == "ego":
            from manager.ego_executor import https_origin
            if not https_origin(settings.TEST_WEB_URL):
                raise HTTPException(status_code=422, detail="请在本机配置已授权的 HTTPS TEST_WEB_URL")
        if target == "app" and not (body.udid.strip() and body.package.strip()):
            raise HTTPException(status_code=422, detail="请在模拟器执行区填写设备 ID 和 TEST App 包名")
        prefs = provider_preferences()
        if not provider_ready(prefs.review) or not provider_ready(getattr(prefs, target)):
            raise HTTPException(status_code=409, detail="请配置 Review 和所选执行端的模型")
        resource = (body.udid.strip().casefold() if target == "app"
                    else f"exploration:{line_key}:{body.repository}:{body.requirement_title}")
        slot = reserve_execution(target, resource)
        run_id = uuid4().hex
        audit = {"run_id": run_id, "executor": target, "repository": body.repository}
        try:
            enterprise.audit(actor, "test.explore", "started", audit)
            try:
                plan = plan_exploration(prefs.for_workflow(settings, "review"), catalog, line_key, body, knowledge)
            except Exception:
                raise HTTPException(status_code=502, detail="无法分析影响范围，请检查需求、提交和 Review 模型") from None
            folder = EXPLORATORY_ROOT / run_id
            folder.mkdir(parents=True)
            write_text_atomic(str(folder / "plan.json"), json.dumps(plan, ensure_ascii=False, indent=2))
            output = {}
            if plan["cases"]:
                payload = {"cases": plan["cases"], "exploratory": True}
                runner = make_execution_runner(target, payload, body, prefs, slot)
                try:
                    output = runner(payload, folder)
                except (OSError, ValueError, subprocess.SubprocessError):
                    output = {"reason": "执行中断，请检查 TEST 环境"}
                if target == "ego" and not output.get("cases"):
                    try:
                        checkpoint = json.loads((folder / "ego_result.json").read_text(encoding="utf-8"))
                        if isinstance(checkpoint, dict) and isinstance(checkpoint.get("cases"), list):
                            output["cases"] = checkpoint["cases"]
                    except (OSError, ValueError):
                        pass
            results = observed_results(plan["cases"], output, folder)
            result = {**plan, "cases": results, "run_id": run_id, "target": target, "actor": actor,
                      "result_folder": str(folder), "execution_reason": output.get("reason")}
            write_text_atomic(str(folder / "result.json"), json.dumps(result, ensure_ascii=False, indent=2))
            enterprise.audit(actor, "test.explore", "completed", audit)
            return result
        except (HTTPException, OSError):
            enterprise.audit(actor, "test.explore", "failed", audit)
            raise
        finally:
            with execution_slot_lock:
                del execution_slots[target][resource]

    def execution_receipt_path(run_id):
        if not re.fullmatch("[0-9a-f]{32}", run_id):
            raise HTTPException(status_code=404, detail="未找到验证结果")
        return Path(__file__).resolve().parents[1] / "results" / "manual_execution" / run_id / "result.json"

    def load_execution_receipt(run_id):
        receipt = execution_receipt_path(run_id)
        if not receipt.is_file():
            raise HTTPException(status_code=404, detail="未找到验证结果")
        try:
            result = json.loads(receipt.read_text(encoding="utf-8"))
            if result.get("run_id") == run_id and result.get("story_id") and result.get("case_id"):
                return result
        except (OSError, ValueError):
            pass
        raise HTTPException(status_code=422, detail="验证结果不可读")

    @app.post("/v1/manual-execution/runs/{run_id}/publish")
    def publish_execution(run_id: str, actor: str = Depends(qa_auth), body: PublishExecutionRequest | None = None):
        from manager.qa_pipeline import read_cases
        from tools.tms_execution import TmsExecutionPublisher

        run = load_execution_receipt(run_id)
        row = next((row for row in run.get("cases", [])
                    if row.get("id") == run["case_id"] and row.get("status") == "passed"), None)
        if row is None or not row.get("screenshots"):
            raise HTTPException(status_code=422, detail="回写需要通过结果和截图")
        if not run.get("case_snapshot"):
            raise HTTPException(status_code=409, detail="旧执行记录缺少用例快照，请重新验证")
        try:
            with publication_lock:
                current = next((case for case in read_cases(settings, run["story_id"])
                                if case["id"] == run["case_id"]), None)
                if current != run["case_snapshot"]:
                    raise HTTPException(status_code=409, detail="平台用例已更新，请重新验证")
                folder = Path(__file__).resolve().parents[1] / "results" / "manual_execution" / run_id
                receipts = TmsExecutionPublisher(settings).publish(run["story_id"], [row], folder,
                    **({'plan_types': body.plan_types} if body is not None else {}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=502, detail="用例平台回写未确认，请检查令牌、计划和截图后重试") from None
        enterprise.audit(actor, "test.publish", "completed", {"run_id": run_id, "story_id": run["story_id"]})
        return {"receipts": receipts}

    def failed_execution(run_id):
        run = load_execution_receipt(run_id)
        row = next((item for item in run.get("cases", [])
                    if item.get("id") == run["case_id"] and item.get("status") == "failed"), None)
        if (not row or row.get("test_data_missing") or not isinstance(row.get("actual"), str)
                or not row["actual"].strip()):
            raise HTTPException(status_code=422, detail="只有已观察到实际异常的失败用例可以提缺陷")
        if not run.get("case_snapshot"):
            raise HTTPException(status_code=409, detail="旧执行记录缺少用例快照，请重新验证")
        return run, row

    @app.get("/v1/manual-execution/runs/{run_id}/tms-defect")
    def preview_tms_defect(run_id: str, actor: str = Depends(qa_auth)):
        run, row = failed_execution(run_id)
        case = run["case_snapshot"]
        return {
            "name": (("【App】" if run.get("executor") == "app" else "【Web】") + case["case_name"])[:200],
            "description": "\n\n".join([
                f"测试环境：TEST\n用例平台需求 ID：{run['story_id']}\n平台用例 ID：{run['case_id']}",
                "前置条件\n" + case.get("precondition_name", ""),
                "复现步骤\n" + case.get("action_name", ""),
                "预期结果\n" + case.get("expected_name", ""),
                "实际结果\n" + row["actual"],
            ])[:10000],
            "screenshots": row.get("screenshots", []),
        }

    @app.get("/v1/manual-execution/runs/{run_id}/tms-defect/assignees")
    def search_defect_assignees(run_id: str, keyword: str = Query(min_length=1, max_length=128),
                                actor: str = Depends(qa_auth)):
        from tools.tms_execution import TmsExecutionPublisher

        failed_execution(run_id)
        if not keyword.strip():
            return {"users": []}
        try:
            return {"users": TmsExecutionPublisher(settings).search_assignees(keyword.strip())}
        except Exception:
            raise HTTPException(status_code=502, detail="无法从用例平台查询指派人") from None

    @app.post("/v1/manual-execution/runs/{run_id}/tms-defect")
    def submit_tms_defect(run_id: str, body: TmsDefectRequest, actor: str = Depends(qa_auth)):
        from manager.qa_pipeline import read_cases
        from tools.tms_execution import TmsExecutionPublisher

        run, row = failed_execution(run_id)
        folder = Path(__file__).resolve().parents[1] / "results" / "manual_execution" / run_id
        try:
            with publication_lock:
                if not (folder / "tms-defect.json").is_file() and not (folder / "tms-defect-pending").is_file():
                    current = next((case for case in read_cases(settings, run["story_id"])
                                    if case["id"] == run["case_id"]), None)
                    if current != run["case_snapshot"]:
                        raise HTTPException(status_code=409, detail="平台用例已更新，请重新验证")
                result = TmsExecutionPublisher(settings).report_defect(run, row, folder, body.model_dump())
                knowledge.remember_defect(run, result)
        except HTTPException:
            raise
        except Exception:
            detail = ("缺陷提交结果待确认。可再次查询同一结果，系统会避免重复提单。"
                      if (folder / "tms-defect-pending").exists()
                      else "用例平台提单未确认，请检查执行计划、截图及指派人配置。")
            raise HTTPException(status_code=502, detail=detail) from None
        enterprise.audit(actor, "test.defect.submit", "completed",
                         {"run_id": run_id, "story_id": run["story_id"], "bug_id": result["bug_id"]})
        return result

    @app.get("/v1/manual-execution/runs/{run_id}/notification")
    def preview_notification(run_id: str, actor: str = Depends(qa_auth)):
        from manager.qa_code_watch import read_story
        from manager.result_notification import testing_recipients

        run = load_execution_receipt(run_id)
        try:
            story = read_story(settings, run["story_id"])
        except Exception:
            raise HTTPException(status_code=502, detail="无法读取用例平台测试负责人") from None
        return {"story_name": story.get("story_name"), "testing": [row["name"] for row in testing_recipients(story)]}

    @app.post("/v1/manual-execution/runs/{run_id}/notification")
    def notify_execution(run_id: str, actor: str = Depends(qa_auth)):
        from manager.qa_code_watch import read_story
        from manager.result_notification import send_result, testing_recipients

        run = load_execution_receipt(run_id)
        try:
            story = read_story(settings, run["story_id"])
        except Exception:
            raise HTTPException(status_code=502, detail="无法读取用例平台测试负责人") from None
        testing = testing_recipients(story)
        if not testing:
            raise HTTPException(status_code=422, detail="用例平台未配置可接收飞书通知的测试负责人")
        try:
            results = send_result(settings, run, story, [row["email"] for row in testing])
        except Exception:
            raise HTTPException(status_code=502, detail="飞书机器人发送失败，请检查应用权限") from None
        sent = sum(row["sent"] for row in results)
        enterprise.audit(actor, "test.notify", "completed" if sent == len(results) else "failed",
                         {"run_id": run_id, "story_id": run["story_id"], "sent": sent, "total": len(results)})
        return {"sent": sent, "total": len(results)}

    @app.post("/v1/business-lines/{line_key}/automation-draft")
    def generate_automation(line_key: str, body: AutomationRequest, actor: str = Depends(qa_auth)):
        from manager.automation_draft import draft_tests
        try:
            prefs = provider_preferences()
            return draft_tests(prefs.for_workflow(settings, "review"), prefs.review, catalog, line_key, body)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except Exception:
            raise HTTPException(status_code=502, detail="无法生成脚本，请检查需求、对应提交及模型配置") from None

    @app.put("/v1/config/credentials/{provider}")
    async def update_credential(provider: str, request: Request, actor: str = Depends(admin_auth)):
        field = CREDENTIAL_FIELDS.get(provider)
        if field is None:
            raise HTTPException(status_code=404, detail="不支持此配置项")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=422, detail="请输入有效的令牌或密钥") from None
        if not isinstance(body, dict) or not isinstance(body.get("value"), str):
            raise HTTPException(status_code=422, detail="请输入有效的令牌或密钥")
        value = body["value"].strip()
        if provider == "magpie-url":
            from runtimes.qoder_proxy_backend import magpie_base_url
            try:
                value = magpie_base_url(value)
            except (ValueError, RuntimeError):
                raise HTTPException(status_code=422, detail="请输入本机 HTTP 或无凭据的 HTTPS 网关地址") from None

        def persist():
            with credential_lock:
                save_credential(Path(Settings.model_config["env_file"]), field, value)
                setattr(settings, field, value)

        try:
            await run_in_threadpool(persist)
        except CredentialError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (OSError, UnicodeError):
            raise HTTPException(status_code=500, detail="保存失败，请检查本机配置文件的写入权限") from None
        return {"configured": True}

    @app.post("/v1/tasks", status_code=201)
    def create_task(body: CreateTask, idempotency_key: str = Header(min_length=8, max_length=128),
                    actor: str = Depends(qa_auth)):
        fields = body.model_dump(exclude={"direct_publish"})
        target = None
        if body.tms_iteration_id is not None:
            try:
                target = resolve_tms_target(settings, body.tms_iteration_id, body.requirement_url)
            except ToolFailure as exc:
                status = {"INVALID_DOCUMENT": 422, "UNSUPPORTED_DOCUMENT": 422, "TMS_TARGET_CONFLICT": 409}
                raise HTTPException(status_code=status.get(exc.code, 502), detail=str(exc)) from None
            fields["project_id"] = str(target["directory_id"])
        try:
            providers = provider_preferences()
            task, created = store.create(fields,
                                         idempotency_key=idempotency_key, actor=actor,
                                         model_provider=getattr(providers, body.kind),
                                         model_id=providers.magpie_models.get(body.kind) if getattr(providers, body.kind) == "magpie" else None,
                                         direct_publish=body.direct_publish)
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        result = {"task": task, "created": created}
        if target is not None:
            result["tms_target"] = target
        return result

    @app.post("/v1/case-generation/iteration", status_code=201)
    def batch_generate(body: BatchGenerateRequest, actor: str = Depends(qa_auth)):
        try:
            ready, unmatched = plan_iteration_generation(settings, body.iteration_id, body.document_url.strip(),
                                                         include_assets=body.include_assets)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except ToolFailure as exc:
            if exc.code in {"INVALID_DOCUMENT", "UNSUPPORTED_DOCUMENT"}:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            raise HTTPException(status_code=502, detail="无法读取迭代文档，请检查飞书访问权限") from None
        except Exception:
            raise HTTPException(status_code=502, detail="读取飞书或用例平台失败，未创建批量任务") from None

        prefs = provider_preferences()
        tasks = []
        for match in ready:
            fields = {"project_id": str(match["directory_id"]), "requirement_url": match["source"],
                      "design_urls": [], "git_ref": body.git_ref, "code_path": body.code_path,
                      "kind": "generate", "platform_backend": "tms"}
            key = digest(["iteration-generation", body.iteration_id, actor, fields, match["sha256"]])
            try:
                task, created = store.create(
                    fields, idempotency_key=key, actor=actor, expected_source_sha256=match["sha256"],
                    model_provider=prefs.generate,
                    model_id=prefs.magpie_models.get("generate") if prefs.generate == "magpie" else None,
                    direct_publish=True,
                )
            except TaskConflict:
                unmatched.append({"title": match["title"], "reason": "任务已存在冲突"})
                continue
            tasks.append({"title": match["title"], "task_id": task["task_id"], "status": task["status"], "created": created})
        return {"tasks": tasks, "unmatched": unmatched}

    @app.get("/v1/business-lines")
    def list_business_lines(actor: str = Depends(auth)):
        return {"business_lines": catalog.list()}

    @app.get('/v1/requirement-sync/iterations')
    def sync_iterations(name: str = '', actor: str = Depends(auth)):
        from tools.tms_case_api import TmsClient
        tms=TmsClient(settings)
        try:
            return tms.request('POST','/iterations/search',body={'name':name})
        except Exception as exc:
            raise HTTPException(status_code=502,detail='读取用例平台迭代失败，请检查平台连接') from exc
        finally:tms.close()

    @app.get('/v1/requirement-sync/settings')
    def requirement_sync_settings(actor: str = Depends(auth)):
        return sync_service.defaults()

    @app.post('/v1/requirement-sync/jobs',status_code=202)
    def start_requirement_sync(body: RequirementSyncRequest, actor: str = Depends(qa_auth)):
        prefs = provider_preferences()
        try:return sync_service.start({**body.model_dump(), "operator": actor,
                                       "model_provider": prefs.generate,
                                       "model_id": prefs.magpie_models.get("generate") if prefs.generate == "magpie" else None})
        except ValueError as exc:raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.get('/v1/requirement-sync/jobs/{job_id}')
    def get_requirement_sync(job_id: str, actor: str = Depends(auth)):
        try:return sync_service.get(job_id)
        except KeyError as exc:raise HTTPException(status_code=404,detail='检查任务不存在') from exc

    @app.post('/v1/requirement-sync/latest')
    def latest_requirement_sync(body: RequirementSyncRequest, actor: str = Depends(auth)):
        return {'job':sync_service.latest(body.model_dump())}

    @app.get("/v1/business-lines/{line_key}/preflight")
    def preflight(line_key: str, repository: str, iteration: str = "latest",
                  actor: str = Depends(auth)):
        try:
            return run_preflight(line_key, repository, iteration, catalog=catalog, settings=settings)
        except (ValueError, ToolFailure) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=422, detail="无法读取仓库，请检查仓库地址、权限或本地路径") from exc

    @app.get("/v1/business-lines/{line_key}/iteration-review")
    def iteration_review(line_key: str, repository: str, iteration: str = "latest",
                         branch_iteration: str | None = None,
                         actor: str = Depends(auth)):
        try:
            return run_iteration_review(line_key, repository, iteration, branch_iteration,
                                        catalog=catalog, settings=settings)
        except (ValueError, ToolFailure) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=422, detail="迭代分支或提交读取失败，请检查仓库地址和 Git 读取权限") from exc

    @app.get("/v1/collaborative-review/demo")
    def collaborative_review_demo(actor: str = Depends(auth)):
        return demo_collaborative_review()

    @app.post("/v1/business-lines/{line_key}/evidence-chain")
    def evidence_chain(line_key: str, body: EvidenceChainRequest,
                       actor: str = Depends(auth)):
        try:
            return run_local_evidence_chain(
                line_key, body.repository, body.iteration, body.requirement_title,
                design_urls=body.design_urls, branch_iteration=body.branch_iteration,
                catalog=catalog, settings=settings,
            )
        except (ValueError, ToolFailure) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=422, detail="私有材料读取失败") from exc

    @app.post("/v1/business-lines/{line_key}/collaborative-review")
    def collaborative_review(line_key: str, body: CollaborativeReviewRequest,
                             actor: str = Depends(qa_auth)):
        try:
            prefs = provider_preferences()
            return run_live_collaborative_review(
                line_key, body.repository, body.iteration, body.requirement_title,
                body.models or [prefs.review], design_urls=body.design_urls,
                branch_iteration=body.branch_iteration, catalog=catalog, settings=prefs.for_workflow(settings, "review"),
                tms_iteration_id=body.tms_iteration_id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, ToolFailure) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=422, detail="私有材料读取失败") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="模型调用或结果校验失败；未生成报告") from exc

    @app.put("/v1/business-lines/{line_key}")
    def save_business_line(line_key: str, body: BusinessLineConfig, actor: str = Depends(admin_auth)):
        if body.key != line_key:
            raise HTTPException(status_code=422, detail="业务线标识不一致")
        try:
            kind, _ = _parse_document_reference(body.iteration_root_url)
        except ToolFailure as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if kind != "wiki":
            raise HTTPException(status_code=422, detail="迭代目录须为飞书 wiki 链接")
        return catalog.upsert_line(body.key, body.name, body.iteration_root_url)

    @app.put("/v1/business-lines/{line_key}/repositories/{repo_name}")
    def save_repository(line_key: str, repo_name: str, body: RepositoryConfig,
                        actor: str = Depends(admin_auth)):
        if body.name != repo_name:
            raise HTTPException(status_code=422, detail="仓库名称或地址无效")
        try:
            validate_git_url(body.git_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if body.local_path and not Path(body.local_path).is_absolute():
            raise HTTPException(status_code=422, detail="本地仓库路径须为绝对路径")
        try:
            return catalog.upsert_repository(
                line_key, body.name, body.git_url, body.local_path,
                review_notification=body.review_notification.model_dump() if body.review_notification else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="业务线不存在") from exc

    @app.post("/v1/watches", status_code=201)
    def create_watch(body: CreateTask, actor: str = Depends(admin_auth)):
        try:
            _parse_document_reference(body.requirement_url)
            for design in body.design_urls:
                _parse_document_reference(design)
            watch, created = store.create_watch(body.model_dump(exclude={"direct_publish"}))
        except ToolFailure as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"watch": watch, "created": created}

    @app.post("/v1/iteration-watches", status_code=201)
    def create_iteration_watch(body: CreateIterationWatch, actor: str = Depends(admin_auth)):
        try:
            kind, _ = _parse_document_reference(body.root_url)
            if kind != "wiki":
                raise ToolFailure("INVALID_ITERATION_ROOT", "迭代目录须为飞书 wiki 链接")
            for design in body.design_urls:
                _parse_document_reference(design)
            watch, created = store.create_iteration_watch(body.model_dump())
        except ToolFailure as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"watch": watch, "created": created}

    @app.get("/v1/iteration-watches")
    def list_iteration_watches(project_id: str, actor: str = Depends(auth)):
        return {"watches": store.list_iteration_watches(project_id)}

    @app.patch("/v1/iteration-watches/{watch_id}")
    def set_iteration_watch(watch_id: str, body: WatchState, actor: str = Depends(admin_auth)):
        try:
            return store.set_iteration_watch_active(watch_id, active=body.active,
                                                     expected_state_version=body.expected_state_version)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail="迭代监控不存在") from exc
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/iterations/discover")
    def discover(root_url: str, iteration: str = "latest", actor: str = Depends(auth)):
        try:
            return discover_iteration(root_url, iteration)
        except ToolFailure as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/v1/watches")
    def list_watches(project_id: str, actor: str = Depends(auth)):
        return {"watches": store.list_watches(project_id)}

    @app.patch("/v1/watches/{watch_id}")
    def set_watch(watch_id: str, body: WatchState, actor: str = Depends(admin_auth)):
        try:
            return store.set_watch_active(watch_id, active=body.active,
                                          expected_state_version=body.expected_state_version)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail="自动读取配置不存在") from exc
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/tasks")
    def list_tasks(project_id: str, actor: str = Depends(auth)):
        tasks = store.list(project_id)
        for task in tasks:
            task["approval"] = store.approval_for_task(task["task_id"])
        return {"tasks": tasks}

    @app.get("/v1/tasks/{task_id}")
    def get_task(task_id: str, actor: str = Depends(auth)):
        task = task_or_404(task_id)
        task["approval"] = store.approval_for_task(task_id)
        return task

    @app.post("/v1/approvals/{approval_id}/decision")
    def decide_approval(approval_id: str, body: ApprovalDecision, actor: str = Depends(qa_auth)):
        try:
            return store.decide(approval_id, decision=body.decision, revision=body.revision,
                                reviewer=actor, comment=body.comment)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail="审批不存在") from exc
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/v1/tasks/{task_id}/retry")
    def retry_task(task_id: str, body: RetryTask, actor: str = Depends(qa_auth)):
        task = task_or_404(task_id)
        if body.node_id is not None and body.node_id != task["current_node"]:
            raise HTTPException(status_code=409, detail="任务节点已变化；请刷新")
        try:
            return store.retry(task_id, expected_state_version=body.expected_state_version,
                               actor=actor, stale_after_seconds=settings.MANAGER_WORKER_TIMEOUT_SECONDS + 60)
        except TaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/tasks/{task_id}/trace")
    def trace_task(task_id: str, actor: str = Depends(auth)):
        task = task_or_404(task_id)
        path = _artifact(task, "trace")
        audit_path = _artifact(task, "audit")
        try:
            trace = json.loads(path.read_text(encoding="utf-8")) if path else None
        except (OSError, ValueError):
            trace = None
        try:
            run_audit = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path else None
        except (OSError, ValueError):
            run_audit = None
        return {"task_id": task_id, "trace": trace, "run_audit": run_audit,
                "audit": store.audit(task_id)}

    @app.get("/v1/tasks/{task_id}/report", response_class=PlainTextResponse)
    def report_task(task_id: str, actor: str = Depends(auth)):
        path = _artifact(task_or_404(task_id), "report")
        if not path:
            raise HTTPException(status_code=404, detail="报告尚未生成")
        return path.read_text(encoding="utf-8")

    @app.get("/v1/tasks/{task_id}/output")
    def output_task(task_id: str, actor: str = Depends(auth)):
        path = _artifact(task_or_404(task_id), "output")
        if not path:
            raise HTTPException(status_code=404, detail="结果尚未生成")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail="结果文件损坏") from exc

    return app


def app_factory() -> FastAPI:
    return create_app()
