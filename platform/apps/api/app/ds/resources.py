"""Bounded DS resource operations behind project/path policy and readback."""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.ds.jobs import (JobConflict, approved_for_change, create_change_set, create_job, record_tool_call,
                         request_approval, request_digest, transition_job)
from app.ds.policy import PolicyService, PolicySettings
from app.models import AgentJob, Approval, ChangeSet, ToolCall, now

_MAX_TEXT_RESOURCE_BYTES = 1024 * 1024


class ResourceDeployment:
    def __init__(self, client: Any, sessions: sessionmaker, policy: PolicySettings,
                 project: str, tenant: str, path: str, key: str) -> None:
        self.client, self.sessions, self.policy = client, sessions, policy
        self.project, self.tenant, self.path, self.key = project, tenant, path, key
        self.job_id: str | None = None
        self.dispatch_error: str | None = None

    def validate_target(self) -> tuple[str, str]:
        if (not self.path or "\\" in self.path or "\x00" in self.path
                or len(self.path) > 1024):
            raise ValueError("资源目标必须是规范的 DS FILE 全路径")
        if self.path.startswith("/"):
            if ".." in PurePosixPath(self.path).parts or self.path.endswith("/"):
                raise ValueError("资源目标必须是规范的 DS FILE 全路径")
        else:
            parsed = urlsplit(self.path)
            if (parsed.scheme not in {"hdfs", "s3a", "file"} or not parsed.netloc
                    or not parsed.path.startswith("/") or parsed.path.endswith("/")
                    or "\\" in parsed.path or "\x00" in parsed.path
                    or any(part in {"", ".", ".."} for part in parsed.path.split("/")[1:])
                    or parsed.query or parsed.fragment):
                raise ValueError("资源目标必须是规范的 DS FILE 全路径")
        if not any(self.path.startswith(prefix.rstrip("/") + "/")
                   for prefix in self.policy.allowed_resource_prefixes):
            raise ValueError("资源目标不在 DS_ALLOWED_RESOURCE_PREFIXES")
        parent, filename = self.path.rsplit("/", 1)
        if (not filename or len(filename) > 255
                or not re.fullmatch(r"[^/\\][^/\\]*", filename)):
            raise ValueError("资源文件名无效")
        suffix = PurePosixPath(filename).suffix.lstrip(".")
        if not suffix or len(suffix) > 32 or not re.fullmatch(r"[A-Za-z0-9]+", suffix):
            raise ValueError("在线文本资源必须包含安全的扩展名")
        if not self.tenant or len(self.tenant) > 120:
            raise ValueError("tenantCode 无效")
        return parent or "/", suffix

    async def _all(self, parent: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        total: int | None = None
        for page_no in range(1, 51):
            response = await self.client.list_resources(parent, self.tenant, "FILE", page_no, 100)
            data = response.get("data", response)
            if not isinstance(data, dict) or not isinstance(data.get("totalList"), list):
                raise ValueError("DS 资源列表不完整")
            if type(data.get("total")) is not int or data["total"] < 0:
                raise ValueError("DS 资源列表缺少有效 total")
            if total is None:
                total = data["total"]
            elif total != data["total"]:
                raise ValueError("读取资源时 total 发生变化")
            for item in data["totalList"]:
                if not isinstance(item, dict) or not isinstance(item.get("fullName"), str):
                    raise ValueError("DS 资源列表含无效资源记录")
                rows.append(item)
            if len(rows) == total:
                return rows
            if len(data["totalList"]) != 100:
                raise ValueError("DS 资源分页未读完")
        raise ValueError("DS 资源分页超过安全页数")

    async def _find(self, parent: str) -> dict[str, Any] | None:
        matches = [row for row in await self._all(parent) if row.get("fullName") == self.path]
        if len(matches) > 1:
            raise ValueError("DS 资源路径重复")
        return matches[0] if matches else None

    async def _content(self) -> str:
        chunks: list[str] = []
        size = 0
        line_offset = 0
        for _ in range(6):
            response = await self.client.view_resource(self.path, self.tenant, line_offset, 2000)
            data = response.get("data", response)
            text = data if isinstance(data, str) else next(
                (data[key] for key in ("content", "text", "data", "resourceContent")
                 if isinstance(data, dict) and isinstance(data.get(key), str)), None)
            if not isinstance(text, str):
                raise ValueError("DS 资源内容回读结构无法识别")
            size += len(text.encode("utf-8"))
            if size > _MAX_TEXT_RESOURCE_BYTES:
                raise ValueError("资源回读超过 1 MiB 上限")
            chunks.append(text)
            lines = text.splitlines()
            if not lines or len(lines) < 2000:
                return "".join(chunks)
            line_offset += len(lines)
        raise ValueError("资源内容超过受控回读页数")

    def _finish(self, *, ok: bool, error_code: str | None = None) -> None:
        if not self.job_id:
            return
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            if job is None:
                return
            calls = session.scalars(select(ToolCall).where(
                ToolCall.job_id == job.id, ToolCall.outcome == "dispatched")).all()
            for call in calls:
                call.outcome = "verified" if ok else "reconcile_required"
                call.finished_at = now()
                call.error_code = None if ok else self.dispatch_error or error_code or "readback_failed"
            status = "succeeded" if ok else ("reconcile_required" if calls else "failed")
            stage = "verified" if ok else ("readback_required" if calls else "stopped_before_dispatch")
            transition_job(session, job, status=status, stage=stage, expected_revision=job.revision)
            session.commit()
        self.job_id = None

    def _begin(self, request: dict[str, Any], baseline: dict[str, Any], proposed: dict[str, Any],
               action: str, operation: str, approval_id: str | None) -> bool:
        with self.sessions() as session:
            job, created = create_job(session, kind="resource_write", idempotency_key=self.key,
                                      request=request, provider_id="mcp", project_code=self.project)
            if not created:
                if job.status == "succeeded":
                    if job.request_digest != request_digest(request):
                        raise JobConflict("同一幂等键不能用于不同资源内容")
                    return False
                if job.status != "approval_required":
                    raise JobConflict("资源作业已有未决或待核对状态，拒绝重发")
            change = session.scalar(select(ChangeSet).where(ChangeSet.job_id == job.id)) if not created else None
            approval = session.scalar(select(Approval).where(Approval.job_id == job.id)) if not created else None
            digest = request_digest([request, baseline, proposed, operation])
            if created:
                transition_job(session, job, status="planning", stage="resource_preflight",
                               expected_revision=job.revision)
                change = create_change_set(session, job, baseline_digest=request_digest(baseline),
                                           proposed_digest=digest,
                                           diff_summary=[{"path": self.path, "operation": action,
                                                          "before": baseline.get("sha256"),
                                                          "after": proposed.get("sha256")}],
                                           structural_issues=[], task_types_verified=True)
            elif change is None or change.proposed_digest != digest or approval is None:
                raise JobConflict("资源审批或基线摘要不匹配")
            elif approved_for_change(session, approval.id, change) is None:
                raise JobConflict("历史资源审批尚未通过、已拒绝或过期")
            count = session.scalar(select(func.count()).select_from(ToolCall).join(AgentJob).where(
                AgentJob.project_code == self.project,
                ToolCall.started_at >= now() - timedelta(hours=1),
                ToolCall.outcome.in_(["dispatched", "verified", "reconcile_required"]))) or 0
            decision = PolicyService(self.policy).evaluate_resource(
                action=action, project_code=self.project, full_name=self.path, operation_id=operation,
                baseline_present=True, idempotency_key=self.key, recent_action_count=count,
                approval_id=approval_id, proposed_change_digest=digest,
                approval_change_digest=approval.change_digest if approval else None)
            if decision.outcome == "approval_required":
                if created:
                    request_approval(session, job, change, requested_by="mcp-agent")
                    session.commit()
                raise PermissionError(f"资源变更需要人工审批，jobId={job.id}")
            if decision.outcome != "allowed":
                if created:
                    transition_job(session, job, status="failed", stage="resource_policy_denied",
                                   expected_revision=job.revision)
                    session.commit()
                raise PermissionError(decision.reason)
            transition_job(session, job, status="executing", stage="resource_write",
                           expected_revision=job.revision)
            self.job_id = job.id
            session.commit()
        return True

    async def write_text(self, content: str, *, update: bool = False,
                         approval_id: str | None = None) -> dict[str, Any]:
        if not isinstance(content, str) or not content or len(content.encode("utf-8")) > _MAX_TEXT_RESOURCE_BYTES:
            raise ValueError("资源文本不能为空且不得超过 1 MiB")
        parent, suffix = self.validate_target()
        current = await self._find(parent)
        replay = False
        with self.sessions() as session:
            prior = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == self.key))
            if prior and prior.status == "succeeded":
                replay = True
        if update and current is None:
            raise ValueError("待更新资源不存在")
        if not update and current is not None and not replay:
            raise ValueError("同名 DS 资源已存在，拒绝覆盖")
        before_text = await self._content() if current else ""
        baseline = {"id": str(current.get("id")) if current else None,
                    "sha256": hashlib.sha256(before_text.encode()).hexdigest() if current else None}
        proposed = {"sha256": hashlib.sha256(content.encode()).hexdigest(), "characters": len(content)}
        action = "resource.write"
        operation = "updateResourceContent" if update else "onlineCreateResource"
        request = {"action": action, "path": self.path, "tenant": self.tenant,
                   "sha256": proposed["sha256"]}
        if not self._begin(request, baseline, proposed, action, operation, approval_id):
            observed = await self._content()
            if hashlib.sha256(observed.encode()).hexdigest() != proposed["sha256"]:
                raise ValueError("同一幂等键的资源内容与当前内容不一致")
            return {"path": self.path, "sha256": proposed["sha256"], "verified": True,
                    "idempotentReplay": True}
        fields = ({"fullName": self.path, "tenantCode": self.tenant, "content": content} if update else
                  {"type": "FILE", "fileName": PurePosixPath(self.path).name, "suffix": suffix,
                   "content": content, "currentDir": parent, "description": ""})
        try:
            await self.client.check_deployment_contract(operation, set(fields))
            again = await self._find(parent)
            if update:
                if not again or str(again.get("id")) != str(current.get("id")):
                    raise ValueError("资源更新前身份变化")
            elif again is not None:
                raise ValueError("资源创建前同名对象已出现")
            self._record_for_dispatch(operation, fields)
            await self.client.deploy_operation(operation, self.project, "", fields)
            after = await self._find(parent)
            observed = await self._content()
            if after is None or hashlib.sha256(observed.encode()).hexdigest() != proposed["sha256"]:
                raise ValueError("资源写后路径或内容哈希回读不一致")
            self._finish(ok=True)
            return {"path": self.path, "resourceId": str(after.get("id", "")),
                    "sha256": proposed["sha256"], "verified": True, "idempotentReplay": False}
        except Exception as exc:
            self.dispatch_error = type(exc).__name__
            self._finish(ok=False, error_code=type(exc).__name__)
            raise

    async def delete(self, *, approval_id: str | None = None) -> dict[str, Any]:
        if not self.policy.resource_delete_global_scan_confirmed:
            raise PermissionError("资源删除默认拒绝；需确认 DS 账号可完整扫描所有项目引用")
        parent, _ = self.validate_target()
        current = await self._find(parent)
        if current is None:
            raise ValueError("待删除资源不存在")
        resource_id = str(current.get("id") or "")
        if not resource_id:
            raise ValueError("待删除资源缺少 DS resource ID")
        before_hash = hashlib.sha256((await self._content()).encode()).hexdigest()
        projects: list[str] = []
        project_total: int | None = None
        for page_no in range(1, 51):
            response = await self.client.list_projects(page_no, 100)
            data = response.get("data", response)
            if not isinstance(data, dict) or not isinstance(data.get("totalList"), list) or type(data.get("total")) is not int:
                raise ValueError("资源引用检查遇到不完整项目分页")
            if project_total is None:
                project_total = data["total"]
            elif project_total != data["total"]:
                raise ValueError("资源引用检查项目总数发生变化")
            for project in data["totalList"]:
                code = str(project.get("code")) if isinstance(project, dict) else ""
                if not code.isdecimal() or code in projects:
                    raise ValueError("资源引用检查遇到无效或重复项目编码")
                projects.append(code)
            if len(projects) == project_total:
                break
            if len(data["totalList"]) != 100:
                raise ValueError("资源引用检查未能读完项目分页")
        else:
            raise ValueError("资源引用检查项目分页超过安全页数")
        for project_code in projects:
            rows: list[dict[str, Any]] = []
            total: int | None = None
            for page_no in range(1, 51):
                response = await self.client.list_workflow_definitions(project_code, page_no, 100)
                data = response.get("data", response)
                if not isinstance(data, dict) or not isinstance(data.get("totalList"), list) or type(data.get("total")) is not int:
                    raise ValueError("资源引用检查遇到不完整工作流分页")
                if total is None:
                    total = data["total"]
                elif total != data["total"]:
                    raise ValueError("资源引用检查工作流总数发生变化")
                rows.extend(data["totalList"])
                if len(rows) == total:
                    break
                if len(data["totalList"]) != 100:
                    raise ValueError("资源引用检查未能完成工作流分页")
            else:
                raise ValueError("资源引用检查工作流分页超过安全页数")
            for item in rows:
                code = str(item.get("code")) if isinstance(item, dict) else ""
                if not code.isdecimal():
                    raise ValueError("资源引用检查遇到无效工作流编码")
                detail = (await self.client.get_workflow_definition(project_code, code)).get("data", {})
                root = detail.get("processDefinition") or {}
                tasks = detail.get("taskDefinitionList")
                if str(root.get("code")) != code or str(root.get("projectCode")) != project_code or not isinstance(tasks, list):
                    raise ValueError("资源引用检查遇到工作流身份或任务列表不完整")
                for task in tasks:
                    params = task.get("taskParams") or {}
                    if isinstance(params, str):
                        params = json.loads(params)
                    ids = str(task.get("resourceIds") or "").split(",")
                    refs = params.get("resourceList", []) if isinstance(params, dict) else []
                    if not isinstance(refs, list):
                        raise ValueError("任务 resourceList 不完整")
                    if resource_id in ids or any(isinstance(ref, dict) and
                            (str(ref.get("id")) == resource_id or ref.get("fullName") == self.path) for ref in refs):
                        raise ValueError("资源仍被工作流任务引用，拒绝删除")
        baseline = {"resourceId": resource_id, "sha256": before_hash}
        request = {"action": "resource.delete", "path": self.path, "tenant": self.tenant, "resourceId": resource_id}
        proposed = {"deleted": True}
        if not self._begin(request, baseline, proposed, "resource.delete", "deleteResource", approval_id):
            if await self._find(parent) is not None:
                raise ValueError("删除幂等回放确认失败")
            return {"path": self.path, "deleted": True, "verified": True, "idempotentReplay": True}
        fields = {"fullName": self.path, "tenantCode": self.tenant}
        try:
            await self.client.check_deployment_contract("deleteResource", set(fields))
            again = await self._find(parent)
            if (not again or str(again.get("id")) != resource_id
                    or hashlib.sha256((await self._content()).encode()).hexdigest() != before_hash):
                raise ValueError("资源删除前身份或内容已变化")
            self._record_for_dispatch("deleteResource", {**fields, "resourceId": resource_id})
            await self.client.deploy_operation("deleteResource", self.project, "", fields)
            if await self._find(parent) is not None:
                raise ValueError("DS 删除返回后资源仍存在")
            self._finish(ok=True)
            return {"path": self.path, "deleted": True, "verified": True, "idempotentReplay": False}
        except Exception as exc:
            self.dispatch_error = type(exc).__name__
            self._finish(ok=False, error_code=type(exc).__name__)
            raise

    def _record_for_dispatch(self, operation: str, fields: dict[str, Any]) -> None:
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            call = record_tool_call(session, job_id=job.id, tool_name="dolphinscheduler_resource",
                                    operation_id=operation,
                                    request={**fields, "content": {"sha256": request_digest(fields.get("content", ""))}},
                                    outcome="dispatched", ds_object_id=self.path)
            call.finished_at = None
            session.commit()
