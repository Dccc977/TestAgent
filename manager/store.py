"""任务、版本和审计的持久化存储。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Task(Base):
    __tablename__ = "qa_tasks"
    __table_args__ = (UniqueConstraint("project_id", "idempotency_key", name="uq_task_request"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    platform_backend: Mapped[str] = mapped_column(String(16), nullable=False)
    requirement_url: Mapped[str] = mapped_column(Text, nullable=False)
    design_urls: Mapped[list] = mapped_column(JSON, nullable=False)
    git_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    code_path: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    current_node: Mapped[str | None] = mapped_column(String(32))
    artifacts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("qa_tasks.id"), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str | None] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("qa_tasks.id"), unique=True, nullable=False)
    action_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewer_id: Mapped[str | None] = mapped_column(String(128))
    comment: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decision_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Outbox(Base):
    __tablename__ = "outbox"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("qa_tasks.id"), nullable=False)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FeishuWatch(Base):
    __tablename__ = "feishu_watches"
    __table_args__ = (UniqueConstraint("project_id", "requirement_url", "kind", name="uq_watch_source"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    requirement_url: Mapped[str] = mapped_column(Text, nullable=False)
    design_urls: Mapped[list] = mapped_column(JSON, nullable=False)
    git_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    code_path: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    platform_backend: Mapped[str] = mapped_column(String(16), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False, default=True)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_content_sha256: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IterationWatch(Base):
    __tablename__ = "feishu_iteration_watches"
    __table_args__ = (UniqueConstraint("project_id", "root_url", "iteration", "kind", name="uq_iteration_watch"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    root_url: Mapped[str] = mapped_column(Text, nullable=False)
    iteration: Mapped[str] = mapped_column(String(16), nullable=False)
    design_urls: Mapped[list] = mapped_column(JSON, nullable=False)
    git_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    code_path: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    platform_backend: Mapped[str] = mapped_column(String(16), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False, default=True)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_iteration: Mapped[str | None] = mapped_column(String(16))
    last_document_url: Mapped[str | None] = mapped_column(Text)
    last_content_sha256: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def _iteration_watch_view(row: IterationWatch) -> dict:
    return {"watch_id": row.id, "project_id": row.project_id, "root_url": row.root_url,
            "iteration": row.iteration, "active": row.active, "state_version": row.state_version,
            "last_iteration": row.last_iteration, "last_document_url": row.last_document_url,
            "last_content_sha256": row.last_content_sha256,
            "last_error_code": row.last_error_code,
            "last_checked_at": row.last_checked_at.isoformat() if row.last_checked_at else None}


def _watch_view(watch: FeishuWatch) -> dict:
    return {"watch_id": watch.id, "project_id": watch.project_id,
            "requirement_url": watch.requirement_url, "kind": watch.kind,
            "active": watch.active, "state_version": watch.state_version,
            "last_content_sha256": watch.last_content_sha256,
            "last_error_code": watch.last_error_code,
            "last_checked_at": watch.last_checked_at.isoformat() if watch.last_checked_at else None}


class TaskConflict(ValueError):
    pass


class TaskNotFound(LookupError):
    pass


def _view(task: Task) -> dict:
    return {
        "task_id": task.id, "project_id": task.project_id, "kind": task.kind,
        "platform_backend": task.platform_backend,
        "status": task.status, "state_version": task.state_version,
        "current_node": task.current_node, "artifacts": task.artifacts,
        "error_code": task.error_code, "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }


def _action_hash(task: Task) -> str:
    root = (Path(__file__).resolve().parents[1] / "results" / "tasks" / task.id).resolve()
    parts = [task.project_id.encode(), task.platform_backend.encode()]
    for key in ("output", "trace"):
        value = task.artifacts.get(key)
        if not isinstance(value, str):
            raise TaskConflict("审批文件缺失")
        path = Path(value).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise TaskConflict("审批文件缺失或路径无效")
        parts.append(path.read_bytes())
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _publication_key(task: Task, action_hash: str) -> str:
    return hashlib.sha256((task.id + action_hash).encode()).hexdigest()


def _validate_publication(session: Session, task: Task, item: Outbox) -> None:
    action_hash = _action_hash(task)
    if item.operation == "publish_direct":
        if task.artifacts.get("direct_actor") and item.idempotency_key == _publication_key(task, action_hash):
            return
    else:
        approval = session.scalar(select(Approval).where(Approval.task_id == task.id))
        if approval and approval.status == "APPROVED" and approval.action_hash == action_hash:
            return
    raise TaskConflict("发布依据或用例内容已变化")


class TaskStore:
    def __init__(self, database_url: str = "") -> None:
        if not database_url:
            path = Path(__file__).resolve().parents[1] / "results" / "qa.sqlite3"
            path.parent.mkdir(parents=True, exist_ok=True)
            database_url = "sqlite:///" + path.as_posix()
        self.engine = create_engine(database_url, future=True)
        Base.metadata.create_all(self.engine)

    @staticmethod
    def _audit(session: Session, task_id: str, actor: str, action: str, outcome: str, request_hash: str | None = None) -> None:
        session.add(AuditEvent(task_id=task_id, actor=actor, action=action, outcome=outcome,
                               request_hash=request_hash, created_at=_now()))

    def create(self, fields: dict, *, idempotency_key: str, actor: str,
               expected_source_sha256: str | None = None,
               model_provider: str | None = None, model_id: str | None = None, direct_publish: bool = False) -> tuple[dict, bool]:
        if direct_publish and (fields["kind"] != "generate" or fields["platform_backend"] != "tms"):
            raise TaskConflict("仅支持直接生成并发布 平台用例")
        payload = {**fields, "direct_publish": True, "actor": actor} if direct_publish else fields
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with Session(self.engine) as session:
            existing = session.scalar(select(Task).where(Task.project_id == fields["project_id"],
                                                         Task.idempotency_key == idempotency_key))
            if existing:
                if existing.request_hash != digest:
                    raise TaskConflict("同一 Idempotency-Key 对应不同任务内容")
                return _view(existing), False
            now = _now()
            metadata = {}
            if expected_source_sha256:
                metadata["expected_source_sha256"] = expected_source_sha256
            if model_provider:
                metadata["model_provider"] = model_provider
            if model_id:
                metadata["model_id"] = model_id
            if direct_publish:
                metadata["direct_actor"] = actor
            task = Task(id=str(uuid4()), **fields, idempotency_key=idempotency_key,
                        request_hash=digest, status="QUEUED", state_version=0,
                        current_node="queued", artifacts=metadata,
                        created_at=now, updated_at=now)
            session.add(task)
            self._audit(session, task.id, actor, "task.create", "QUEUED", digest)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.scalar(select(Task).where(Task.project_id == fields["project_id"],
                                                             Task.idempotency_key == idempotency_key))
                if existing and existing.request_hash == digest:
                    return _view(existing), False
                raise TaskConflict("同一 Idempotency-Key 对应不同任务内容")
            return _view(task), True

    def get(self, task_id: str) -> dict:
        with Session(self.engine) as session:
            task = session.get(Task, task_id)
            if not task:
                raise TaskNotFound(task_id)
            return _view(task)

    def input_for_worker(self, task_id: str) -> dict:
        with Session(self.engine) as session:
            task = session.get(Task, task_id)
            if not task:
                raise TaskNotFound(task_id)
            return {"kind": task.kind, "platform_backend": task.platform_backend,
                    "project_id": task.project_id, "requirement_url": task.requirement_url,
                    "design_urls": task.design_urls, "git_ref": task.git_ref, "code_path": task.code_path,
                    "expected_source_sha256": task.artifacts.get("expected_source_sha256"),
                    "model_provider": task.artifacts.get("model_provider"),
                    "model_id": task.artifacts.get("model_id")}

    def list(self, project_id: str, limit: int = 50) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(Task).where(Task.project_id == project_id)
                                   .order_by(Task.created_at.desc()).limit(limit)).all()
            return [_view(row) for row in rows]

    def claim_next(self, actor: str = "worker", *, direct_only: bool = False) -> dict | None:
        with Session(self.engine) as session:
            query = select(Task).where(Task.status == "QUEUED")
            if direct_only:
                query = query.where(Task.artifacts["direct_actor"].as_string().is_not(None))
            for task in session.scalars(query.order_by(Task.created_at).limit(10)).all():
                now = _now()
                changed = session.execute(update(Task).where(Task.id == task.id, Task.status == "QUEUED",
                                                              Task.state_version == task.state_version)
                                          .values(status="RUNNING", state_version=task.state_version + 1,
                                                  current_node="execute", started_at=now, updated_at=now))
                if changed.rowcount == 1:
                    self._audit(session, task.id, actor, "task.claim", "RUNNING")
                    session.commit()
                    return self.get(task.id)
                session.rollback()
        return None

    def finish(self, task_id: str, *, success: bool, artifacts: dict, expected_state_version: int,
               actor: str = "worker",
               approval_ttl_hours: int = 24) -> dict:
        with Session(self.engine) as session:
            task = session.get(Task, task_id)
            if not task:
                raise TaskNotFound(task_id)
            if task.status != "RUNNING" or task.state_version != expected_state_version:
                raise TaskConflict("任务执行版本已变化；旧结果不能覆盖新任务")
            task.status = "AWAITING_APPROVAL" if success and task.kind == "generate" else (
                "SUCCEEDED" if success else "FAILED")
            task.state_version += 1
            task.current_node = "approval" if task.status == "AWAITING_APPROVAL" else (
                "complete" if success else "failed")
            metadata = {key: task.artifacts[key] for key in ("expected_source_sha256", "model_provider", "model_id", "direct_actor")
                        if key in task.artifacts}
            task.artifacts = {**metadata, **artifacts}
            task.error_code = None if success else "WORKER_FAILED"
            task.updated_at = _now()
            if success and metadata.get("direct_actor"):
                action_hash = _action_hash(task)
                task.status = "PUBLISH_QUEUED"
                task.current_node = "publish"
                session.add(Outbox(id=str(uuid4()), task_id=task.id, operation="publish_direct",
                                   idempotency_key=_publication_key(task, action_hash),
                                   status="PENDING", attempts=0))
                self._audit(session, task.id, metadata["direct_actor"], "tms.publish.request",
                            task.status, action_hash)
            elif task.status == "AWAITING_APPROVAL":
                approval = session.scalar(select(Approval).where(Approval.task_id == task_id))
                if approval:
                    approval.action_hash = _action_hash(task)
                    approval.status = "PENDING"
                    approval.state_version = task.state_version
                    approval.expires_at = _now() + timedelta(hours=approval_ttl_hours)
                    approval.reviewer_id = None
                    approval.comment = None
                    approval.decision_at = None
                else:
                    session.add(Approval(id=str(uuid4()), task_id=task_id, action_hash=_action_hash(task),
                                         status="PENDING", state_version=task.state_version,
                                         expires_at=_now() + timedelta(hours=approval_ttl_hours)))
            self._audit(session, task_id, actor, "task.finish", task.status)
            session.commit()
            return _view(task)

    def approval_for_task(self, task_id: str) -> dict | None:
        with Session(self.engine) as session:
            approval = session.scalar(select(Approval).where(Approval.task_id == task_id))
            if not approval:
                return None
            return {"approval_id": approval.id, "status": approval.status,
                    "expires_at": approval.expires_at.isoformat(), "state_version": approval.state_version}

    def decide(self, approval_id: str, *, decision: str, revision: int,
               reviewer: str, comment: str = "") -> dict:
        if decision not in {"approve", "reject"}:
            raise TaskConflict("审批决策无效")
        with Session(self.engine) as session:
            approval = session.get(Approval, approval_id)
            if not approval:
                raise TaskNotFound(approval_id)
            task = session.get(Task, approval.task_id)
            if (approval.status != "PENDING" or task.status != "AWAITING_APPROVAL"
                    or approval.state_version != revision or task.state_version != revision):
                raise TaskConflict("审批状态或版本已变化；请刷新")
            expires = approval.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if _now() >= expires:
                approval.status = "EXPIRED"
                task.status = "FAILED"
                task.current_node = "failed"
                task.error_code = "APPROVAL_EXPIRED"
                task.state_version += 1
                task.updated_at = _now()
                self._audit(session, task.id, reviewer, "approval.expire", "EXPIRED")
                session.commit()
                raise TaskConflict("审批已过期")
            if _action_hash(task) != approval.action_hash:
                raise TaskConflict("待发布内容已变化；旧审批失效")
            approval.status = "APPROVED" if decision == "approve" else "REJECTED"
            approval.reviewer_id = reviewer
            approval.comment = comment
            approval.decision_at = _now()
            task.status = "PUBLISH_QUEUED" if decision == "approve" else "REJECTED"
            task.current_node = "publish" if decision == "approve" else "rejected"
            task.state_version += 1
            task.updated_at = _now()
            if decision == "approve":
                session.add(Outbox(id=str(uuid4()), task_id=task.id, operation="publish_cases",
                                   idempotency_key=_publication_key(task, approval.action_hash),
                                   status="PENDING", attempts=0))
            self._audit(session, task.id, reviewer, "approval.decision", approval.status, approval.action_hash)
            session.commit()
            return _view(task)

    def claim_outbox(self, *, lease_seconds: int, actor: str = "worker", direct_only: bool = False) -> dict | None:
        with Session(self.engine) as session:
            query = select(Outbox).where(Outbox.status.in_(["PENDING", "IN_PROGRESS"]))
            if direct_only:
                query = query.where(Outbox.operation == "publish_direct")
            rows = session.scalars(query.order_by(Outbox.id).limit(20)).all()
            for item in rows:
                expiry = item.lease_expires_at
                if expiry and expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if item.status == "IN_PROGRESS" and (not expiry or expiry > _now()):
                    continue
                task = session.get(Task, item.task_id)
                if not task or task.status not in {"PUBLISH_QUEUED", "PUBLISHING"}:
                    continue
                new_expiry = _now() + timedelta(seconds=lease_seconds)
                changed = session.execute(update(Outbox).where(Outbox.id == item.id, Outbox.status == item.status,
                                                                Outbox.attempts == item.attempts)
                                          .values(status="IN_PROGRESS", attempts=item.attempts + 1,
                                                  lease_expires_at=new_expiry))
                if changed.rowcount != 1:
                    session.rollback()
                    continue
                task.status = "PUBLISHING"
                task.state_version += 1
                task.started_at = _now()
                task.updated_at = _now()
                self._audit(session, task.id, actor, "outbox.claim", "IN_PROGRESS", item.idempotency_key)
                session.commit()
                return {"outbox_id": item.id, "task_id": task.id, "attempt": item.attempts}
        return None

    def publish_input(self, outbox_id: str) -> dict:
        with Session(self.engine) as session:
            item = session.get(Outbox, outbox_id)
            if not item or item.status != "IN_PROGRESS":
                raise TaskConflict("发布任务未领取")
            task = session.get(Task, item.task_id)
            _validate_publication(session, task, item)
            return {"project_id": task.project_id, "platform_backend": task.platform_backend,
                    "output": task.artifacts["output"], "trace": task.artifacts["trace"]}

    def complete_outbox(self, outbox_id: str, *, success: bool, attempt: int, actor: str = "worker") -> dict:
        with Session(self.engine) as session:
            item = session.get(Outbox, outbox_id)
            if not item or item.status != "IN_PROGRESS" or item.attempts != attempt:
                raise TaskConflict("发布租约已变化；旧结果不能覆盖新任务")
            task = session.get(Task, item.task_id)
            if task.status != "PUBLISHING":
                raise TaskConflict("任务发布状态已变化")
            item.status = "SENT" if success else "FAILED"
            item.lease_expires_at = None
            task.status = "SUCCEEDED" if success else "FAILED"
            task.current_node = "complete" if success else "failed"
            task.error_code = None if success else "PUBLISH_FAILED"
            task.state_version += 1
            task.updated_at = _now()
            self._audit(session, task.id, actor, "outbox.complete", item.status, item.idempotency_key)
            if task.platform_backend == "tms":
                approval = session.scalar(select(Approval).where(Approval.task_id == task.id))
                operator = task.artifacts.get("direct_actor") if item.operation == "publish_direct" else (
                    approval.reviewer_id if approval else None)
                if operator:
                    self._audit(session, task.id, operator, "tms.publish",
                                "completed" if success else "failed", item.idempotency_key)
            session.commit()
            return _view(task)

    def retry(self, task_id: str, *, expected_state_version: int, actor: str,
              stale_after_seconds: int) -> dict:
        with Session(self.engine) as session:
            task = session.get(Task, task_id)
            if not task:
                raise TaskNotFound(task_id)
            if task.state_version != expected_state_version:
                raise TaskConflict("状态版本已变化；请刷新任务")
            started_at = task.started_at
            if started_at and started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            stale = task.status in {"RUNNING", "PUBLISHING"} and started_at is not None and (
                _now() - started_at >= timedelta(seconds=stale_after_seconds))
            if task.status != "FAILED" and not stale:
                raise TaskConflict("仅失败或超时的任务可重试")
            publication = session.scalar(select(Outbox).where(Outbox.task_id == task_id))
            if (task.error_code == "PUBLISH_FAILED" or task.status == "PUBLISHING") and publication:
                _validate_publication(session, task, publication)
                publication.status = "PENDING"
                publication.lease_expires_at = None
                task.status = "PUBLISH_QUEUED"
                task.current_node = "publish"
            else:
                task.status = "QUEUED"
                task.current_node = "queued"
            task.state_version += 1
            task.error_code = None
            task.updated_at = _now()
            self._audit(session, task_id, actor, "task.retry", "QUEUED")
            session.commit()
            return _view(task)

    def audit(self, task_id: str) -> list[dict]:
        self.get(task_id)
        with Session(self.engine) as session:
            rows = session.scalars(select(AuditEvent).where(AuditEvent.task_id == task_id)
                                   .order_by(AuditEvent.id)).all()
            return [{"actor": row.actor, "action": row.action, "outcome": row.outcome,
                     "request_hash": row.request_hash, "created_at": row.created_at.isoformat()}
                    for row in rows]

    def recent_tms_publications(self) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.execute(select(AuditEvent, Task.project_id).join(Task, Task.id == AuditEvent.task_id)
                                   .where(AuditEvent.action == "tms.publish")
                                   .order_by(AuditEvent.id.desc()).limit(100)).all()
            return [{
                "timestamp": (event.created_at if event.created_at.tzinfo else
                              event.created_at.replace(tzinfo=timezone.utc)).isoformat(),
                "actor": event.actor, "action": event.action, "status": event.outcome,
                "target": {"task_id": event.task_id, "project_id": project_id},
            } for event, project_id in rows]

    def create_watch(self, fields: dict) -> tuple[dict, bool]:
        canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with Session(self.engine) as session:
            existing = session.scalar(select(FeishuWatch).where(
                FeishuWatch.project_id == fields["project_id"],
                FeishuWatch.requirement_url == fields["requirement_url"],
                FeishuWatch.kind == fields["kind"]))
            if existing:
                if existing.request_hash != digest:
                    raise TaskConflict("该文档已有不同配置的自动读取任务")
                return _watch_view(existing), False
            watch = FeishuWatch(id=str(uuid4()), **fields, request_hash=digest,
                                active=True, state_version=0, created_at=_now())
            session.add(watch)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise TaskConflict("该文档已有自动读取任务")
            return _watch_view(watch), True

    def list_watches(self, project_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(FeishuWatch).where(FeishuWatch.project_id == project_id)
                                   .order_by(FeishuWatch.created_at.desc())).all()
            return [_watch_view(row) for row in rows]

    def active_watches(self) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(FeishuWatch).where(FeishuWatch.active.is_(True))).all()
            return [{"watch_id": row.id, "project_id": row.project_id,
                     "requirement_url": row.requirement_url, "design_urls": row.design_urls,
                     "git_ref": row.git_ref, "code_path": row.code_path,
                     "kind": row.kind, "platform_backend": row.platform_backend,
                     "last_content_sha256": row.last_content_sha256} for row in rows]

    def update_watch_check(self, watch_id: str, *, content_sha256: str | None = None,
                           error_code: str | None = None) -> dict:
        with Session(self.engine) as session:
            row = session.get(FeishuWatch, watch_id)
            if not row:
                raise TaskNotFound(watch_id)
            if content_sha256 is not None:
                row.last_content_sha256 = content_sha256
            row.last_error_code = error_code
            row.last_checked_at = _now()
            session.commit()
            return _watch_view(row)

    def enqueue_watch_version(self, watch_id: str, content_sha256: str) -> tuple[dict | None, bool]:
        if len(content_sha256) != 64:
            raise ValueError("文档哈希格式无效")
        with Session(self.engine) as session:
            watch = session.scalar(select(FeishuWatch).where(FeishuWatch.id == watch_id).with_for_update())
            if not watch or not watch.active:
                return None, False
            watch.last_checked_at = _now()
            watch.last_error_code = None
            if watch.last_content_sha256 == content_sha256:
                session.commit()
                return None, False
            fields = {"project_id": watch.project_id, "requirement_url": watch.requirement_url,
                      "design_urls": watch.design_urls, "git_ref": watch.git_ref,
                      "code_path": watch.code_path, "kind": watch.kind,
                      "platform_backend": watch.platform_backend}
            canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            request_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            idem = hashlib.sha256((watch.id + content_sha256).encode("ascii")).hexdigest()
            existing = session.scalar(select(Task).where(Task.project_id == watch.project_id,
                                                        Task.idempotency_key == idem))
            created = existing is None
            if created:
                now = _now()
                existing = Task(id=str(uuid4()), **fields, idempotency_key=idem,
                                request_hash=request_hash, status="QUEUED", state_version=0,
                                current_node="queued", artifacts={}, created_at=now, updated_at=now)
                session.add(existing)
                self._audit(session, existing.id, "feishu-watch", "task.create", "QUEUED", request_hash)
            watch.last_content_sha256 = content_sha256
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                # 并发扫描时唯一键保证只留一条任务；下轮扫描会确认该版本。
                return None, False
            return _view(existing), created

    def set_watch_active(self, watch_id: str, *, active: bool, expected_state_version: int) -> dict:
        with Session(self.engine) as session:
            row = session.get(FeishuWatch, watch_id)
            if not row:
                raise TaskNotFound(watch_id)
            if row.state_version != expected_state_version:
                raise TaskConflict("自动读取配置已变化；请刷新")
            row.active = active
            row.state_version += 1
            session.commit()
            return _watch_view(row)

    def create_iteration_watch(self, fields: dict) -> tuple[dict, bool]:
        canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with Session(self.engine) as session:
            existing = session.scalar(select(IterationWatch).where(
                IterationWatch.project_id == fields["project_id"],
                IterationWatch.root_url == fields["root_url"],
                IterationWatch.iteration == fields["iteration"],
                IterationWatch.kind == fields["kind"]))
            if existing:
                if existing.request_hash != digest:
                    raise TaskConflict("该迭代目录已有不同配置")
                return _iteration_watch_view(existing), False
            row = IterationWatch(id=str(uuid4()), **fields, request_hash=digest,
                                 active=True, state_version=0, created_at=_now())
            session.add(row)
            session.commit()
            return _iteration_watch_view(row), True

    def list_iteration_watches(self, project_id: str) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(IterationWatch).where(IterationWatch.project_id == project_id)
                                   .order_by(IterationWatch.created_at.desc())).all()
            return [_iteration_watch_view(row) for row in rows]

    def active_iteration_watches(self) -> list[dict]:
        with Session(self.engine) as session:
            rows = session.scalars(select(IterationWatch).where(IterationWatch.active.is_(True))).all()
            return [{**_iteration_watch_view(row), "design_urls": row.design_urls,
                     "git_ref": row.git_ref, "code_path": row.code_path,
                     "kind": row.kind, "platform_backend": row.platform_backend} for row in rows]

    def update_iteration_watch(self, watch_id: str, *, iteration: str | None = None,
                               document_url: str | None = None, content_sha256: str | None = None,
                               error_code: str | None = None) -> dict:
        with Session(self.engine) as session:
            row = session.get(IterationWatch, watch_id)
            if not row:
                raise TaskNotFound(watch_id)
            row.last_checked_at = _now()
            row.last_error_code = error_code
            if iteration is not None:
                row.last_iteration = iteration
            if document_url is not None:
                row.last_document_url = document_url
            if content_sha256 is not None:
                row.last_content_sha256 = content_sha256
            session.commit()
            return _iteration_watch_view(row)

    def set_iteration_watch_active(self, watch_id: str, *, active: bool,
                                   expected_state_version: int) -> dict:
        with Session(self.engine) as session:
            row = session.get(IterationWatch, watch_id)
            if not row:
                raise TaskNotFound(watch_id)
            if row.state_version != expected_state_version:
                raise TaskConflict("自动读取配置已变化；请刷新")
            row.active = active
            row.state_version += 1
            session.commit()
            return _iteration_watch_view(row)
