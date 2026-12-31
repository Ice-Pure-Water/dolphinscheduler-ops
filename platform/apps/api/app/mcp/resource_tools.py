"""Read-only, content-free DS resource diagnostics."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256
import re
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictBool, StrictInt

from app.database import SessionLocal
from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.policy import PolicySettings
from app.ds.jobs import request_digest
from app.ds.resource_refs import numeric_code
from app.ds.resources import ResourceDeployment
from app.mcp.resource_sync import TextFile, _run, _segments

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)


async def _directory(resource: ResourceDeployment, parent: str, path: str) -> str | None:
    rows = [r for r in await resource._all(parent) if r['fullName'].rstrip('/') == path]
    if not rows:
        return None
    row = rows[0]
    if (len(rows) != 1 or row.get('directory', row.get('isDirectory')) is not True
            or row.get('tenantCode', resource.tenant) != resource.tenant or row.get('type', 'FILE') != 'FILE'):
        raise ToolError('目录同名冲突、类型或租户不符。')
    return numeric_code(row.get('id'))


async def _create_directory(client: Callable[[], DolphinSchedulerClient], project: str, tenant: str,
                            parent: str, name: str, pid: int, confirm: bool, expected: str,
                            key: str) -> dict[str, Any]:
    project = numeric_code(project)
    if not re.fullmatch(r'[\w.-]{1,120}', tenant) or tenant in {'.', '..'} or '/' in name:
        raise ToolError('请提供有效租户和单个目录名。')
    _segments(name)
    if parent == '/':
        if pid != -1:
            raise ToolError('根目录须明确指定 parent_id=-1。')
    else:
        match = re.fullmatch(r'(?:(?:hdfs|s3a)://[\w.-]+(?::[0-9]+)?)?/(.+)', parent)
        if not match or not 1 <= pid < 2**31:
            raise ToolError('请提供规范非根父目录和已核实的正整数 parent_id。')
        _segments(match[1])
    target = parent.rstrip('/') + '/' + name
    policy = PolicySettings.for_mcp()
    if len(target) > 1024 or (policy.allowed_resource_prefixes and not any(
            target.startswith(prefix.rstrip('/') + '/') for prefix in policy.allowed_resource_prefixes)):
        raise ToolError('目标目录超出资源路径限制。')
    if confirm and (not re.fullmatch(r'[a-f0-9]{64}', expected) or not 16 <= len(key) <= 128 or key.strip() != key):
        raise ToolError('确认须提供 expected_digest 和 16–128 字符幂等键。')
    ds = client()
    resource = ResourceDeployment(ds, SessionLocal, policy, project, tenant, target, key)

    async def lookup() -> str | None:
        if parent != '/':
            grandparent = parent.rsplit('/', 1)[0] or '/'
            if await _directory(resource, grandparent, parent) != str(pid):
                raise ToolError('父目录 ID 与完整路径不匹配。')
        return await _directory(resource, parent, target)

    fields = {'type': 'FILE', 'name': name, 'pid': pid, 'currentDir': parent}
    existing = await lookup()
    request = {'action': 'resource.mkdir', 'projectCode': project, 'tenantCode': tenant,
               'endpoint': ds.base_url, 'fields': fields}
    digest = request_digest([request, {'existingId': None}])
    result = dict(fullName=target, parentId=pid, tenantCode=tenant, projectCode=project,
                  resourceId=existing, preview=not confirm, verified=False, idempotentReplay=False,
                  action='existing' if existing else 'create', planDigest=None if existing else digest)
    if not confirm:
        return result
    if digest != expected:
        raise ToolError('预览摘要不一致，请重新核对目标。')
    if not resource._begin(request, {}, {'path': target}, 'resource.mkdir', 'createDirectory'):
        if not existing:
            raise ToolError('原目录无法回读，拒绝重放。')
        return {**result, 'verified': True, 'idempotentReplay': True, 'planDigest': digest}
    try:
        if existing:
            raise ToolError('同名目录已存在，拒绝重复创建。')
        await ds.check_deployment_contract('createDirectory', set(fields))
        if await lookup():
            raise ToolError('创建前同名目录已出现。')
        resource._record_for_dispatch('createDirectory', fields)
        receipt = await ds.deploy_operation('createDirectory', project, '', fields)
        created = await lookup()
        returned = receipt.get('data') if isinstance(receipt, dict) else None
        if not created or (isinstance(returned, dict) and returned.get('id') is not None
                           and str(returned['id']) != created):
            raise ToolError('目录写后身份未核实，请回读目录，不要重发。')
    except Exception as exc:
        resource._finish(ok=False, error_code=type(exc).__name__)
        if isinstance(exc, ToolError):
            raise
        raise ToolError('目录创建或核验失败，请回读目录，不要重发。') from None
    resource._finish(ok=True)
    return {**result, 'resourceId': created, 'verified': True}


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient],
             audit: Callable[[str, str], None]) -> None:
    async def invoke(name: str, operation: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            result = await operation
        except ToolError:
            audit(name, 'error:validation')
            raise
        except (DSClientError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
            kind = exc.code if isinstance(exc, DSClientError) else 'invalid_or_incomplete'
            audit(name, 'error:' + kind)
            raise ToolError(f'资源查询未能核实目标或完整读取（{kind}），请检查路径、租户和读取范围。') from None
        audit(name, 'preview' if result.get('preview') else 'success')
        return result

    async def inspect(full_name: str, tenant_code: str, *, references: bool,
                      project_code: str | None = None) -> dict[str, Any]:
        if project_code is not None:
            project_code = numeric_code(project_code)
        resource = ResourceDeployment(client(), SessionLocal, PolicySettings.for_mcp(),
                                      project_code or '', tenant_code, full_name, '')
        parent, _ = resource.validate_target()
        row = await resource._find(parent)
        if not row:
            raise ValueError('未找到资源')
        rid = numeric_code(row.get('id'))
        if references:
            result = await resource.scan_references(rid, project_code)
        else:
            data = (await resource._content()).encode('utf-8')
            result = dict(fullName=full_name, resourceId=rid, sha256=sha256(data).hexdigest(),
                          bytes=len(data), source='viewResource:utf-8', complete=True)
        after = await resource._find(parent)
        if not after or any(row.get(k) != after.get(k) for k in ('id', 'updateTime', 'size')):
            raise ValueError('查询期间资源发生变更')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_resource_references(
        full_name: str, tenant_code: str, project_code: str | None = None,
    ) -> dict[str, Any]:
        """查询指定可见项目或全部可见项目当前工作流的显式资源引用。无法识别引用时停止。不会推断脚本内隐式引用或授权删除。"""
        return await invoke('dolphinscheduler_get_resource_references',
                            inspect(full_name, tenant_code, references=True, project_code=project_code))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_resource_checksum(full_name: str, tenant_code: str) -> dict[str, Any]:
        """计算 DS viewResource 文本的 UTF-8 SHA-256，最多 1 MiB。不返回正文。摘要仅对应 API 文本，可用作更新的 expected_sha256。"""
        return await invoke('dolphinscheduler_get_resource_checksum', inspect(full_name, tenant_code, references=False))

    @server.tool(annotations=_READ)
    async def dolphinscheduler_compare_resource_directory(
        project_code: str, tenant_code: str, target_dir: str, files: list[TextFile],
        mode: Literal['sync', 'upload'] = 'sync',
    ) -> dict[str, Any]:
        """只读比较清单内的 relative_path 和 content。planDigest 可供相同模式批量工具确认。不会枚举或删除清单外文件。"""
        return await invoke('dolphinscheduler_compare_resource_directory',
                            _run(client, mode == 'sync', project_code, tenant_code, target_dir, files, False, '', ''))

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def dolphinscheduler_create_resource_directory(
        project_code: str, tenant_code: str, parent_dir: str, name: str, parent_id: StrictInt,
        confirm: StrictBool = False, expected_digest: str = '', idempotency_key: str = '',
    ) -> dict[str, Any]:
        """在已核实父目录下新建单级 FILE 目录。根目录 / 须显式指定 parent_id=-1。默认预览，确认需原参数、confirm=true、expected_digest=planDigest 和幂等键。"""
        return await invoke('dolphinscheduler_create_resource_directory', _create_directory(
            client, project_code, tenant_code, parent_dir, name, parent_id, confirm, expected_digest, idempotency_key))
