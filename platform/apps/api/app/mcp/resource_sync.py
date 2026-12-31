"""Manifest-only DS text uploads and non-deleting directory sync."""
from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import re
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from app.database import SessionLocal
from app.ds.client import DolphinSchedulerClient
from app.ds.jobs import JobConflict, create_job, request_digest, transition_job
from app.ds.policy import PolicySettings
from app.ds.resources import ResourceDeployment
from app.models import AgentJob


class TextFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    relative_path: str
    content: str


def _segments(path: str) -> None:
    if (re.search(r"[\\:%?#\x00-\x1f\x7f]", path)
            or any(part in {"", ".", ".."} or part != part.strip() or len(part) > 255
                   for part in path.split("/"))):
        raise ToolError("资源路径必须为规范路径，禁止空段、转义、绝对文件名或目录穿越")


def _manifest(target_dir: str, files: list[TextFile], policy: PolicySettings) -> list[TextFile]:
    match = re.fullmatch(r"(?:(?:hdfs|s3a)://[\w.-]+(?::[0-9]+)?)?/(.+)", target_dir)
    if not match:
        raise ToolError("target_dir 必须为非根 DS 目录")
    _segments(match[1])
    prefixes = [prefix.strip() for prefix in policy.allowed_resource_prefixes if prefix.strip()]
    if prefixes and not any((target_dir + "/").startswith(prefix.rstrip("/") + "/") for prefix in prefixes):
        raise ToolError("目标目录必须在 DS_ALLOWED_RESOURCE_PREFIXES 内")
    if not 1 <= len(files) <= 50:
        raise ToolError("资源清单须包含 1–50 项")
    try:
        entries = [TextFile.model_validate(item) for item in files]
    except ValidationError:
        raise ToolError("每项仅允许 relative_path 和 content 两个文本字段") from None
    paths = {item.relative_path for item in entries}
    if len(paths) != len(entries):
        raise ToolError("资源路径重复")
    size = 0
    for item in entries:
        _segments(item.relative_path)
        if any(item.relative_path.startswith(path + "/") for path in paths):
            raise ToolError("资源清单中文件和目录路径冲突")
        length = len(item.content.encode())
        size += length
        if not length or "\x00" in item.content or length > 1024**2 or size > 4 * 1024**2:
            raise ToolError("仅接受非空文本，单项最多 1 MiB，合计最多 4 MiB")
    return entries


class _SyncResource(ResourceDeployment):
    # ResourceDeployment rechecks identity just before dispatch. Also bind that
    # lookup to the approved content, including edits during contract discovery.
    expected: tuple[str, str] | None = None

    async def _find(self, parent: str) -> dict[str, Any] | None:
        row = await super()._find(parent)
        if row and (row.get("directory") or row.get("isDirectory") or row.get("type", "FILE") != "FILE"):
            raise ToolError("目标不是 FILE 文本资源")
        if self.job_id and self.expected is not None:
            if not row or (str(row.get("id")), sha256((await self._content()).encode()).hexdigest()) != self.expected:
                raise ToolError("写前资源基线已变化，请重新预览")
            self.expected = None  # The next lookup is post-write verification.
        return row

    async def plan(self, content: str, sync: bool) -> dict[str, Any]:
        row = await self._find(self.path.rsplit("/", 1)[0])
        after = sha256(content.encode()).hexdigest()
        action = "create"
        before = resource_id = None
        if row:
            resource_id = str(row.get("id") or "")
            if not resource_id:
                raise ToolError("无法核实已有资源 ID")
            before = sha256((await self._content()).encode()).hexdigest()
            self.expected = (resource_id, before)
            action = "skip" if before == after else ("update" if sync else "conflict")
        return {"path": self.path, "resourceId": resource_id, "beforeSha256": before,
                "sha256": after, "action": action}


def _reserve(key: str, request: dict[str, Any], digest: str, items: list[dict[str, Any]]) -> str | None:
    """Bind a batch key to one approved request, even across partial writes."""
    with SessionLocal() as session:
        job, created = create_job(session, kind="resource_sync", idempotency_key=key,
                                  request=request, provider_id="mcp", project_code=request["projectCode"])
        if not created:
            if job.status == "succeeded" and all(item["action"] == "skip" for item in items):
                return None
            raise ToolError("该批次未完成或回读不一致，拒绝重发，请先核对资源")
        if digest != request["planDigest"]:
            raise ToolError("清单或资源基线已变化，请重新预览")
        if any(item["action"] == "conflict" for item in items):
            raise ToolError("批量上传存在同名冲突，拒绝覆盖")
        for status in ("planning", "executing"):
            transition_job(session, job, status=status, stage="resource_sync", expected_revision=job.revision)
        session.commit()
        return job.id


def _finish(job_id: str, ok: bool) -> None:
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        transition_job(session, job, status="succeeded" if ok else "reconcile_required",
                       stage="verified" if ok else "readback_required", expected_revision=job.revision)
        session.commit()


async def _run(client: Callable[[], DolphinSchedulerClient], sync: bool, project_code: str,
               tenant_code: str, target_dir: str, files: list[TextFile], confirm: bool,
               expected_digest: str, idempotency_key: str) -> dict[str, Any]:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", project_code) or int(project_code) >= 2**63:
        raise ToolError("project_code 必须是有效的正整数 ID")
    if not re.fullmatch(r"[\w.-]{1,120}", tenant_code) or tenant_code in {".", ".."}:
        raise ToolError("tenant_code 无效")
    if type(confirm) is not bool:
        raise ToolError("confirm 必须为布尔值")
    if confirm and (not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
                    or idempotency_key != idempotency_key.strip() or not 16 <= len(idempotency_key) <= 128):
        raise ToolError("确认须提供预览的 expected_digest 和 16–128 字符的 idempotency_key")
    policy = PolicySettings.for_mcp()
    entries = _manifest(target_dir, files, policy)
    ds = client()
    resources = []
    for entry in entries:
        path = target_dir + "/" + entry.relative_path
        key = request_digest(["resource_sync", idempotency_key, path])
        resource = _SyncResource(ds, SessionLocal, policy, project_code, tenant_code, path, key)
        resource.validate_target()
        resources.append(resource)
    items = [await resource.plan(entry.content, sync) for resource, entry in zip(resources, entries)]
    scope = {"projectCode": project_code, "tenantCode": tenant_code, "targetDir": target_dir,
             "mode": "sync" if sync else "upload"}
    endpoint = getattr(ds, "base_url", None)
    digest = request_digest([endpoint, scope, items])
    result = {**scope, "preview": not confirm, "planDigest": digest, "items": items,
              "verified": False, "idempotentReplay": False}
    # Minimum calls after the baseline scan: current lookup, pre-dispatch
    # lookup, write, post-write lookup and content read. Updates also read
    # the old content twice. Large directories may require additional pages.
    cost = {"create": 5, "update": 7, "skip": 2, "conflict": 0}
    minimum = sum(cost[item["action"]] for item in items)
    result["minimumApplyRequests"] = minimum
    result["remainingRequests"] = ds.remaining_requests()
    if not confirm:
        return result
    if minimum > result["remainingRequests"] and any(i["action"] in {"create", "update"} for i in items):
        raise ToolError("批次剩余请求额度不足，请等待额度恢复或拆分清单并重新预览。未执行写入。")
    request = {**scope, "endpoint": endpoint, "planDigest": expected_digest,
               "files": [(item["path"], item["sha256"]) for item in items]}
    job_id = _reserve(idempotency_key, request, digest, items)
    if job_id is None:
        return {**result, "verified": True, "idempotentReplay": True, "planDigest": expected_digest}
    try:
        for index, (resource, entry, item) in enumerate(zip(resources, entries, items), 1):
            if item["action"] == "skip":
                if await resource.plan(entry.content, sync) != item:
                    raise ToolError("跳过项基线变化")
                continue
            update = item["action"] == "update"
            written = await resource.write_text(entry.content, update=update)
            if (written.get("verified") is not True or written.get("sha256") != item["sha256"]
                    or written.get("path") != item["path"]
                    or (update and written.get("resourceId") != item["resourceId"])):
                raise ToolError("资源回读不一致")
            item["resourceId"] = written.get("resourceId")
    except Exception as exc:
        _finish(job_id, False)
        raise ToolError(f"第 {index} 项 {resource.path} 写入或回读失败（{type(exc).__name__}），"
                        "已停止，先前写入未回滚，请核对后重新预览") from None
    _finish(job_id, True)
    return {**result, "verified": True}


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient],
             audit: Callable[[str, str], None]) -> None:
    async def invoke(name: str, sync: bool, *args: Any) -> dict[str, Any]:
        try:
            result = await _run(client, sync, *args)
        except Exception as exc:
            audit(name, "error:" + type(exc).__name__)
            if isinstance(exc, ToolError):
                raise
            if isinstance(exc, JobConflict):
                raise ToolError(str(exc)) from None
            raise ToolError(f"资源校验或回读失败（{type(exc).__name__}），请核对目录、清单和资源状态") from None
        audit(name, "preview" if result["preview"] else "success_verified")
        return result

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def dolphinscheduler_batch_upload_resources(
        project_code: str, tenant_code: str, target_dir: str, files: list[TextFile],
        confirm: StrictBool = False, expected_digest: str = "", idempotency_key: str = "",
    ) -> dict[str, Any]:
        """批量新建 DS 文本，跳过相同内容，同名冲突阻止整批。仅传 relative_path 和 content。
        默认预览，确认时原样传清单、confirm=true、expected_digest=planDigest 和 16–128 字符幂等键。
        """
        return await invoke("dolphinscheduler_batch_upload_resources", False, project_code, tenant_code,
                            target_dir, files, confirm, expected_digest, idempotency_key)

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def dolphinscheduler_sync_resource_directory(
        project_code: str, tenant_code: str, target_dir: str, files: list[TextFile],
        confirm: StrictBool = False, expected_digest: str = "", idempotency_key: str = "",
    ) -> dict[str, Any]:
        """按 relative_path 和 content 清单同步受限 DS 目录，仅新建或更新，不删除，不读取本地文件。
        默认预览，确认时原样传清单、confirm=true、expected_digest=planDigest 和 16–128 字符幂等键。
        """
        return await invoke("dolphinscheduler_sync_resource_directory", True, project_code, tenant_code,
                            target_dir, files, confirm, expected_digest, idempotency_key)
