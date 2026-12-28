"""Default-deny policy checks for future DolphinScheduler mutations."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os


_HIGH_IMPACT = {
    "definition.create", "schedule.create",
    "definition.update", "definition.delete", "definition.release", "definition.offline", "definition.rollback", "schedule.update", "schedule.online",
    "schedule.offline", "project.create", "workflow.start", "workflow.backfill", "instance.stop",
    "instance.pause", "instance.resume", "instance.rerun", "resource.write", "resource.delete",
}
_NEVER_ENABLED = {"task.force_success", "task.skip", "raw_http"}


@dataclass(frozen=True)
class PolicyDecision:
    outcome: str
    action: str
    risk: str
    reason: str
    requires_approval: bool


@dataclass(frozen=True)
class PolicySettings:
    write_enabled: bool
    allowed_projects: frozenset[str]
    allowed_workflows: frozenset[str]
    allowed_actions: frozenset[str]
    production_projects: frozenset[str]
    allowed_project_create_names: frozenset[str] = frozenset()
    project_create_contract_reviewed: bool = False
    allowed_workflow_create_names: frozenset[str] = frozenset()
    allowed_resource_prefixes: frozenset[str] = frozenset()
    resource_delete_global_scan_confirmed: bool = False
    approval_required: bool = True
    hourly_action_limit: int = 20
    production_hourly_limit: int = 5
    production_approval_required: bool = True

    @classmethod
    def for_mcp(cls) -> "PolicySettings":
        """具名 MCP 调用确认本次操作，生产项目仍受原有范围和频率限制。"""
        return replace(cls.from_environment(), approval_required=False, production_approval_required=False)

    def needs_approval(self, project: str) -> bool:
        return self.approval_required or (self.production_approval_required and project in self.production_projects)

    @classmethod
    def from_environment(cls) -> "PolicySettings":
        from app.mcp.ds_context import get_request_ds_config

        request_config = get_request_ds_config()

        def csv(name: str, override: frozenset[str] | None) -> frozenset[str]:
            if override is not None:
                return override
            return frozenset(value.strip() for value in os.getenv(name, "").split(",") if value.strip())

        request_write_enabled = request_config.write_enabled if request_config else None
        return cls(
            write_enabled=(request_write_enabled if request_write_enabled is not None
                           else os.getenv("DS_WRITE_ENABLED", "false").lower() == "true"),
            allowed_projects=csv("DS_ALLOWED_PROJECT_CODES", request_config.allowed_project_codes if request_config else None),
            allowed_workflows=csv("DS_ALLOWED_WORKFLOW_CODES", request_config.allowed_workflow_codes if request_config else None),
            allowed_workflow_create_names=csv("DS_ALLOWED_WORKFLOW_CREATE_NAMES", request_config.allowed_workflow_create_names if request_config else None),
            allowed_resource_prefixes=csv("DS_ALLOWED_RESOURCE_PREFIXES", request_config.allowed_resource_prefixes if request_config else None),
            resource_delete_global_scan_confirmed=os.getenv("DS_RESOURCE_DELETE_GLOBAL_SCAN_CONFIRMED", "false").strip().lower() in {"true", "1", "yes"},
            allowed_actions=csv("DS_ALLOWED_WRITE_ACTIONS", request_config.allowed_actions if request_config else None),
            production_projects=csv("DS_PRODUCTION_PROJECT_CODES", None),
            allowed_project_create_names=csv("DS_ALLOWED_PROJECT_CREATE_NAMES", request_config.allowed_project_create_names if request_config else None),
            project_create_contract_reviewed=os.getenv("DS_PROJECT_CREATE_CONTRACT_REVIEWED", "false").lower() == "true",
            approval_required=os.getenv("DS_APPROVAL_REQUIRED", "true").lower() != "false",
            hourly_action_limit=_positive_int("DS_HOURLY_ACTION_LIMIT", 20),
            production_hourly_limit=_positive_int("DS_PRODUCTION_HOURLY_ACTION_LIMIT", 5),
        )


class PolicyService:
    def __init__(self, settings: PolicySettings):
        self.settings = settings

    def evaluate_project_create(self, *, name: str, operation_id: str, confirmation: str) -> PolicyDecision:
        action = "project.create"
        risk = "high"
        def deny(reason: str) -> PolicyDecision:
            return PolicyDecision("denied", action, risk, reason, False)
        if not self.settings.write_enabled:
            return deny("DS 写操作总开关关闭")
        if action not in self.settings.allowed_actions:
            return deny("project.create 未列入 DS_ALLOWED_WRITE_ACTIONS")
        if not self.settings.project_create_contract_reviewed or operation_id != "createProject":
            return deny("目标 DS createProject operation 尚未完成版本契约审核")
        if name not in self.settings.allowed_project_create_names:
            return deny("项目名称不在 DS_ALLOWED_PROJECT_CREATE_NAMES 白名单")
        if confirmation != f"CREATE PROJECT: {name}":
            return deny("缺少与项目名称完全匹配的人工确认短语")
        return PolicyDecision("allowed", action, risk, "写入开关、精确项目名称白名单和本次人工确认均匹配", False)

    def evaluate_resource(self, *, action: str, project_code: str, full_name: str, operation_id: str,
                          baseline_present: bool, idempotency_key: str, recent_action_count: int = 0,
                          approval_id: str | None = None, proposed_change_digest: str | None = None,
                          approval_change_digest: str | None = None) -> PolicyDecision:
        risk = "high"
        if action not in {"resource.write", "resource.delete"}:
            return PolicyDecision("denied", action, risk, "资源动作未分级", False)
        if action == "resource.delete" and not self.settings.resource_delete_global_scan_confirmed:
            return PolicyDecision("denied", action, risk, "未确认 DS 账号可完整扫描所有项目资源引用", False)
        if not self.settings.write_enabled:
            return PolicyDecision("denied", action, risk, "DS 写操作总开关关闭", False)
        if action not in self.settings.allowed_actions:
            return PolicyDecision("denied", action, risk, "资源动作未列入 DS_ALLOWED_WRITE_ACTIONS", False)
        if project_code not in self.settings.allowed_projects:
            return PolicyDecision("denied", action, risk, "项目不在服务端 allowlist", False)
        if not operation_id or not full_name or not any(full_name.startswith(prefix.rstrip("/") + "/") for prefix in self.settings.allowed_resource_prefixes):
            return PolicyDecision("denied", action, risk, "资源目标不在 DS_ALLOWED_RESOURCE_PREFIXES", False)
        if not baseline_present or len(idempotency_key) < 16:
            return PolicyDecision("denied", action, risk, "缺少资源基线或幂等键", False)
        limit = self.settings.production_hourly_limit if project_code in self.settings.production_projects else self.settings.hourly_action_limit
        if recent_action_count >= limit:
            return PolicyDecision("denied", action, risk, "超过每小时动作额度", False)
        required = self.settings.needs_approval(project_code)
        if required and (not approval_id or not proposed_change_digest or approval_change_digest != proposed_change_digest):
            return PolicyDecision("approval_required", action, risk, "资源变更需要绑定当前内容摘要的审批", True)
        return PolicyDecision("allowed", action, risk, "资源策略通过，仍需写后回读", required)

    def evaluate(
        self,
        *,
        action: str,
        project_code: str,
        workflow_code: str,
        operation_id: str,
        operation_reviewed: bool,
        created_name: str | None = None,
        approval_id: str | None = None,
        approval_change_digest: str | None = None,
        proposed_change_digest: str | None = None,
        baseline_present: bool = False,
        no_active_instances: bool = False,
        idempotency_key: str | None = None,
        recent_action_count: int = 0,
        cooldown_elapsed: bool = True,
    ) -> PolicyDecision:
        risk = "high" if action in _HIGH_IMPACT else "unknown"

        def deny(reason: str) -> PolicyDecision:
            return PolicyDecision("denied", action, risk, reason, False)

        if action in _NEVER_ENABLED:
            return deny("该动作不通过 Agent 写工具执行")
        if action not in _HIGH_IMPACT:
            return deny("动作类型未受支持或未完成风险分级")
        if not self.settings.write_enabled:
            return deny("DS 写操作总开关关闭")
        if not operation_reviewed or not operation_id:
            return deny("目标 API operation 未经过版本契约与副作用审核")
        if action not in self.settings.allowed_actions:
            return deny("动作未列入服务端 allowlist")
        if project_code not in self.settings.allowed_projects:
            return deny("项目不在服务端 allowlist")
        if created_name is not None:
            if created_name not in self.settings.allowed_workflow_create_names:
                return deny("新建工作流名称未授权")
        elif workflow_code not in self.settings.allowed_workflows:
            return deny("工作流不在服务端 allowlist")
        if not baseline_present:
            return deny("缺少已回读的变更基线")
        if not idempotency_key or len(idempotency_key) < 16:
            return deny("缺少有效幂等键")
        limit = self.settings.production_hourly_limit if project_code in self.settings.production_projects else self.settings.hourly_action_limit
        if recent_action_count >= limit:
            return deny("超过每小时动作额度")
        if not cooldown_elapsed:
            return deny("操作冷却时间尚未结束")
        if action in {"schedule.create", "definition.update", "definition.delete", "definition.release", "definition.offline", "definition.rollback", "schedule.update", "schedule.online", "schedule.offline"} and not no_active_instances:
            return deny("未证明没有冲突的活动实例")
        requires_approval = self.settings.needs_approval(project_code)
        if requires_approval and (not approval_id or not approval_change_digest or approval_change_digest != proposed_change_digest):
            return PolicyDecision("approval_required", action, risk, "需要针对当前变更摘要的有效审批", True)
        return PolicyDecision("allowed", action, risk, "策略门禁通过；仍需执行层完成回读与终态验收", requires_approval)


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default
