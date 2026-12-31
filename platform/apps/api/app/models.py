from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def now():
    return datetime.now(timezone.utc)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid4()))
    object_type: Mapped[str] = mapped_column(String(40))
    object_id: Mapped[str] = mapped_column(String)
    action: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AgentJob(Base):
    __tablename__ = "agent_jobs"
    __table_args__ = {"comment": "AI 发起的 DS 工作处理记录；不复制 DS 实例状态"}

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()), comment="Agent 作业唯一标识")
    kind: Mapped[str] = mapped_column(String(40), nullable=False, comment="处理类别，如 preview、deploy、repair")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", comment="Agent 作业阶段状态，不代表 DS 实例状态")
    stage: Mapped[str] = mapped_column(String(48), nullable=False, default="created", comment="当前处理步骤")
    provider_id: Mapped[str | None] = mapped_column(String(40), nullable=True, comment="发起任务的 Agent CLI 类型标识")
    project_code: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True, comment="DS 项目 code，仅作为外部对象引用")
    workflow_code: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True, comment="DS 工作流 code，仅作为外部对象引用")
    ds_instance_id: Mapped[str | None] = mapped_column(String(40), nullable=True, comment="回读得到的 DS 实例 ID")
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False, comment="请求摘要，用于幂等与审计关联")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, comment="客户端重试幂等键")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否收到取消请求")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="Agent 作业记录修订号")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, comment="作业创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, onupdate=now, comment="作业最近更新时间")


class ChangeSet(Base):
    __tablename__ = "change_sets"
    __table_args__ = {"comment": "DS 变更前后差异与验证状态；不存储原始任务参数或脚本"}

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()), comment="变更集唯一标识")
    job_id: Mapped[str] = mapped_column(ForeignKey("agent_jobs.id", ondelete="CASCADE"), nullable=False, index=True, comment="所属 Agent 作业 ID")
    baseline_digest: Mapped[str] = mapped_column(String(64), nullable=False, comment="DS 当前定义回读基线摘要")
    proposed_digest: Mapped[str] = mapped_column(String(64), nullable=False, comment="提案定义摘要")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="preview", comment="变更预览和校验状态")
    diff_summary: Mapped[list] = mapped_column(JSON, nullable=False, default=list, comment="已脱敏字段差异摘要")
    structural_issues: Mapped[list] = mapped_column(JSON, nullable=False, default=list, comment="定义结构预检问题编码")
    task_types_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="变更涉及的 task type 是否均已验证")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, comment="变更预览创建时间")


class ToolCall(Base):
    __tablename__ = "tool_calls"
    __table_args__ = {"comment": "Agent 对 DS 具名工具的调用元数据，不存储原始请求和响应"}

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()), comment="工具调用唯一标识")
    job_id: Mapped[str] = mapped_column(ForeignKey("agent_jobs.id", ondelete="CASCADE"), nullable=False, index=True, comment="所属 Agent 作业 ID")
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False, comment="MCP 具名工具")
    operation_id: Mapped[str | None] = mapped_column(String(160), nullable=True, comment="经核验的 DS OpenAPI operationId")
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False, comment="规范化请求摘要，不保存请求内容")
    outcome: Mapped[str] = mapped_column(String(32), nullable=False, comment="接受、成功、失败或需 reconcile")
    ds_object_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="DS 返回的对象或实例标识")
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True, comment="脱敏错误分类")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, comment="调用开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, comment="调用结束时间")
