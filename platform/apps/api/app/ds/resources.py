"""Bounded DS resource operations behind project/path policy and readback."""
from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.ds.pagination import metadata
from app.ds.jobs import JobConflict, create_change_set, create_job, record_tool_call, request_digest, transition_job
from app.ds.policy import PolicySettings
from app.ds.resource_refs import numeric_code, parse_references
from app.models import AgentJob, ToolCall, now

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
            if any(part in {"", ".", ".."} for part in self.path.split("/")[1:]):
                raise ValueError("资源目标必须是规范的 DS FILE 全路径")
        else:
            parsed = urlsplit(self.path)
            if (parsed.scheme not in {"hdfs", "s3a", "file"} or not parsed.netloc
                    or not parsed.path.startswith("/") or parsed.path.endswith("/")
                    or "\\" in parsed.path or "\x00" in parsed.path
                    or any(part in {"", ".", ".."} for part in parsed.path.split("/")[1:])
                    or parsed.query or parsed.fragment):
                raise ValueError("资源目标必须是规范的 DS FILE 全路径")
        if (self.policy.allowed_resource_prefixes and
                not any(self.path.startswith(prefix.rstrip("/") + "/")
                        for prefix in self.policy.allowed_resource_prefixes)):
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
        seen: set[str] = set()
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
            if not any(metadata(data, page_no, 100, len(data["totalList"]))[1:]):
                raise ValueError("DS 资源分页长度异常")
            for item in data["totalList"]:
                if not isinstance(item, dict) or not isinstance(item.get("fullName"), str):
                    raise ValueError("DS 资源列表含无效资源记录")
                if not item["fullName"] or item["fullName"] in seen:
                    raise ValueError("DS 资源路径重复或缺失")
                seen.add(item["fullName"])
                rows.append(item)
            if len(rows) == total:
                return rows
        raise ValueError("DS 资源分页超过安全页数")

    async def _find(self, parent: str) -> dict[str, Any] | None:
        matches = [row for row in await self._all(parent) if row.get("fullName") == self.path]
        if len(matches) > 1:
            raise ValueError("DS 资源路径重复")
        if not matches:
            return None
        row = matches[0]
        if (row.get("directory") or row.get("isDirectory") or row.get("type", "FILE") != "FILE"
                or row.get("tenantCode", self.tenant) != self.tenant):
            raise ValueError("目标不是当前租户的 FILE 资源")
        return row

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
            if chunks and text and not chunks[-1].endswith(("\n", "\r")):
                # DS can join each page of lines without a trailing newline.
                chunks.append("\n")
                size += 1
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
               action: str, operation: str) -> bool:
        with self.sessions() as session:
            job, created = create_job(session, kind="resource_write", idempotency_key=self.key,
                                      request=request, provider_id="mcp", project_code=self.project)
            if not created:
                if job.status == "succeeded":
                    if job.request_digest != request_digest(request):
                        raise JobConflict("同一幂等键不能用于不同资源内容")
                    return False
                raise JobConflict("资源作业已有未决或待核对状态，拒绝重发")
            digest = request_digest([request, baseline, proposed, operation])
            if created:
                transition_job(session, job, status="planning", stage="resource_preflight",
                               expected_revision=job.revision)
                create_change_set(session, job, baseline_digest=request_digest(baseline),
                                  proposed_digest=digest,
                                  diff_summary=[{"path": self.path, "operation": action,
                                                 "before": baseline.get("sha256"),
                                                 "after": proposed.get("sha256")}],
                                  structural_issues=[], task_types_verified=True)
            transition_job(session, job, status="executing", stage="resource_write",
                           expected_revision=job.revision)
            self.job_id = job.id
            session.commit()
        return True

    async def write_text(self, content: str, *, update: bool = False, expected_sha256: str | None = None,
                         expected_resource_id: str | None = None) -> dict[str, Any]:
        if expected_sha256 is not None:
            if not update or not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
                raise ValueError("expected_sha256 仅适用于更新，必须是 64 位十六进制摘要")
            expected_sha256 = expected_sha256.lower()
        if not isinstance(content, str) or not content or len(content.encode("utf-8")) > _MAX_TEXT_RESOURCE_BYTES:
            raise ValueError("资源文本不能为空且不得超过 1 MiB")
        parent, suffix = self.validate_target()
        current = await self._find(parent)
        replay = False
        with self.sessions() as session:
            prior = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == self.key))
            if prior and prior.status == "succeeded":
                replay = True
        if (update or replay) and current is None:
            raise ValueError("待更新或回放的资源不存在")
        if current and not str(current.get("id") or "").strip():
            raise ValueError("资源缺少有效 ID")
        if expected_resource_id is not None and (not current or str(current["id"]) != expected_resource_id):
            raise ValueError("写前资源身份已变化，请重新预览")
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
        if expected_sha256 is not None:
            request["expectedSha256"] = expected_sha256
            if not replay and baseline["sha256"] != expected_sha256:
                raise ValueError("资源内容与 expected_sha256 不一致，请重新预览")
        if not self._begin(request, baseline, proposed, action, operation):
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
                if hashlib.sha256((await self._content()).encode()).hexdigest() != baseline["sha256"]:
                    raise ValueError("资源更新前内容变化，请重新预览")
            elif again is not None:
                raise ValueError("资源创建前同名对象已出现")
            self._record_for_dispatch(operation, fields)
            await self.client.deploy_operation(operation, self.project, "", fields)
            after = await self._find(parent)
            observed = await self._content()
            if (not after or not after.get("id") or (update and str(after["id"]) != baseline["id"])
                    or hashlib.sha256(observed.encode()).hexdigest() != proposed["sha256"]):
                raise ValueError("资源写后路径或内容哈希回读不一致")
            self._finish(ok=True)
            return {"path": self.path, "resourceId": str(after.get("id", "")),
                    "sha256": proposed["sha256"], "verified": True, "idempotentReplay": False}
        except Exception as exc:
            self.dispatch_error = type(exc).__name__
            self._finish(ok=False, error_code=type(exc).__name__)
            raise

    async def _catalog(self, project: str | None = None) -> list[str]:
        codes: dict[str, None] = {}
        total = None
        for page in range(1, 51):
            response = (await self.client.list_projects(page, 100) if project is None
                        else await self.client.list_workflow_definitions(project, page, 100))
            data = response.get("data", response) if isinstance(response, dict) else None
            if not isinstance(data, dict) or type(data.get("total")) is not int or data["total"] < 0:
                raise ValueError("资源引用检查缺少有效总数")
            if total is None:
                total = data["total"]
            rows = data.get("totalList")
            if data["total"] != total or not isinstance(rows, list) or not any(metadata(data, page, 100, len(rows))[1:]):
                raise ValueError("资源引用检查分页不完整")
            for row in rows:
                if not isinstance(row, dict) or (project and str(row.get("projectCode", project)) != project):
                    raise ValueError("资源引用检查目录归属不符")
                code = numeric_code(row.get("code", row.get("projectCode") if project is None else None))
                if code in codes:
                    raise ValueError("资源引用检查遇到重复编码")
                codes[code] = None
            if len(codes) == total:
                return list(codes)
        raise ValueError("资源引用检查分页超过上限")

    async def scan_references(self, resource_id: str, project: str | None = None) -> dict[str, Any]:
        """Enumerate visible, explicitly declared references only. No deletion authorization."""
        projects = await self._catalog()
        if project is not None:
            if project not in projects:
                raise ValueError("未核实指定项目")
            projects = [project]
        if not projects:
            raise ValueError("没有可核实的项目，无法检查资源引用")
        references = []
        scanned = 0
        for project_code in projects:
            for code in await self._catalog(project_code):
                response = await self.client.get_workflow_definition(project_code, code)
                detail = response.get("data") if isinstance(response, dict) else None
                root = detail.get("processDefinition") if isinstance(detail, dict) else None
                if (not isinstance(root, dict) or str(root.get("code")) != code
                        or str(root.get("projectCode")) != project_code
                        or not isinstance(detail.get("taskDefinitionList"), list)):
                    raise ValueError("资源引用检查遇到工作流身份或任务列表不完整")
                seen = set()
                scanned += 1
                for task in detail["taskDefinitionList"]:
                    if not isinstance(task, dict) or str(task.get("projectCode", project_code)) != project_code:
                        raise ValueError("资源引用检查任务归属无效")
                    task_code = numeric_code(task.get("code"))
                    if task_code in seen:
                        raise ValueError("资源引用检查遇到重复任务编码")
                    seen.add(task_code)
                    refs = parse_references(task)
                    if resource_id in refs.ids or self.path in refs.paths:
                        references.append({"projectCode": project_code, "definitionCode": code,
                                           "taskCode": task_code, "byId": resource_id in refs.ids,
                                           "byPath": self.path in refs.paths})
        return {"resourceId": resource_id, "fullName": self.path, "references": references,
                "scannedProjects": len(projects), "scannedWorkflows": scanned,
                "scope": "visible_projects" if project is None else "specified_project", "complete": True}

    async def delete(self) -> dict[str, Any]:
        if not self.policy.resource_delete_global_scan_confirmed:
            raise PermissionError("资源删除默认拒绝；需确认 DS 账号可完整扫描所有项目引用")
        parent, _ = self.validate_target()
        current = await self._find(parent)
        if current is None:
            raise ValueError("待删除资源不存在")
        resource_id = numeric_code(current.get("id"))
        before_hash = hashlib.sha256((await self._content()).encode()).hexdigest()
        scan = await self.scan_references(resource_id)
        if scan["references"] or not scan["complete"]:
            raise ValueError("资源仍被工作流任务引用或引用未完全核实，拒绝删除")
        baseline = {"resourceId": resource_id, "sha256": before_hash}
        request = {"action": "resource.delete", "path": self.path, "tenant": self.tenant, "resourceId": resource_id}
        proposed = {"deleted": True}
        if not self._begin(request, baseline, proposed, "resource.delete", "deleteResource"):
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
