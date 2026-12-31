"""Explicit, bounded execution metadata. Never expose environment configuration."""
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.validators import names

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def directory(payload: Any, identity: str, fields: tuple[str, ...], offset: int, limit: int) -> dict:
    rows = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ToolError('DS 未提供完整目录列表。')
    items = []
    seen = set()
    for row in rows:
        if isinstance(row, str) and identity == 'name':
            row = {'name': row}
        if not isinstance(row, dict) or type(row.get(identity)) not in (str, int):
            raise ToolError('DS 目录记录缺少身份字段。')
        key = str(row[identity]).strip()
        if not key or key in seen:
            raise ToolError('DS 目录身份为空或重复。')
        seen.add(key)
        item = {k: row[k] for k in fields if type(row.get(k)) in (int, str)}
        if 'code' in item:
            item['code'] = str(item['code'])
        items.append(item)
    if offset > len(items):
        raise ToolError('offset 超出当前目录，请从首页重新读取。')
    more = offset + limit < len(items)
    return dict(items=items[offset:offset+limit], total=len(items), complete=not more, hasMore=more,
                nextOffset=offset+limit if more else None)


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient], audit: Callable) -> None:
    async def load(label, field, fields, offset, limit):
        if offset < 0 or not 1 <= limit <= 100:
            raise ToolError('offset 必须非负，limit 为 1–100。')
        tool = 'dolphinscheduler_' + label
        try:
            ds = client()
            payload = await getattr(ds, label)()
            result = directory(payload, field, fields, offset, limit)
        except DSClientError as exc:
            audit(tool, 'error:' + exc.code)
            raise ToolError(f'DS 目录查询失败（{exc.code}）') from None
        except ToolError:
            audit(tool, 'error:invalid_directory')
            raise
        audit(tool, 'success' if result['complete'] else 'partial')
        return result

    @server.tool(annotations=READ)
    async def dolphinscheduler_list_tenants(offset: int = 0, limit: int = 50) -> dict:
        """列出当前账号可见的租户编码和队列 ID。"""
        return await load('list_tenants', 'tenantCode', ('id', 'tenantCode', 'queueId'), offset, limit)

    @server.tool(annotations=READ)
    async def dolphinscheduler_list_worker_groups(offset: int = 0, limit: int = 50) -> dict:
        """仅列出当前账号可见的 Worker Group 名称。"""
        return await load('list_worker_groups', 'name', ('name',), offset, limit)

    @server.tool(annotations=READ)
    async def dolphinscheduler_list_environments(offset: int = 0, limit: int = 50) -> dict:
        """查询 DS 环境名称和编码，不返回环境变量或配置内容。"""
        return await load('list_environments', 'code', ('code', 'name'), offset, limit)

    @server.tool(annotations=READ)
    async def dolphinscheduler_list_queues(offset: int = 0, limit: int = 50) -> dict:
        """查询执行队列的 ID、名称和队列值。"""
        return await load('list_queues', 'id', ('id', 'queue', 'queueName'), offset, limit)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
    async def dolphinscheduler_test_data_source(data_source_id: StrictInt) -> dict:
        """请求 DS 测试已保存数据源的连接，会连接对应外部服务，仅返回结果。"""
        name = 'dolphinscheduler_test_data_source'
        try:
            result = await client().test_data_source(data_source_id)
        except DSClientError as exc:
            audit(name, 'error:' + exc.code)
            raise ToolError(f'DS 数据源连接测试失败（{exc.code}）') from None
        ok = (isinstance(result, dict) and str(result.get('code')) == '0'
              and result.get('success', True) is True and result.get('data') in (None, True))
        audit(name, 'success' if ok else 'unverified')
        return dict(dataSourceId=data_source_id, status='passed' if ok else 'unverified')

    @server.tool(annotations=READ)
    async def dolphinscheduler_list_business_validators() -> dict:
        """列出部署方已注册的业务验收器。不执行 SQL，不把未注册视为通过。"""
        registered = names()
        return dict(names=list(registered), available=bool(registered))

    @server.tool(annotations=READ)
    async def dolphinscheduler_get_request_budget() -> dict:
        """当前 DS 客户端滚动请求额度、建议等待秒数和 OpenAPI 缓存年龄。"""
        return client().request_budget()

    @server.tool(annotations=READ)
    async def dolphinscheduler_get_task_capabilities(observed_types: list[str] | None = None) -> dict:
        """按实际 DS 版本列出任务类型的创建、原地修改、可写字段和限制。"""
        from app.ds.task_types import task_capability_matrix
        if observed_types and (len(observed_types) > 100 or any(len(k) > 80 for k in observed_types)):
            raise ToolError('最多传入 100 个任务类型，每项不超过 80 个字符。')
        try:
            version = (await client().discover_capabilities())['version']
        except DSClientError as exc:
            raise ToolError(f'DS 版本查询失败（{exc.code}）') from None
        return dict(version=version, items=task_capability_matrix(version, observed_types))
