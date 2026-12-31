"""Read-only dependency checks. Never return task parameters or raw DS errors."""
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.ds.client import DSClientError
from app.ds.dependencies import checked_tasks, definition, reverse_dependencies, verify_tasks
from app.ds.plugin_contracts import _code

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def register(server: MCPServer, client: Callable, audit: Callable) -> None:
    async def run(action: str, project: str, code: str) -> dict[str, Any]:
        name = 'dolphinscheduler_' + action
        try:
            node = _code(project), _code(code)
        except ToolError:
            audit(name, 'error:validation')
            raise ToolError('项目和工作流编号必须为正整数串') from None
        result = dict(readOnly=True, projectCode=project, definitionCode=code)
        validate = action == 'validate_recursive_dependencies'
        preview = action == 'preview_workflow_deletion'
        try:
            ds = client()
            if validate:
                data = await definition(ds, node)
                tasks = checked_tasks(data, project)
                targets = await verify_tasks(ds, node, list(tasks.values()))
                result.update(complete=True, valid=True, dependencies=[
                    dict(projectCode=p, definitionCode=c) for p, c in sorted(targets)])
            else:
                result.update(await reverse_dependencies(ds, node, preview=preview))
        except (DSClientError, KeyError, TypeError, ValueError, AttributeError, RecursionError, TimeoutError, ToolError) as exc:
            result.update(complete=False, reason=str(exc) if isinstance(exc, ToolError) else '无法完整核验 DS 响应')
            if validate:
                result.update(valid=False)
            if preview:
                result.update(canDelete=False, blockers=['incomplete'], writePermissionVerified=False)
        audit(name, 'success' if result['complete'] else 'partial')
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_validate_recursive_dependencies(project_code: str, definition_code: str) -> dict[str, Any]:
        """只读校验当前定义的 SUB_PROCESS、DEPENDENT 全部递归目标、绑定版本与闭环。根可离线，最多 20 个依赖工作流。"""
        return await run('validate_recursive_dependencies', project_code, definition_code)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_get_reverse_dependencies(project_code: str, definition_code: str) -> dict[str, Any]:
        """只读扫描全部可见项目当前工作流的直接反向引用和共享任务。complete=false 时无法排除引用。"""
        return await run('get_reverse_dependencies', project_code, definition_code)

    @server.tool(annotations=_READ)
    async def dolphinscheduler_preview_workflow_deletion(project_code: str, definition_code: str) -> dict[str, Any]:
        """只读预览删除条件、引用、调度和将被级联清理的可见实例数量。不会授权或执行删除。"""
        return await run('preview_workflow_deletion', project_code, definition_code)
