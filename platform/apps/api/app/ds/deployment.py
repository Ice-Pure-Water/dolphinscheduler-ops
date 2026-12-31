"""DS 3.2 deployments. Keep task scripts in memory only."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.ds.client import DSClientError
from app.ds.pagination import collect
from app.ds.plugin_contracts import dependency_refs, dependent_params, spark_limits, switch_params, verify_dependents
from app.ds.definition_diff import validate_definition_structure
from app.ds.jobs import create_change_set, create_job, record_tool_call, request_digest, transition_job
from app.ds.task_types import (
    PATCH_FIELDS, SINGLE_PATCH_FIELDS, VERIFIED_DS_VERSION, CreateTaskType, UpdateTaskType,
    TaskTypeContract, TaskTypeError, TaskTypeRegistry,
)
from app.models import AgentJob, ToolCall, now


class Step(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    dependencies: list[str]
    task_type: CreateTaskType = 'SHELL'
    command: str | None = Field(default=None, max_length=65536)
    description: str = ""
    environment_code: int = Field(default=-1, ge=-1, strict=True)
    fail_retry_times: int = Field(default=0, ge=0, strict=True)
    fail_retry_interval: int = Field(default=1, ge=0, strict=True)
    task_params: dict[str, Any] | None = None


class TaskParamsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    task_code: str = Field(pattern=r'^[1-9][0-9]*$')
    task_type: UpdateTaskType
    patch: dict[str, Any]
    recreate_task_code: bool = False


_TASK_PARAM_SCHEMAS = {
    'DEPENDENT': {
        'type': 'object', 'required': ['dependence'], 'additionalProperties': False,
        'properties': {'dependence': {}, 'localParams': {'type': 'array'}, 'resourceList': {'type': 'array'}},
    },
    'SWITCH': {
        'type': 'object', 'required': ['switchResult'], 'additionalProperties': False,
        'properties': {'switchResult': {}, 'localParams': {'type': 'array'}, 'resourceList': {'type': 'array'}},
    },
    'PYTHON': {
        'type': 'object', 'required': ['rawScript'], 'additionalProperties': False,
        'properties': {'rawScript': {'type': 'string'}, 'localParams': {'type': 'array'},
                       'resourceList': {'type': 'array'}},
    },
    'SHELL': {
        'type': 'object', 'required': ['rawScript'], 'additionalProperties': False,
        'properties': {'rawScript': {'type': 'string'}, 'localParams': {'type': 'array'},
                       'resourceList': {'type': 'array'}},
    },
    'SQL': {
        'type': 'object', 'required': ['type', 'datasource', 'sqlType', 'sql'], 'additionalProperties': False,
        'properties': {
            'type': {'type': 'string'}, 'datasource': {'type': 'integer'},
            'sqlType': {'type': 'string', 'enum': ['0', '1']}, 'sql': {'type': 'string'},
            'localParams': {'type': 'array'}, 'preStatements': {'type': 'array', 'items': {'type': 'string'}},
            'postStatements': {'type': 'array', 'items': {'type': 'string'}},
            'resourceList': {'type': 'array'}, 'displayRows': {'type': 'integer'},
        },
    },
    'SUB_PROCESS': {
        'type': 'object', 'required': ['processDefinitionCode'], 'additionalProperties': False,
        'properties': {
            'processDefinitionCode': {'type': 'integer'}, 'processDefinitionVersion': {'type': 'integer'},
            'localParams': {'type': 'array'}, 'resourceList': {'type': 'array'},
            'runMode': {'type': 'string'}, 'varPool': {'type': 'array'},
        },
    },
    'SPARK': {
        'type': 'object', 'required': ['mainArgs', 'mainClass', 'deployMode'], 'additionalProperties': True,
        'properties': {
            'mainArgs': {'type': 'string'}, 'mainClass': {'type': 'string'},
            'deployMode': {'type': 'string'}, 'mainJar': {'type': 'object'},
            'driverCores': {'type': 'integer'}, 'driverMemory': {'type': 'string'},
            'numExecutors': {'type': 'integer'}, 'executorCores': {'type': 'integer'},
            'executorMemory': {'type': 'string'}, 'appName': {'type': 'string'},
            'yarnQueue': {'type': 'string'}, 'others': {'type': 'string'},
            'programType': {'type': 'string'}, 'rawScript': {'type': 'string'},
            'resourceList': {'type': 'array'}, 'sqlExecutionType': {'type': 'string'},
            'localParams': {'type': 'array'},
        },
    },
}


def _task_registry() -> TaskTypeRegistry:
    return TaskTypeRegistry(VERIFIED_DS_VERSION, [
        TaskTypeContract(VERIFIED_DS_VERSION, kind, schema, verification='verified', write_enabled=True,
                         writable_paths=('taskParams',))
        for kind, schema in _TASK_PARAM_SCHEMAS.items()
    ])


def remap_switch(params: dict, mapping: dict, outgoing: set[str]) -> dict:
    """只替换直连分支编号，保留条件、顺序及默认分支。"""
    if not isinstance(mapping, dict) or any(not isinstance(k, str) or not k.isdecimal()
            or not isinstance(v, str) or not v.isdecimal() for k, v in mapping.items()):
        raise ToolError("SWITCH 映射必须是任务编号字符串")
    result = json.loads(json.dumps(params))
    switch = result.get("switchResult")
    encoded = isinstance(switch, str)
    if encoded:
        switch = json.loads(switch)
    if not isinstance(switch, dict) or not isinstance(switch.get("dependTaskList", []), list):
        raise ToolError("SWITCH 分支结构无效")
    targets = set()
    for branch in [switch, *switch.get("dependTaskList", [])]:
        if not isinstance(branch, dict) or "nextNode" not in branch:
            raise ToolError("SWITCH 分支缺少 nextNode")
        original = branch["nextNode"]
        values = original if isinstance(original, list) else [original]
        rewritten = []
        for value in values:
            code = mapping.get(str(value), str(value))
            if code not in outgoing:
                raise ToolError("SWITCH 目标不在直接下游中")
            targets.add(code)
            rewritten.append(int(code) if isinstance(value, int) else code)
        branch["nextNode"] = rewritten if isinstance(original, list) else rewritten[0]
    if targets != outgoing:
        raise ToolError("SWITCH 目标与直接下游不一致")
    result["switchResult"] = json.dumps(switch, ensure_ascii=False) if encoded else switch
    return result


def task_by_code_key(tasks: list[dict]) -> dict[str, dict]:
    return {str(task.get('code')): task for task in tasks}


def validate_task_params(task_type: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        _task_registry().validate_write(task_type, params)
    except TaskTypeError as exc:
        raise ToolError(f'{task_type} task_params 校验失败：{exc}') from exc
    if task_type == 'DEPENDENT':
        params = {**params, 'dependence': json.dumps(dependent_params(params['dependence']), ensure_ascii=False)}
    if task_type in ('DEPENDENT', 'SWITCH') and (params.get('localParams') or params.get('resourceList')):
        raise ToolError('DEPENDENT 和 SWITCH 暂不支持非空 localParams 或 resourceList')
    if task_type == 'PYTHON' and (not params['rawScript'].strip() or len(params['rawScript']) > 65536):
        raise ToolError('PYTHON rawScript 必须为 1–65536 字符的非空脚本')
    if task_type == 'SQL' and (not params['sql'].strip() or params['datasource'] <= 0):
        raise ToolError('SQL task_params.sql 不能为空，datasource 必须为正整数')
    if task_type == 'SUB_PROCESS' and (params['processDefinitionCode'] <= 0 or
                                       ('processDefinitionVersion' in params and params['processDefinitionVersion'] <= 0)):
        raise ToolError('SUB_PROCESS processDefinitionCode/processDefinitionVersion 必须为正整数')
    return json.loads(json.dumps(params, ensure_ascii=False))


def task_params_for_step(step: Step) -> dict[str, Any]:
    if step.task_type == 'SHELL':
        if not step.command or not step.command.strip() or step.task_params is not None:
            raise ToolError('SHELL 步骤必须提供 command，且不能同时提供 task_params')
        params = {'rawScript': step.command, 'localParams': [], 'resourceList': []}
    else:
        if step.command is not None or not isinstance(step.task_params, dict):
            raise ToolError(f'{step.task_type} 步骤必须通过 task_params 配置，不能使用 SHELL command')
        params = step.task_params
    checked = validate_task_params(step.task_type, params)
    if step.task_type == 'SPARK':
        # Creating a new task is stricter than preserving fields of an existing task.
        program = checked.get('programType')
        jar = checked.get('mainJar', {})
        filename = jar.get('resourceName')
        if (set(checked) - set(_TASK_PARAM_SCHEMAS['SPARK']['properties']) or
                program not in ('JAVA', 'SCALA', 'PYTHON') or checked['deployMode'] not in ('client', 'cluster') or
                not isinstance(filename, str) or not filename.startswith(('/', 'hdfs://', 's3a://')) or
                '..' in filename.split('/') or not filename.endswith('.py' if program == 'PYTHON' else '.jar') or
                set(jar) - {'id', 'resourceName'} or ('id' in jar and (type(jar['id']) is not int or jar['id'] <= 0)) or
                (program != 'PYTHON' and not checked['mainClass'].strip()) or
                any(checked.get(key) for key in ('rawScript', 'sqlExecutionType', 'others'))):
            raise ToolError('SPARK 创建仅支持文件型 JAVA/SCALA/PYTHON 和明确的 mainJar.resourceName、deployMode、mainClass')
        spark_limits(checked)
    if step.task_type in ('SPARK', 'PYTHON'):
        from app.ds.resource_refs import parse_references
        try:
            refs = parse_references({'taskParams': checked})
        except ValueError:
            raise ToolError('任务资源引用格式无效') from None
        if refs.id_only:
            raise ToolError('创建任务须提供资源完整路径')
    return checked


class Schedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    crontab: str = Field(min_length=1, max_length=120)
    timezone: str
    startTime: str | None = None
    endTime: str | None = None

    def fields(self, current):
        try:
            zone = ZoneInfo(self.timezone)
            start = self.startTime or current.get('startTime') or datetime.now(zone).strftime('%Y-%m-%d %H:%M:%S')
            end = self.endTime or '2099-12-31 23:59:59'
            for text in (start, end):
                date = datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
                if date.strftime('%Y-%m-%d %H:%M:%S') != text:
                    raise ValueError
            if start >= end or end <= datetime.now(zone).strftime('%Y-%m-%d %H:%M:%S'):
                raise ValueError
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ToolError('时区或调度有效期无效') from exc
        return dict(crontab=quartz(self.crontab), timezoneId=self.timezone, startTime=start, endTime=end)


def quartz(value):
    fields = value.upper().split()
    if len(fields) == 5:
        minute, hour, day, month, week = fields
        if week != '*':
            if day != '*' or not re.fullmatch(r'[0-7](?:[-,][0-7])*', week):
                raise ToolError('此星期规则请使用 Quartz 表达式')
            week = re.sub(r'\d', lambda m: str(int(m[0]) % 7 + 1), week)
            day = '?'
        else:
            week = '?'
        fields = ['0', minute, hour, day, month, week]
    if len(fields) not in (6, 7) or (fields[3] == '?') == (fields[5] == '?'):
        raise ToolError('请使用五段 Cron 或六至七段 Quartz 表达式')
    if len(fields) == 6:
        fields.append('*')
    for index, (field, low, high) in enumerate(zip(fields, (0, 0, 0, 1, 1, 1, 1970), (59, 59, 23, 31, 12, 7, 2199))):
        if index in (3, 5) and field == '?':
            continue
        if index == 5:
            for i, short in enumerate('SUN MON TUE WED THU FRI SAT'.split(), 1):
                field = field.replace(short, str(i))
        for part in field.split(','):
            match = re.fullmatch(r'(?:\*|(\d+)(?:-(\d+))?)(?:/([1-9]\d*))?', part)
            if not match or any(n and not low <= int(n) <= high for n in match.groups()[:2]) or int(match[3] or 1) > high:
                raise ToolError('Cron 字段无效或超出支持范围')
    return ' '.join(fields)


async def pages(fetch, key):
    return await collect(fetch, key=key, page_size=100, max_pages=50, keys=('totalList',))


def _require_explicit_repin(before: dict, patch: dict) -> None:
    if ('processDefinitionVersion' in before and 'processDefinitionCode' in patch
            and patch['processDefinitionCode'] != before.get('processDefinitionCode')
            and 'processDefinitionVersion' not in patch):
        raise ToolError('SUB_PROCESS 更换已固定版本的目标时必须显式指定 processDefinitionVersion')


def _subprocess_params(task: dict) -> dict:
    params = task.get('taskParams')
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            raise ToolError('SUB_PROCESS 参数不是有效 JSON') from None
    if not isinstance(params, dict):
        raise ToolError('SUB_PROCESS 参数无效')
    return params


async def _verify_children(client, project: str, owner: str, bindings: list[dict], *, check_graph=False) -> dict[str, dict]:
    """Validate final target/version pairs. Rebuild the read cache for each pre-dispatch check."""
    pins = {}
    for params in bindings:
        code = params.get('processDefinitionCode')
        if type(code) is not int or not 1 <= code < 2**63:
            raise ToolError('SUB_PROCESS 目标编号无效')
        version = params.get('processDefinitionVersion')
        if 'processDefinitionVersion' in params and (type(version) is not int or not 1 <= version < 2**31):
            raise ToolError('SUB_PROCESS 目标工作流版本无效')
        key = str(code)
        if version is not None and pins.get(key) not in (None, version):
            raise ToolError('SUB_PROCESS 同一目标存在不一致的版本绑定')
        pins[key] = version or pins.get(key)
    targets = {}
    pending = list(pins)
    seen = set()
    while pending:
        code = pending.pop()
        if code == owner:
            raise ToolError('SUB_PROCESS 引用将形成循环')
        if code in seen:
            continue
        if not re.fullmatch('[1-9][0-9]{0,18}', code):
            raise ToolError('SUB_PROCESS 目标编号无效')
        seen.add(code)
        try:
            doc = (await client.get_workflow_definition(project, code))['data']
            target = doc['processDefinition']
            if str(target.get('code')) != code or str(target.get('projectCode')) != project:
                raise ToolError('SUB_PROCESS 目标工作流不属于当前项目')
            targets[code] = target
            pin = pins.get(code)
            if pin is not None:
                if target.get('releaseState') != 'ONLINE' or str(target.get('version')) != str(pin):
                    raise ToolError('SUB_PROCESS 只能绑定同项目当前 ONLINE 版本')
                versions = await pages(lambda n: client.list_workflow_versions(project, code, n, 100), 'version')
                if any(str(row.get('code')) != code or str(row.get('projectCode', project)) != project
                       for row in versions):
                    raise ToolError('SUB_PROCESS 版本历史身份不匹配')
                if not any(str(row['version']) == str(pin) for row in versions):
                    raise ToolError('SUB_PROCESS 目标版本不在完整版本历史中，拒绝绑定')
            if check_graph:
                if not isinstance(doc['taskDefinitionList'], list):
                    raise ToolError('子流程依赖无法完整核验')
                for task in doc['taskDefinitionList']:
                    kind = task.get('taskType')
                    if not isinstance(kind, str) or not kind:
                        raise ToolError('子流程依赖缺少任务类型，拒绝写入')
                    if kind == 'SUB_PROCESS':
                        pending.append(str(_subprocess_params(task)['processDefinitionCode']))
        except (DSClientError, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ToolError('SUB_PROCESS 目标工作流或子流程依赖无法完整核验') from exc
    return targets


async def verify_subprocess_bindings(client, project_code: str, definition_code: str,
                                     current: dict, proposed: dict) -> None:
    """Validate child bindings in a full definition preview, without any write."""
    if not all(isinstance(doc.get('taskDefinitionList', []), list) for doc in (current, proposed)):
        raise ToolError('子流程预览缺少有效的任务列表')
    previous = {str(t.get('code')): t for t in current.get('taskDefinitionList', [])
                if isinstance(t, dict) and t.get('taskType') == 'SUB_PROCESS'}
    bindings = []
    for task in proposed.get('taskDefinitionList', []):
        if not isinstance(task, dict) or task.get('taskType') != 'SUB_PROCESS':
            continue
        params = _subprocess_params(task)
        old = previous.get(str(task.get('code')))
        if old is not None:
            before = _subprocess_params(old)
            if 'processDefinitionVersion' in before and 'processDefinitionVersion' not in params:
                raise ToolError('SUB_PROCESS 预览不允许隐式解除固定版本')
        bindings.append(params)
    await _verify_children(client, project_code, definition_code, bindings, check_graph=True)
    dependents = [_subprocess_params(task) for task in proposed.get('taskDefinitionList', [])
                  if isinstance(task, dict) and task.get('taskType') == 'DEPENDENT']
    await verify_dependents(client, project_code, definition_code, dependents)


def definition_fields(name, steps, codes, worker, *, description='', global_params=None, timeout=0,
                      execution_type='PARALLEL', task_layout=None):
    if not steps or len(steps) > 100 or len(steps) != len(set(codes)) or len(codes) != len(steps):
        raise ToolError('工作流任务数量或编码无效')
    if len({s.name for s in steps}) != len(steps) or len({s.id for s in steps}) != len(steps):
        raise ToolError('任务名称或标识重复')
    if not isinstance(description, str) or not isinstance(timeout, int) or timeout < 0 or execution_type not in {'PARALLEL', 'SERIAL'}:
        raise ToolError('工作流说明、timeout 或 executionType 无效')
    workflow_params = global_params or []
    if not isinstance(workflow_params, list):
        raise ToolError('global_params 必须为数组')
    seen_props = set()
    for item in workflow_params:
        if (not isinstance(item, dict) or set(item) != {'prop', 'value', 'direct', 'type'}
                or not isinstance(item.get('prop'), str) or not item['prop'].strip()
                or not isinstance(item.get('value'), str) or item.get('direct') not in {'IN', 'OUT'}
                or not isinstance(item.get('type'), str) or not item['type'].strip()):
            raise ToolError('global_params 项必须包含 prop/value/direct/type 且类型有效')
        if re.search(r'pass|token|secret|credential|private.?key', item['prop'], re.IGNORECASE):
            raise ToolError('global_params 禁止包含凭据类参数名')
        if item['prop'] in seen_props:
            raise ToolError('global_params prop 不能重复')
        seen_props.add(item['prop'])
    mapping, levels, tasks, edges, locations = {}, {}, [], [], []
    for step, raw in zip(steps, codes):
        if not step.name.strip() or not re.fullmatch('[1-9][0-9]*', str(raw)):
            raise ToolError('缺少任务名称或任务编码')
        if len(set(step.dependencies)) != len(step.dependencies) or not set(step.dependencies) <= mapping.keys():
            raise ToolError('任务需要按依赖排序，且上游不可重复或缺失')
        code = int(raw)
        layer = 1 + max((levels[d] for d in step.dependencies), default=-1)
        locations.append(dict(taskCode=code, x=100 + 500 * layer, y=100 + 180 * list(levels.values()).count(layer)))
        levels[step.id] = layer
        mapping[step.id] = code
        task_params = task_params_for_step(step)
        tasks.append(dict(code=code, name=step.name, taskType=step.task_type,
                          taskParams=json.dumps(task_params, ensure_ascii=False),
                          taskPriority='MEDIUM', workerGroup=worker or 'default', flag='YES',
                          # DS 3.2 的 transformTask 未做空值检查便调用 getIsCache().getCode()。
                          isCache='NO', taskExecuteType='BATCH', description=step.description,
                          failRetryTimes=step.fail_retry_times, failRetryInterval=step.fail_retry_interval,
                          timeoutFlag='CLOSE', timeoutNotifyStrategy='WARN', timeout=0,
                          environmentCode=step.environment_code, delayTime=0, cpuQuota=-1, memoryMax=-1))
        for pre in [mapping[d] for d in step.dependencies] or [0]:
            edges.append(dict(preTaskCode=pre, postTaskCode=code, preTaskVersion=0 if not pre else 1,
                              postTaskVersion=1, conditionType='NONE', conditionParams={}, name=''))
    # Resolve branch IDs only after the downstream task codes exist.
    for step, task in zip(steps, tasks):
        if step.task_type == 'SWITCH':
            direct = {s.id: mapping[s.id] for s in steps if step.id in s.dependencies}
            params = json.loads(task['taskParams'])
            params['switchResult'] = json.dumps(switch_params(params['switchResult'], direct), ensure_ascii=False)
            task['taskParams'] = json.dumps(params, ensure_ascii=False)
    if task_layout is not None:
        if not isinstance(task_layout, dict) or set(task_layout) != set(mapping):
            raise ToolError('任务坐标必须与任务标识一一对应')
        locations = []
        for step in steps:
            point = task_layout.get(step.id)
            if (not isinstance(point, dict) or set(point) != {'x', 'y'}
                    or any(type(point.get(axis)) is not int or abs(point[axis]) > 100000 for axis in ('x', 'y'))):
                raise ToolError('任务坐标无效')
            locations.append(dict(taskCode=mapping[step.id], x=point['x'], y=point['y']))
        if len({(point['x'], point['y']) for point in locations}) != len(locations):
            raise ToolError('任务坐标重复')
    return dict(name=name, description=description, locations=json.dumps(locations),
                taskDefinitionJson=json.dumps(tasks, ensure_ascii=False),
                taskRelationJson=json.dumps(edges, ensure_ascii=False),
                globalParams=json.dumps(workflow_params, ensure_ascii=False), timeout=timeout, executionType=execution_type)


def verify_definition(data, fields):
    def unpack(value):
        return json.loads(value) if isinstance(value, str) else value

    def canonical(value):
        return json.dumps(unpack(value), sort_keys=True, ensure_ascii=False, separators=(',', ':'))

    def tasks(rows):
        return sorted((int(t['code']), t['name'], t['taskType'], t['workerGroup'],
                       canonical(t['taskParams']), t.get('isCache'), t.get('taskExecuteType'),
                       t.get('description') or '', int(t['environmentCode']), int(t['failRetryTimes']),
                       int(t['failRetryInterval'])) for t in rows)

    def edges(rows):
        return sorted((int(t['preTaskCode']), int(t['postTaskCode'])) for t in rows)

    root = data['processDefinition']
    root_params = root.get('globalParams') or '[]'
    if tasks(data['taskDefinitionList']) != tasks(unpack(fields['taskDefinitionJson'])):
        raise ToolError('工作流任务回读不一致')
    if edges(data['processTaskRelationList']) != edges(unpack(fields['taskRelationJson'])):
        raise ToolError('工作流依赖回读不一致')
    if unpack(root.get('locations') or '[]') != unpack(fields['locations']):
        raise ToolError('工作流布局回读不一致')
    if unpack(root_params) != unpack(fields['globalParams']):
        raise ToolError('工作流全局参数回读不一致')
    if (root.get('description') or '') != fields['description'] or int(root.get('timeout') or 0) != fields['timeout']:
        raise ToolError('工作流说明或 timeout 回读不一致')
    if (root.get('executionType') or 'PARALLEL') != fields['executionType']:
        raise ToolError('工作流 executionType 回读不一致')


class Deployment:
    def __init__(self, client, sessions, tool, project, code, name, version, key):
        self.client, self.sessions = client, sessions
        self.tool, self.project, self.code, self.name, self.version, self.key = tool, project, code, name, version, key
        self.job_id = None
        self.scope = None
        self.operations = []
        self.instance_count = 0
        self.definition_digest = ""
        self.approved_definition = ""
        self.dispatch_error = None
        self.result_instance_id = None
        self.result_trigger_code = None
        self.rollback_version = None
        self.expected_version = None
        self.paused_id = ""
        self.pause_digest = ""

    def pin_pause(self, instance_id: str) -> None:
        if not instance_id:
            return
        if (self.tool not in {"offline_workflow", "release_workflow", "update_workflow_offline", "set_schedule_state", "start_workflow"}
                or not self.version.isdecimal() or not re.fullmatch(r"[1-9][0-9]*", instance_id)):
            raise ToolError("维护暂停实例需要明确版本和有效实例 ID")
        self.paused_id = instance_id

    async def _check_pause(self, row: dict) -> None:
        payload = await self.client.list_instance_tasks(self.project, self.code, self.paused_id)
        data = payload["data"]
        tasks = data.get("taskList") if isinstance(data, dict) else data
        if not isinstance(tasks, list) or not tasks or (isinstance(data, dict) and
                int(data.get("total", len(tasks))) != len(tasks)):
            raise ToolError("暂停实例任务列表不完整")
        states = {}
        for task in tasks:
            task_id = str(task.get("id", ""))
            if (not task_id.isdecimal() or task_id in states or
                    str(task.get("processInstanceId")) != self.paused_id or
                    task.get("state") not in {"SUCCESS", "PAUSE"}):
                raise ToolError("暂停实例存在运行中或未核实的任务")
            states[task_id] = task["state"]
        if "PAUSE" not in states.values() or not row.get("runTimes"):
            raise ToolError("暂停实例缺少暂停任务或运行次数")
        digest = request_digest([self.paused_id, row["runTimes"], states])
        if self.pause_digest and self.pause_digest != digest:
            raise ToolError("暂停实例任务状态变化")
        self.pause_digest = digest

    async def definition(self):
        data = (await self.client.get_workflow_definition(self.project, self.code))['data']
        root = data['processDefinition']
        if (str(root['projectCode']) != self.project or str(root['code']) != self.code or
                root['name'] != self.name or not root['id'] or root['releaseState'] not in ('ONLINE', 'OFFLINE') or
                not root['version'] or
                (self.version and self.expected_version != 'rollback' and str(root['version']) != self.version)):
            raise ToolError('工作流身份、版本或状态不匹配')
        return data

    async def find(self):
        rows = await pages(lambda n: self.client.list_workflow_definitions(self.project, n, 100), 'code')
        found = [row for row in rows if row.get('name') == self.name]
        if len(found) > 1:
            raise ToolError('工作流重名')
        return str(found[0]['code']) if found else None

    async def snapshot(self):
        data = await self.definition()
        self.definition_digest = request_digest(data)
        root = data['processDefinition']
        instances = await pages(lambda n: self.client.list_workflow_instances(self.project, self.code, n, 100), 'id')
        self.instance_count = len(instances)
        paused = False
        for row in instances:
            if self.paused_id and str(row['id']) == self.paused_id:
                if row['state'] != 'PAUSE' or str(row['processDefinitionCode']) != self.code:
                    raise ToolError('指定实例仍是活动实例或归属不匹配')
                await self._check_pause(row)
                paused = True
                continue
            if str(row['processDefinitionCode']) != self.code or row['state'] not in {'SUCCESS', 'FAILURE', 'FAILED', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED'}:
                raise ToolError('存在活动实例或实例身份、状态未知')
        if self.paused_id and not paused:
            raise ToolError('未找到指定暂停实例')
        schedules = await pages(lambda n: self.client.list_schedules(self.project, str(root['id']), n, 100, self.code), 'id')
        if len(schedules) > 1:
            raise ToolError('一个工作流存在多条定时，拒绝自动变更')
        for row in schedules:
            if (str(row['processDefinitionCode']) != self.code or row['releaseState'] not in ('ONLINE', 'OFFLINE') or
                    (row.get('processDefinitionId') is not None and
                     str(row['processDefinitionId']) != str(root['id']))):
                raise ToolError('调度身份或状态不匹配')
        return root, schedules[0] if schedules else {}

    def authorize(self, request, baseline, actions):
        if self.definition_digest:
            baseline = {**baseline, 'definitionDigest': self.definition_digest}
        if self.paused_id:
            baseline = {**baseline, "pausedInstanceId": self.paused_id, "pauseDigest": self.pause_digest}
        self.approved_definition = self.definition_digest
        with self.sessions() as session:
            job, created = create_job(session, kind=self.tool, idempotency_key=self.key, request=request,
                                      project_code=self.project, workflow_code=self.code, provider_id='mcp')
            if job.cancel_requested:
                raise ToolError('作业已取消')
            if not created and job.status == 'succeeded':
                if actions:
                    raise ToolError('已验收的 DS 状态发生变化，请复核后重新提交变更')
                return False
            digest = request_digest([request, baseline, actions])
            if created:
                transition_job(session, job, status='planning', stage='preflight', expected_revision=job.revision)
                create_change_set(session, job, baseline_digest=request_digest(baseline), proposed_digest=digest,
                                  diff_summary=[{'actions': actions, 'before': baseline}],
                                  structural_issues=[], task_types_verified=True)
            elif job.status == 'approval_required':
                raise ToolError(f'历史待审批作业不会自动执行；请人工核对作业 {job.id}')
            else:
                raise ToolError('已有未决作业，请先核对 DS 状态，禁止重发')
            transition_job(session, job, status='executing', stage='deploy', expected_revision=job.revision)
            self.job_id = job.id
            self.operations = [op for _, op in actions]
            session.commit()
        return True

    async def send(self, operation, fields, target=''):
        if self.definition_digest != self.approved_definition:
            raise ToolError('写入前工作流内容变化，审批基线失效')
        if not self.operations or self.operations.pop(0) != operation:
            raise ToolError('写入动作与审批不一致')
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            if job.status != 'executing' or job.cancel_requested:
                raise ToolError('作业已停止')
            record_tool_call(session, job_id=job.id, tool_name='dolphinscheduler_' + self.tool,
                             operation_id=operation, request=fields, outcome='dispatched', ds_object_id=target or None)
            session.commit()
        try:
            if operation == 'switchProcessDefinitionVersion':
                response = await self.client.switch_workflow_version(self.project, self.code, self.rollback_version)
            else:
                response = await self.client.deploy_operation(operation, self.project, target, fields)
        except DSClientError as exc:
            self.dispatch_error = exc.code
            raise
        return response.get('data')

    def finish(self, ok, error_code=None):
        if not self.job_id:
            return
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            calls = session.scalars(select(ToolCall).where(
                ToolCall.job_id == job.id, ToolCall.outcome == 'dispatched')).all()
            if ok:
                status, stage = 'succeeded', 'verified'
            elif calls:
                status, stage = 'reconcile_required', 'readback_required'
            else:
                status, stage = 'failed', 'stopped_before_dispatch'
            for call in calls:
                call.outcome = 'verified' if ok else 'reconcile_required'
                call.finished_at = now()
                if not ok:
                    call.error_code = self.dispatch_error or error_code or 'readback_failed'
                if call.operation_id == 'createProcessDefinition' and self.code:
                    call.ds_object_id = self.code
                if call.operation_id == 'startProcessInstance' and self.result_trigger_code:
                    call.ds_object_id = self.result_trigger_code
            job.ds_instance_id = self.result_instance_id
            job.workflow_code = self.code
            transition_job(session, job, status=status, stage=stage, expected_revision=job.revision)
            session.commit()
        self.job_id = None

    async def offline(self):
        self.check_scope("")
        root, schedule = await self.snapshot()
        if schedule and schedule["releaseState"] != "OFFLINE":
            raise ToolError("请先停用调度再下线工作流")
        if root["releaseState"] == "OFFLINE":
            return self.result(root)
        op = "releaseProcessDefinition"
        await self.client.check_deployment_contract(op, {"releaseState"})
        baseline = dict(id=root["id"], version=root["version"], releaseState=root["releaseState"],
                        scheduleDigest=request_digest(schedule))
        self.authorize(self.request(releaseState="OFFLINE"), baseline, [("definition.offline", op)])
        if await self.snapshot() != (root, schedule):
            raise ToolError("工作流下线前基线变化")
        await self.send(op, {"releaseState": "OFFLINE"}, self.code)
        after, current = await self.snapshot()
        if after["releaseState"] != "OFFLINE" or after["id"] != root["id"] or current != schedule:
            raise ToolError("工作流下线或调度基线回读异常")
        self.finish(True)
        return self.result(after)

    async def disable(self, worker, tenant, creation_key):
        self.check_scope(creation_key)
        root, current = await self.snapshot()
        if root['releaseState'] != 'ONLINE':
            raise ToolError('工作流未发布，拒绝停用调度')
        if not current or current.get('releaseState') != 'ONLINE':
            return root, current
        base = {key: root[key] for key in ('id', 'version', 'releaseState')}
        base['scheduleDigest'] = request_digest(current)
        actions = [('schedule.offline', 'offlineSchedule')]
        await self.client.check_deployment_contract('offlineSchedule', set())
        self.authorize(self.request(), base, actions)
        schedule_id = str(current['id'])
        if await self.snapshot() != (root, current):
            raise ToolError('调度下线前基线变化')
        await self.send('offlineSchedule', {}, schedule_id)
        after, row = await self.snapshot()
        if (after['releaseState'] != 'ONLINE' or str(row.get('id')) != schedule_id or
                row.get('releaseState') != 'OFFLINE'):
            raise ToolError('调度下线回读不一致')
        self.finish(True)
        return after, row

    def result(self, root, schedule=None):
        if self.operations:
            raise ToolError('计划动作尚未完成')
        return dict(verified=True, projectCode=self.project, definitionCode=self.code,
                    workflowName=self.name, version=str(root['version']), releaseState=root['releaseState'],
                    schedule=schedule)

    def request(self, **options):
        return dict(tool=self.tool, project=self.project, code=self.code, name=self.name,
                    version=self.version, **options)

    async def create(self, steps, worker, *, description='', global_params=None, timeout=0,
                     execution_type='PARALLEL', task_layout=None):
        self.scope = self.name
        request = self.request(steps=[s.model_dump() for s in steps], worker=worker, description=description,
                               global_params=global_params or [], timeout=timeout, execution_type=execution_type,
                               task_layout=task_layout)
        fields = definition_fields(self.name, steps, list(range(1, len(steps)+1)), worker,
                                   description=description, global_params=global_params,
                                   timeout=timeout, execution_type=execution_type, task_layout=task_layout)
        if validate_definition_structure({
                'taskDefinitionList': json.loads(fields['taskDefinitionJson']),
                'processTaskRelationList': json.loads(fields['taskRelationJson'])}):
            raise ToolError('待创建工作流 DAG 结构异常，拒绝创建')
        dependents = [step.task_params for step in steps if step.task_type == 'DEPENDENT']
        await verify_dependents(self.client, self.project, self.code, dependents)
        children = [step.task_params for step in steps if step.task_type == 'SUB_PROCESS']
        await _verify_children(self.client, self.project, self.code, children)
        await self.client.check_deployment_contract('genTaskCodeList', {'genNum'})
        await self.client.check_deployment_contract('createProcessDefinition', set(fields))
        existing = await self.find()
        if existing:
            with self.sessions() as session:
                job = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == self.key))
                if (not job or job.status != 'succeeded' or job.workflow_code != existing or
                        job.request_digest != request_digest(request)):
                    raise ToolError('同名工作流已存在，拒绝覆盖。可选择复用已有工作流')
            self.code = existing
            data = await self.definition()
            if data['processDefinition']['releaseState'] != 'OFFLINE':
                raise ToolError('同名工作流状态已变化，要求 OFFLINE')
            codes = {t['name']: t['code'] for t in data['taskDefinitionList']}
            verify_definition(data, definition_fields(self.name, steps, [codes[s.name] for s in steps], worker,
                                                       description=description, global_params=global_params,
                                                       timeout=timeout, execution_type=execution_type, task_layout=task_layout))
            return {**self.result(data['processDefinition']), 'created': False}
        self.authorize(request, {'absent': True}, [('definition.create', 'genTaskCodeList'),
                                                   ('definition.create', 'createProcessDefinition')])
        codes = await self.send('genTaskCodeList', {'genNum': len(steps)})
        fields = definition_fields(self.name, steps, codes, worker, description=description,
                                   global_params=global_params, timeout=timeout,
                                   execution_type=execution_type, task_layout=task_layout)
        if await self.find():
            raise ToolError('同名工作流已出现')
        try:
            await _verify_children(self.client, self.project, self.code, children)
            await verify_dependents(self.client, self.project, self.code, dependents)
            created = await self.send('createProcessDefinition', fields)
        except DSClientError:
            try:
                self.code = await self.find() or ''
            except (ToolError, DSClientError, KeyError, TypeError):
                pass
            raise
        self.code = await self.find()
        if not self.code or not isinstance(created, dict) or str(created.get('code')) != self.code:
            raise ToolError('新建工作流身份回读失败')
        data = await self.definition()
        root = data['processDefinition']
        if root['releaseState'] != 'OFFLINE':
            raise ToolError('新建工作流未处于 OFFLINE')
        verify_definition(data, fields)
        self.finish(True)
        return {**self.result(root), 'created': True}

    async def _get_task_detail(self, task_code: str) -> dict[str, Any]:
        try:
            payload = await self.client.get_task_definition(self.project, task_code)
            detail = payload.get('data')
            if not isinstance(detail, dict):
                raise ToolError('任务详情响应结构无效')
            return detail
        except DSClientError as exc:
            # 当前 DS 3.2 部署对部分任务的 queryTaskDefinitionDetail 返回 50043。
            # 必须与已核验的工作流任务列表交叉检查，不能据此断定任务不存在。
            if exc.code != 'business_error' or exc.message != 'DS API 返回业务错误码 50043':
                raise
        payload = await self.client.get_workflow_tasks(self.project, self.code)
        data = payload.get('data', payload)
        rows = data.get('taskDefinitionList') if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ToolError('工作流任务列表响应结构无效')
        matches = [row for row in rows if isinstance(row, dict) and str(row.get('code')) == task_code]
        if len(matches) != 1:
            raise ToolError('工作流任务列表无法唯一定位目标任务')
        return matches[0]

    async def _verify_task_owner(self, task_code: str, expected: dict) -> None:
        rows = await pages(lambda n: self.client.list_workflow_definitions(self.project, n, 100), 'code')
        owners = []
        for row in rows:
            code = str(row['code'])
            doc = (await self.client.get_workflow_definition(self.project, code))['data']
            identity = doc.get('processDefinition') or {}
            tasks = doc.get('taskDefinitionList')
            if (str(identity.get('code')) != code or str(identity.get('projectCode')) != self.project
                    or not isinstance(tasks, list) or any(not t.get('code') for t in tasks)):
                raise ToolError('无法完整核对任务归属')
            owners.extend(code for t in tasks if str(t['code']) == task_code)
        if owners != [self.code]:
            raise ToolError('目标任务必须唯一归属于所选工作流')
        task = await self._get_task_detail(task_code)
        detail_params = task.get('taskParams')
        if isinstance(detail_params, str):
            try:
                detail_params = json.loads(detail_params)
            except ValueError as exc:
                raise ToolError('任务详情 taskParams 不是有效 JSON') from exc
        baseline_params = expected.get('taskParams')
        if isinstance(baseline_params, str):
            baseline_params = json.loads(baseline_params)
        if (str(task.get('projectCode')) != self.project or
                any(task.get(k) != expected.get(k) for k in
                    ('code', 'version', 'name', 'taskType', 'workerGroup', 'environmentCode'))
                or detail_params != baseline_params):
            raise ToolError('任务详情与工作流版本或参数不一致')

    async def _replace_task_codes_update(self, updates: list[TaskParamsUpdate], root: dict, schedule: dict,
                                         data: dict, source_tasks: list[dict], source_relations: list[dict],
                                         replacements: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Replace selected nodes with newly allocated task codes in one DAG update."""
        task_keys = ('id', 'code', 'name', 'version', 'description', 'projectCode', 'userId', 'taskType',
                     'taskParams', 'flag', 'isCache', 'taskPriority', 'workerGroup', 'environmentCode',
                     'failRetryTimes', 'failRetryInterval', 'timeoutFlag', 'timeoutNotifyStrategy', 'timeout',
                     'delayTime', 'resourceIds', 'taskGroupId', 'taskGroupPriority', 'cpuQuota', 'memoryMax',
                     'taskExecuteType', 'dependence')
        old_codes = [str(item.task_code) for item in updates]
        task_by_code = task_by_code_key(source_tasks)
        for task in source_tasks:
            if task['taskType'] == 'SWITCH':
                outgoing = {str(rel['postTaskCode']) for rel in source_relations
                            if str(rel['preTaskCode']) == str(task['code'])}
                if outgoing.intersection(old_codes):
                    raise ToolError('替换将使 SWITCH 分支失效，请保留其直接下游编号')
        await self.client.check_deployment_contract('genTaskCodeList', {'genNum'})
        request = self.request(task_updates=[item.model_dump() for item in updates])
        baseline = {'id': root.get('id'), 'version': root.get('version'), 'releaseState': root.get('releaseState'),
                    'taskCodes': sorted(task_by_code), 'relationCount': len(source_relations),
                    'definitionDigest': request_digest(data), 'schedule': schedule}
        self.authorize(request, baseline, [('definition.update', 'genTaskCodeList'),
                                            ('definition.update', 'updateProcessDefinition')])
        latest, latest_schedule = await self.snapshot()
        if (latest.get('version') != root.get('version') or latest.get('releaseState') != 'OFFLINE'
                or latest_schedule != schedule or await self.definition() != data):
            raise ToolError('更新前工作流基线变化，停止写入')
        codes = await self.send('genTaskCodeList', {'genNum': len(old_codes)}, '')
        if (not isinstance(codes, list) or len(codes) != len(old_codes)
                or len({str(c) for c in codes}) != len(old_codes)):
            raise ToolError('DS 未返回唯一的新 task code，停止更新')
        code_map = {}
        for old, value in zip(old_codes, codes):
            if isinstance(value, bool) or not str(value).isdecimal() or int(str(value)) < 1:
                raise ToolError('DS 返回的新 task code 无效，停止更新')
            new = str(value)
            if new in task_by_code or new in code_map.values():
                raise ToolError('DS 返回的新 task code 与现有任务冲突，停止更新')
            code_map[old] = new
        task_payloads = []
        for task in source_tasks:
            code = str(task.get('code'))
            payload = {key: task[key] for key in task_keys if key in task}
            if code in code_map:
                payload.pop('id', None)
                payload['code'] = int(code_map[code])
                payload['version'] = 1
                payload['taskParams'] = replacements[code]
            if not isinstance(payload.get('taskParams'), str):
                payload['taskParams'] = json.dumps(payload['taskParams'], ensure_ascii=False)
            task_payloads.append(payload)
        next_definition_version = int(root.get('version', 0)) + 1
        relation_keys = ('name', 'processDefinitionVersion', 'projectCode', 'processDefinitionCode',
                         'preTaskCode', 'preTaskVersion', 'postTaskCode', 'postTaskVersion',
                         'conditionType', 'conditionParams')
        relation_payloads = []
        for relation in source_relations:
            item = {key: relation[key] for key in relation_keys if key in relation}
            item['processDefinitionVersion'] = next_definition_version
            for old, new in code_map.items():
                if str(item.get('preTaskCode')) == old:
                    item['preTaskCode'] = int(new)
                    item['preTaskVersion'] = 1
                if str(item.get('postTaskCode')) == old:
                    item['postTaskCode'] = int(new)
                    item['postTaskVersion'] = 1
            if isinstance(item.get('conditionParams'), (dict, list)):
                item['conditionParams'] = json.dumps(item['conditionParams'], ensure_ascii=False)
            relation_payloads.append(item)
        process_definition = data['processDefinition']
        global_params = process_definition.get('globalParams') or '[]'
        if not isinstance(global_params, str):
            global_params = json.dumps(global_params, ensure_ascii=False)
        locations_value = process_definition.get('locations') or '[]'
        locations = json.loads(locations_value) if isinstance(locations_value, str) else locations_value
        if not isinstance(locations, list):
            raise ToolError('工作流节点坐标无效，拒绝更新')
        remapped_locations = []
        seen = set()
        for item in locations:
            if not isinstance(item, dict) or str(item.get('taskCode')) not in task_by_code:
                raise ToolError('工作流节点坐标包含未知任务，拒绝更新')
            updated_item = dict(item)
            old = str(updated_item.get('taskCode'))
            if old in code_map:
                updated_item['taskCode'] = int(code_map[old])
            key = str(updated_item['taskCode'])
            if key in seen:
                raise ToolError('替换后工作流坐标重复，拒绝更新')
            seen.add(key)
            remapped_locations.append(updated_item)
        if seen != set(task_by_code) - set(old_codes) | set(code_map.values()):
            raise ToolError('工作流节点坐标缺少目标任务，拒绝更新')
        fields = {
            'name': process_definition['name'],
            'description': process_definition.get('description') or '',
            'globalParams': global_params,
            'locations': json.dumps(remapped_locations, ensure_ascii=False),
            'timeout': int(process_definition.get('timeout') or 0),
            'taskRelationJson': json.dumps(relation_payloads, ensure_ascii=False),
            'taskDefinitionJson': json.dumps(task_payloads, ensure_ascii=False),
            'executionType': process_definition.get('executionType') or 'PARALLEL',
        }
        await self.client.check_deployment_contract('updateProcessDefinition', set(fields))
        try:
            if await self.snapshot() != (root, schedule):
                raise ToolError('替换任务前工作流或调度变化')
            children = [replacements[item.task_code] for item in updates if item.task_type == 'SUB_PROCESS']
            await _verify_children(self.client, self.project, self.code, children, check_graph=True)
            result = await self.send('updateProcessDefinition', fields, self.code)
        except DSClientError as exc:
            try:
                observed = (await self.client.get_workflow_definition(self.project, self.code))['data']
                state = '定义未变' if observed == data else '定义有变更'
            except (DSClientError, KeyError, TypeError):
                state = '定义回读失败'
            raise ToolError(f'任务代码替换未确认（{exc.code}：{exc.message}），{state}，请核对调度，禁止自动重发') from exc
        reread = await self.client.get_workflow_definition(self.project, self.code)
        after = reread.get('data', reread)
        after_root = after.get('processDefinition') or {}
        after_tasks = after.get('taskDefinitionList') or []
        after_relations = after.get('processTaskRelationList') or []
        expected_codes = (set(task_by_code) - set(old_codes)) | set(code_map.values())
        if (str(after_root.get('code')) != self.code or after_root.get('releaseState') != 'OFFLINE'
                or int(after_root.get('version', 0)) != int(root.get('version', 0)) + 1
                or len(after_tasks) != len(source_tasks) or len(after_relations) != len(source_relations)
                or {str(t.get('code')) for t in after_tasks} != expected_codes):
            raise ToolError('任务代码替换写后回读的工作流身份、状态、版本、任务集合或 DAG 数量不一致')
        after_locations = after_root.get('locations') or '[]'
        if isinstance(after_locations, str):
            try:
                after_locations = json.loads(after_locations)
            except ValueError as exc:
                raise ToolError('替换后工作流坐标不是有效 JSON') from exc
        if (str(after_root.get('projectCode')) != self.project or after_root.get('name') != self.name
                or after_locations != remapped_locations
                or (after_root.get('globalParams') or '[]') != (root.get('globalParams') or '[]')
                or (after_root.get('description') or '') != (root.get('description') or '')
                or int(after_root.get('timeout') or 0) != int(root.get('timeout') or 0)
                or (after_root.get('executionType') or 'PARALLEL') != (root.get('executionType') or 'PARALLEL')):
            raise ToolError('任务代码替换后工作流元数据或坐标回读不一致')
        old_to_original = {str(code_map[old]): task_by_code[old] for old in old_codes}
        ignored = {'id', 'code', 'version', 'taskParams', 'userId', 'dependence'}
        for task in after_tasks:
            code = str(task.get('code'))
            if code in old_to_original:
                original = old_to_original[code]
                old = next(old for old, new in code_map.items() if new == code)
                if int(task.get('version', 0)) != 1:
                    raise ToolError('新任务版本回读不一致')
                actual_params = task.get('taskParams')
                if isinstance(actual_params, str):
                    try:
                        actual_params = json.loads(actual_params)
                    except ValueError as exc:
                        raise ToolError('新任务参数不是有效 JSON') from exc
                if actual_params != replacements[old]:
                    raise ToolError('新任务参数回读不一致')
                expected_task = dict(original, code=int(code), version=1, taskParams=replacements[old])
            else:
                expected_task = task_by_code[code]
                # DS 3.2 按参数原文判等，重新序列化可能递增版本。仍须逐字段比对。
                if task.get('version') not in (expected_task['version'], expected_task['version'] + 1):
                    raise ToolError(f'未修改任务 {code} 的版本异常')
                if task.get('taskParams') != expected_task.get('taskParams'):
                    raise ToolError(f'未修改任务 {code} 的参数发生变化')
            if any(task.get(k) != expected_task.get(k) for k in task_keys if k not in ignored | {'version'}):
                raise ToolError(f'任务 {code} 的执行配置回读不一致')
        for expected in relation_payloads:
            actual = next((row for row in after_relations
                           if str(row.get('preTaskCode')) == str(expected.get('preTaskCode'))
                           and str(row.get('postTaskCode')) == str(expected.get('postTaskCode'))), None)
            if actual is None or int(actual.get('processDefinitionVersion', 0)) != next_definition_version:
                raise ToolError('任务代码替换后的依赖关系未找到或版本不一致')
            for key in ('preTaskVersion', 'postTaskVersion'):
                endpoint = str(expected[key.replace('Version', 'Code')])
                version = task_by_code_key(after_tasks)[endpoint]['version'] if endpoint != '0' else 0
                if int(actual.get(key, -1)) != int(version):
                    raise ToolError(f'任务代码替换后的 {key} 不一致')
        for old, new in code_map.items():
            current = await self._get_task_detail(new)
            actual_params = current.get('taskParams')
            if isinstance(actual_params, str):
                try:
                    actual_params = json.loads(actual_params)
                except ValueError as exc:
                    raise ToolError('新任务详情参数不是有效 JSON') from exc
            if str(current.get('code')) != new or actual_params != replacements[old]:
                raise ToolError('新任务详情与请求参数不一致')
        self.version = str(after_root['version'])
        _, after_schedule = await self.snapshot()
        if after_schedule != schedule:
            raise ToolError('任务代码替换意外改变了工作流调度基线')
        self.finish(True)
        return {'result': result, 'definition': after_root,
                'updatedTaskCodes': sorted(code_map.values()),
                'replacedTaskCodes': sorted(old_codes),
                'schedulePreserved': True, 'verified': True}

    async def update_task_params(self, updates: list[TaskParamsUpdate]) -> dict[str, Any]:
        root, schedule = await self.snapshot()
        if root.get('releaseState') != 'OFFLINE':
            raise ToolError('工作流必须先置为 OFFLINE 才能更新任务类型参数')
        if not updates or len({item.task_code for item in updates}) != len(updates):
            raise ToolError('task_updates 不能为空，且 task_code 不能重复')
        data = await self.definition()
        if data['processDefinition'] != root:
            raise ToolError('读取任务时工作流基线变化')
        source_tasks = data.get('taskDefinitionList') or []
        source_relations = data.get('processTaskRelationList')
        if not source_tasks or not isinstance(source_relations, list) or not source_relations:
            raise ToolError('工作流定义缺少任务或依赖，拒绝更新')
        if validate_definition_structure(data):
            raise ToolError('当前 DAG 结构异常，拒绝更新')
        task_by_code = {str(task.get('code')): task for task in source_tasks}
        changed: dict[str, dict[str, Any]] = {}
        for update in updates:
            target = task_by_code.get(update.task_code)
            if target is None or str(target.get('taskType')) != update.task_type:
                raise ToolError(f"任务 {update.task_code} 不存在或类型不匹配")
            allowed = PATCH_FIELDS[update.task_type]
            if not update.patch or not set(update.patch).issubset(allowed):
                raise ToolError(f"{update.task_type} 参数 patch 为空或包含未允许字段")
            raw_params = target.get('taskParams', {})
            if isinstance(raw_params, str):
                try:
                    raw_params = json.loads(raw_params)
                except ValueError as exc:
                    raise ToolError(f"任务 {update.task_code} 的 taskParams 不是有效 JSON") from exc
            if not isinstance(raw_params, dict):
                raise ToolError(f"任务 {update.task_code} 的 taskParams 不是对象")
            if update.task_type == 'SWITCH':
                mapping = update.patch.get('remapTargets')
                outgoing = {str(rel['postTaskCode']) for rel in source_relations
                            if str(rel['preTaskCode']) == update.task_code}
                if len(updates) != 1 or update.recreate_task_code or not self.version or len(update.patch) != 1:
                    raise ToolError('SWITCH 需指定版本并单独更新一个分支配置')
                if 'switchResult' in update.patch:
                    direct = {value: int(value) for value in outgoing}
                    result = switch_params(update.patch['switchResult'], direct)
                    previous = raw_params.get('switchResult')
                    if isinstance(previous, str):
                        previous = json.loads(previous)
                    if (not isinstance(previous, dict) or set(previous) - {'nextNode', 'dependTaskList'}
                            or not isinstance(previous.get('dependTaskList'), list)
                            or any(not isinstance(branch, dict) or set(branch) != {'condition', 'nextNode'}
                                   for branch in previous['dependTaskList']) or previous == result):
                        raise ToolError('SWITCH 原分支包含未知字段或未变更')
                    changed[update.task_code] = {**raw_params, 'switchResult': json.dumps(result, ensure_ascii=False)}
                    continue
                if (not isinstance(mapping, dict) or len(mapping) != 1 or set(mapping) & set(task_by_code)):
                    raise ToolError("仅可修复单个 SWITCH 失效引用")
                changed[update.task_code] = remap_switch(raw_params, mapping, outgoing)
                if changed[update.task_code] == raw_params:
                    raise ToolError("SWITCH 补丁未产生变化")
                continue
            if update.task_type == 'SPARK':
                spark_limits(update.patch)
            if update.task_type == 'DEPENDENT':
                if len(updates) != 1 or update.recreate_task_code or not self.version:
                    raise ToolError('DEPENDENT 仅支持指定版本的单节点原地更新')
                dependent_params(raw_params.get('dependence'))
            next_params = {**raw_params, **update.patch}
            if next_params == raw_params and not update.recreate_task_code:
                raise ToolError('任务补丁未产生变化')
            validated = validate_task_params(update.task_type, next_params)
            if validated == raw_params and not update.recreate_task_code:
                raise ToolError('任务补丁未产生变化')
            if update.task_type == 'SUB_PROCESS':
                _require_explicit_repin(raw_params, update.patch)
            changed[update.task_code] = validated

        dependents = [changed[item.task_code] for item in updates if item.task_type == 'DEPENDENT']
        await verify_dependents(self.client, self.project, self.code, dependents)
        children = [changed[item.task_code] for item in updates if item.task_type == 'SUB_PROCESS']
        await _verify_children(self.client, self.project, self.code, children, check_graph=True)
        task_keys = ('id', 'code', 'name', 'version', 'description', 'projectCode', 'userId', 'taskType',
                     'taskParams', 'flag', 'isCache', 'taskPriority', 'workerGroup', 'environmentCode',
                     'failRetryTimes', 'failRetryInterval', 'timeoutFlag', 'timeoutNotifyStrategy', 'timeout',
                     'delayTime', 'resourceIds', 'taskGroupId', 'taskGroupPriority', 'cpuQuota', 'memoryMax',
                     'taskExecuteType', 'dependence')
        if any(item.recreate_task_code for item in updates):
            if not all(item.recreate_task_code for item in updates):
                raise ToolError('同一批次不能混用原地更新与新 task code 替换')
            return await self._replace_task_codes_update(updates, root, schedule, data,
                                                          source_tasks, source_relations, changed)
        single_task = len(updates) == 1
        task_payloads = []
        for task in source_tasks:
            code = str(task.get('code'))
            payload = {key: task[key] for key in task_keys if key in task}
            if code in changed:
                if not single_task:
                    payload.pop('id', None)
                payload['taskParams'] = changed[code]
                if task['taskType'] == 'DEPENDENT':
                    # DS exposes dependence as a derived getter on taskParams.
                    payload.pop('dependence', None)
            if not isinstance(payload.get('taskParams'), str):
                payload['taskParams'] = json.dumps(payload['taskParams'], ensure_ascii=False)
            task_payloads.append(payload)
        changed_codes = set(changed)
        relation_keys = ('name', 'processDefinitionVersion', 'projectCode', 'processDefinitionCode',
                         'preTaskCode', 'preTaskVersion', 'postTaskCode', 'postTaskVersion',
                         'conditionType', 'conditionParams')
        relation_payloads = []
        next_definition_version = int(root.get('version', 0)) + 1
        for relation in source_relations:
            item = {key: relation[key] for key in relation_keys if key in relation}
            item['processDefinitionVersion'] = next_definition_version
            if item.get('preTaskVersion') is not None and str(item.get('preTaskCode')) in changed_codes:
                item['preTaskVersion'] = int(item['preTaskVersion']) + 1
            if item.get('postTaskVersion') is not None and str(item.get('postTaskCode')) in changed_codes:
                item['postTaskVersion'] = int(item['postTaskVersion']) + 1
            if isinstance(item.get('conditionParams'), (dict, list)):
                item['conditionParams'] = json.dumps(item['conditionParams'], ensure_ascii=False)
            relation_payloads.append(item)
        process_definition = data['processDefinition']
        global_params = process_definition.get('globalParams') or '[]'
        if not isinstance(global_params, str):
            global_params = json.dumps(global_params, ensure_ascii=False)
        locations = process_definition.get('locations') or '[]'
        if not isinstance(locations, str):
            locations = json.dumps(locations, ensure_ascii=False)
        fields = {
            'name': process_definition['name'],
            'description': process_definition.get('description') or '',
            'globalParams': global_params,
            'locations': locations,
            'timeout': int(process_definition.get('timeout') or 0),
            'taskRelationJson': json.dumps(relation_payloads, ensure_ascii=False),
            'taskDefinitionJson': json.dumps(task_payloads, ensure_ascii=False),
            'executionType': process_definition.get('executionType') or 'PARALLEL',
        }
        operation, target = 'updateProcessDefinition', self.code
        # 单任务接口会保留其他任务、全局参数和调度。
        # 工作流级 PUT 失败后不得重放；单任务更新必须使用独立版本与幂等键。
        if len(updates) == 1:
            target = updates[0].task_code
            if not any(str(edge.get("postTaskCode")) == target for edge in source_relations):
                raise ToolError("单任务缺少入边")
            if (updates[0].task_type == 'SUB_PROCESS'
                    and not set(updates[0].patch) <= SINGLE_PATCH_FIELDS['SUB_PROCESS']):
                raise ToolError('子流程单节点更新仅支持 processDefinitionCode/processDefinitionVersion')
            if updates[0].task_type == 'SHELL' and not set(updates[0].patch) <= SINGLE_PATCH_FIELDS['SHELL']:
                raise ToolError('SHELL 单节点更新暂不支持资源绑定，请使用完整定义更新')
            operation = 'updateTaskDefinition_1'
            payload = next(t for t in task_payloads if str(t['code']) == target)
            fields = {'taskDefinitionJsonObj': json.dumps(payload, ensure_ascii=False)}
        await self.client.check_deployment_contract(operation, set(fields))
        request = self.request(task_updates=[item.model_dump() for item in updates])
        baseline = {'id': root.get('id'), 'version': root.get('version'), 'releaseState': root.get('releaseState'),
                    'taskCodes': sorted(task_by_code), 'relationCount': len(source_relations),
                    'schedule': schedule}
        baseline['definitionDigest'] = request_digest(data)
        self.authorize(request, baseline, [('definition.update', operation)])
        latest, latest_schedule = await self.snapshot()
        if (latest.get('version') != root.get('version') or latest.get('releaseState') != 'OFFLINE'
                or latest_schedule != schedule or await self.definition() != data):
            raise ToolError('更新前工作流基线变化，停止写入')
        if operation == 'updateTaskDefinition_1':
            try:
                await self._verify_task_owner(target, task_by_code[target])
                if await self.snapshot() != (root, schedule):
                    raise ToolError('单任务提交前工作流或调度变化')
            except DSClientError as exc:
                raise ToolError(f'单任务更新前复核失败（{exc.code}），未提交写请求') from exc
        await _verify_children(self.client, self.project, self.code, children, check_graph=True)
        await verify_dependents(self.client, self.project, self.code, dependents)
        try:
            result = await self.send(operation, fields, target)
        except DSClientError as exc:
            # 被拒绝或中断的 PUT 仍可能已修改远端对象。
            try:
                observed = (await self.client.get_workflow_definition(self.project, self.code))['data']
                state = '定义未变' if observed == data else '定义有变更'
            except (DSClientError, KeyError, TypeError):
                state = '定义回读失败'
            raise ToolError(f'更新未确认（{exc.code}：{exc.message}），{state}，请核对调度，禁止自动重发') from exc
        reread = await self.client.get_workflow_definition(self.project, self.code)
        after = reread.get('data', reread)
        after_root = after.get('processDefinition') or {}
        after_tasks = after.get('taskDefinitionList') or []
        after_relations = after.get('processTaskRelationList') or []
        if (str(after_root.get('code')) != self.code or after_root.get('releaseState') != 'OFFLINE'
                or int(after_root.get('version', 0)) != int(root.get('version', 0)) + 1
                or len(after_tasks) != len(source_tasks) or len(after_relations) != len(source_relations)):
            raise ToolError('任务更新写后回读的工作流身份、状态、版本或 DAG 数量不一致')
        if (str(after_root.get('projectCode')) != self.project or after_root.get('name') != self.name
                or any(after_root.get(k) != root.get(k) for k in ('globalParams', 'locations', 'executionType',
                                                                   'timeout', 'description'))
                or {str(t['code']) for t in after_tasks} != set(task_by_code)):
            raise ToolError('工作流身份、元数据或任务集合回读不一致')
        for task in after_tasks:
            code = str(task['code'])
            original = task_by_code[code]
            # DS 在单任务更新时会重新计算 resourceIds。即使工作流日志原先是 null，
            # 空资源绑定回读时也可能变成空字符串。
            ignored = {'id', 'version', 'taskParams', 'userId', 'dependence'}
            if (operation == 'updateTaskDefinition_1' and code == target
                    and original.get('resourceIds') in (None, '') and task.get('resourceIds') in (None, '')
                    and not changed[code].get('resourceList')):
                ignored.add('resourceIds')
            if any(task.get(k) != original.get(k) for k in task_keys if k not in ignored):
                raise ToolError('任务执行配置回读不一致')
            if code not in changed and (task.get('version') != original.get('version')
                                        or task.get('taskParams') != original.get('taskParams')):
                raise ToolError('未修改任务的版本或参数发生变化')
        for task_code, params in changed.items():
            task = next((row for row in after_tasks if str(row.get('code')) == task_code), None)
            original = task_by_code[task_code]
            if task is None or int(task.get('version', 0)) != int(original.get('version', 0)) + 1:
                raise ToolError(f'任务 {task_code} 的版本回读不一致')
            actual_params = task.get('taskParams')
            if isinstance(actual_params, str):
                actual_params = json.loads(actual_params)
            if actual_params != params:
                raise ToolError(f'任务 {task_code} 的参数回读不一致')
        if operation == 'updateTaskDefinition_1':
            updated = next(t for t in after_tasks if str(t['code']) == target)
            current = await self._get_task_detail(target)
            detail_keys = ('version', 'name', 'taskType',
                           'workerGroup', 'environmentCode', 'failRetryTimes', 'failRetryInterval',
                           'timeoutFlag', 'timeoutNotifyStrategy', 'timeout', 'delayTime',
                           'isCache', 'flag', 'taskPriority', 'taskGroupId', 'taskGroupPriority',
                           'cpuQuota', 'memoryMax', 'taskExecuteType')
            diff_fields = [k for k in detail_keys if current.get(k) != updated.get(k)
                           and not (k == "timeoutNotifyStrategy" and updated.get("timeoutFlag") == "CLOSE"
                                    and current.get(k) is None)]
            if (str(current.get('projectCode')) != self.project or str(current.get('code')) != target
                    or diff_fields):
                raise ToolError(f"单任务详情与工作流回读不一致：{','.join(diff_fields) or '身份'}")
            actual_params = current.get('taskParams')
            if isinstance(actual_params, str):
                try:
                    actual_params = json.loads(actual_params)
                except ValueError as exc:
                    raise ToolError('单任务详情 taskParams 不是有效 JSON') from exc
            if actual_params != changed[target]:
                raise ToolError('单任务详情 taskParams 与工作流回读不一致')
            if (current.get('resourceIds') not in (None, '')
                    and current.get('resourceIds') != updated.get('resourceIds')):
                raise ToolError('单任务详情 resourceIds 与工作流回读不一致')
        for expected in relation_payloads:
            actual = next((row for row in after_relations
                           if str(row.get('preTaskCode')) == str(expected.get('preTaskCode'))
                           and str(row.get('postTaskCode')) == str(expected.get('postTaskCode'))), None)
            if (actual is None or int(actual.get('processDefinitionVersion', 0)) != next_definition_version
                    or (expected.get('preTaskVersion') is not None
                        and int(actual.get('preTaskVersion', -1)) != int(expected['preTaskVersion']))
                    or (expected.get('postTaskVersion') is not None
                        and int(actual.get('postTaskVersion', -1)) != int(expected['postTaskVersion']))):
                raise ToolError('工作流依赖版本回读不一致')
        self.version = str(after_root['version'])
        _, after_schedule = await self.snapshot()
        if after_schedule != schedule:
            raise ToolError('任务更新意外改变了工作流调度基线')
        self.finish(True)
        return {'result': result, 'definition': after_root, 'updatedTaskCodes': sorted(changed),
                'schedulePreserved': True, 'verified': True}

    async def _upstream_outputs(self, task_code: str, sources: dict[str, str]) -> dict[str, str]:
        """复用暂停实例的成功上游输出，不接受客户端提供的替代值。"""
        if not self.paused_id or not task_code.isdecimal() or not sources or len(sources) > 32:
            raise ToolError("接续执行需要明确的暂停实例、起点和上游输出")
        doc = await self.definition()
        nodes = task_by_code_key(doc["taskDefinitionList"])
        edges = doc["processTaskRelationList"]
        rows = (await self.client.list_instance_tasks(self.project, self.code, self.paused_id))["data"]
        rows = rows["taskList"] if isinstance(rows, dict) else rows
        done = {str(row["id"]): row for row in rows if row["state"] == "SUCCESS"
                and str(row["processInstanceId"]) == self.paused_id}
        def same(node, row):
            return node["name"] == row["name"] and node["taskType"] == row["taskType"]
        if task_code not in nodes or sum(same(nodes[task_code], row) for row in done.values()) != 1:
            raise ToolError("接续起点必须对应同流程已成功的唯一任务")
        ancestors = set()
        cursor = task_code
        while True:
            parents = [str(edge["preTaskCode"]) for edge in edges if str(edge["postTaskCode"]) == cursor]
            if len(parents) != 1 or parents[0] in ancestors:
                raise ToolError("接续仅支持已完成的单链上游")
            cursor = parents[0]
            if cursor == "0":
                break
            if cursor not in nodes or sum(same(nodes[cursor], row) for row in done.values()) != 1:
                raise ToolError("接续上游未完整执行")
            ancestors.add(cursor)
        if len(done) != len(ancestors) + 1:
            raise ToolError("接续起点下游已有成功任务，拒绝重复执行")
        params = {}
        for key, source_id in sources.items():
            if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                    or re.search(r"pass|token|secret|credential|key|webhook|auth", key, re.I)):
                raise ToolError("不允许接续该参数")
            source = done.get(source_id)
            producers = [nodes[k] for k in ancestors if source and same(nodes[k], source)]
            if len(producers) != 1:
                raise ToolError("参数来源必须是已成功的直接或间接上游")
            config = producers[0]["taskParams"]
            config = json.loads(config) if isinstance(config, str) else config
            if not any(p["prop"] == key and p["direct"] == "OUT" for p in config.get("localParams", [])):
                raise ToolError("参数未声明为上游输出")
            pool = source.get("varPool") or []
            pool = json.loads(pool) if isinstance(pool, str) else pool
            values = [v.get("value") for v in pool if v.get("prop") == key]
            if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
                raise ToolError("缺失或重复的上游参数")
            value = values[0]
            if value.startswith("["):
                data = json.loads(value)
                value = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                if re.search(r"[$`'\\\\]|://|token|secret|password|webhook", value, re.I):
                    raise ToolError("清单含不支持的占位符或敏感字段")
            elif not re.fullmatch(r"[a-fA-F0-9]+", value):
                raise ToolError("仅支持数值、十六进制和 JSON 清单")
            params[key] = value
        return params

    async def start_workflow(self, *, start_params: dict[str, str] | None = None,
                             start_task_code: str = "", replay_outputs: dict[str, str] | None = None,
                             task_only_code: str = "", execution_mode: str = "", run_date: str | None = None,
                             preview_only: bool = False, expected_replay_digest: str = "",
                             worker_group: str = 'default', tenant_code: str = 'default',
                             backfill_start: str | None = None, backfill_end: str | None = None) -> dict[str, Any]:
        root, schedule = await self.snapshot()
        if root.get('releaseState') != 'ONLINE':
            raise ToolError('工作流必须 ONLINE 才能启动')
        if self.version and str(root.get('version')) != self.version:
            raise ToolError('工作流版本与请求不一致')
        if not worker_group.strip() or not tenant_code.strip():
            raise ToolError('worker group 和 tenant 必须非空')
        params = start_params or {}
        if not isinstance(params, dict) or len(params) > 100:
            raise ToolError('启动参数数量无效')
        global_value = root.get('globalParams') or '[]'
        if isinstance(global_value, str):
            try:
                global_value = json.loads(global_value)
            except ValueError as exc:
                raise ToolError('工作流全局参数无法解析') from exc
        allowed_params = {item.get('prop') for item in global_value
                          if isinstance(item, dict) and item.get('direct') == 'IN'}
        for key, value in params.items():
            if (not isinstance(key, str) or key not in allowed_params or not isinstance(value, str)
                    or re.search(r'pass|token|secret|credential|private.?key', key, re.I)):
                raise ToolError('启动参数必须匹配非敏感的工作流 IN 参数名和值')
        if task_only_code:
            if (self.paused_id or start_task_code or replay_outputs or backfill_start or backfill_end
                    or start_params or execution_mode not in {'INCREMENTAL', 'FULL'}):
                raise ToolError('单任务启动不能混用接续执行、补数或通用启动参数')
            if not task_only_code.isdecimal() or 'run_date' not in allowed_params:
                raise ToolError('单任务运行要求有效 task_code 和工作流 IN 参数 run_date')
            if execution_mode == 'FULL':
                if run_date not in (None, ''):
                    raise ToolError('FULL 模式不接受 run_date；全量以空值运行')
                params = {'run_date': ''}
            elif run_date is not None:
                if not re.fullmatch(r'\d{8}', run_date):
                    raise ToolError('INCREMENTAL run_date 必须是 yyyyMMdd')
                params = {'run_date': run_date}
            else:
                params = {}
            data = await self.definition()
            target = next((row for row in data.get('taskDefinitionList', [])
                           if str(row.get('code')) == task_only_code), None)
            if target is None or target.get('taskType') not in {'SQL', 'SHELL'}:
                raise ToolError('单任务启动只允许已有 SQL/SHELL 节点')
            if any(str(rel.get('preTaskCode')) == task_only_code
                   for rel in data.get('processTaskRelationList', [])):
                raise ToolError('单任务启动只允许叶子节点，避免联带启动下游任务')
        elif execution_mode or run_date is not None:
            raise ToolError('execution_mode/run_date 仅用于单任务增量/全量启动')
        elif self.paused_id or start_task_code or replay_outputs:
            if params or backfill_start or backfill_end:
                raise ToolError("不能混用接续执行、手工参数和补数")
            params = await self._upstream_outputs(start_task_code, replay_outputs or {})
            if set(params) & allowed_params:
                raise ToolError("接续输出不得覆盖全局输入")
        start_params_text = json.dumps(params, ensure_ascii=False, sort_keys=True) if params else None
        if start_params_text and len(json.dumps({"startParams": start_params_text}, ensure_ascii=False).encode()) > 63500:
            raise ToolError("接续参数超出命令字段容量")
        backfill = backfill_start is not None or backfill_end is not None
        schedule_time = ''
        exec_type = 'START_PROCESS'
        run_mode = None
        if backfill:
            if not backfill_start or not backfill_end:
                raise ToolError('补数必须同时提供起止时间')
            try:
                first = datetime.strptime(backfill_start, '%Y-%m-%d %H:%M:%S')
                last = datetime.strptime(backfill_end, '%Y-%m-%d %H:%M:%S')
            except ValueError as exc:
                raise ToolError('补数日期格式必须为 yyyy-MM-dd HH:mm:ss') from exc
            if first.strftime('%Y-%m-%d %H:%M:%S') != backfill_start or last.strftime('%Y-%m-%d %H:%M:%S') != backfill_end:
                raise ToolError('补数日期无效')
            if last < first or last - first > timedelta(days=30):
                raise ToolError('补数窗口必须有序且不超过 30 天')
            schedule_time = json.dumps({'complementStartDate': backfill_start,
                                        'complementEndDate': backfill_end}, ensure_ascii=False)
            exec_type, run_mode = 'COMPLEMENT_DATA', 'RUN_MODE_SERIAL'
        operation = 'startProcessInstance'
        await self.client.check_deployment_contract(operation, {'processDefinitionCode', 'scheduleTime',
            'failureStrategy', 'warningType', 'processInstancePriority', 'execType', 'workerGroup', 'tenantCode', 'version'})
        if start_task_code or task_only_code:
            await self.client.check_deployment_contract(operation, {'processDefinitionCode', 'scheduleTime',
                'failureStrategy', 'warningType', 'processInstancePriority', 'execType', 'workerGroup', 'tenantCode',
                'version', 'startParams', 'startNodeList', 'taskDependType'})
        action = 'workflow.backfill' if backfill else 'workflow.start'
        request = self.request(action=action, start_params=params, backfill_start=backfill_start,
                               backfill_end=backfill_end, worker_group=worker_group, tenant_code=tenant_code)
        baseline = {'id': root.get('id'), 'version': root.get('version'), 'releaseState': root.get('releaseState'),
                    'scheduleId': schedule.get('id'), 'scheduleReleaseState': schedule.get('releaseState')}
        if start_task_code:
            request.update(start_task_code=start_task_code, paused_instance_id=self.paused_id,
                           replay_outputs=replay_outputs)
        if task_only_code:
            request.update(task_only_code=task_only_code, execution_mode=execution_mode, run_date=run_date)
        if preview_only:
            if not start_task_code:
                raise ToolError("接续预检需要任务起点")
            return dict(version=root["version"], replayDigest=request_digest([request, baseline, self.pause_digest]),
                        parameterBytes=len(start_params_text.encode()),
                        arraySizes={key: len(json.loads(val)) for key, val in params.items() if val.startswith("[")})
        if start_task_code and expected_replay_digest != request_digest([request, baseline, self.pause_digest]):
            raise ToolError("请先预检接续参数并核对摘要")
        self.authorize(request, baseline, [(action, operation)])
        latest, latest_schedule = await self.snapshot()
        if latest != root or latest_schedule != schedule:
            raise ToolError('启动前工作流或调度基线变化')
        fields = {'processDefinitionCode': int(self.code), 'scheduleTime': schedule_time,
                  'failureStrategy': 'END', 'warningType': 'NONE', 'processInstancePriority': 'MEDIUM',
                  'workerGroup': worker_group, 'tenantCode': tenant_code, 'execType': exec_type,
                  'version': int(root['version'])}
        if start_task_code:
            if params != await self._upstream_outputs(start_task_code, replay_outputs or {}):
                raise ToolError("上游输出发生变化，取消提交")
            fields.update(startNodeList=start_task_code, taskDependType="TASK_POST")
        if task_only_code:
            fields.update(startNodeList=task_only_code, taskDependType="TASK_POST")
        if run_mode:
            fields['runMode'] = run_mode
        if start_params_text:
            fields['startParams'] = start_params_text
        result = await self.send(operation, fields, '')
        trigger = result.get('triggerCode', result.get('code')) if isinstance(result, dict) else result
        if isinstance(trigger, bool) or not str(trigger).isdecimal() or int(str(trigger)) < 1:
            raise ToolError('DS 未返回有效 triggerCode；启动结果待核对，禁止重试')
        self.result_trigger_code = str(trigger)
        # Master 异步创建实例。只轮询同一个 trigger，绝不重复提交启动。
        for delay in (0, 0.5, 1, 2, 4, 8):
            if delay:
                await asyncio.sleep(delay)
            payload = await self.client.list_instances_by_trigger(self.project, str(trigger))
            rows = payload.get('data', payload) if isinstance(payload, dict) else payload
            if isinstance(rows, dict):
                rows = rows.get('totalList', rows.get('list'))
            if rows is not None and not isinstance(rows, list):
                raise ToolError('trigger 实例回读结构无效')
            if rows:
                break
        if not rows:
            raise ToolError(f'启动已接受但 trigger {trigger} 尚无实例回读，禁止重复提交')
        instances = []
        for row in rows:
            if (not isinstance(row, dict) or str(row.get('processDefinitionCode')) != self.code
                    or not row.get('id') or isinstance(row.get('id'), bool)):
                raise ToolError('trigger 回读实例身份无效，结果待核对')
            instances.append({'id': str(row['id']), 'state': row.get('state')})
        if not backfill and len(instances) != 1:
            raise ToolError('单次启动未能唯一关联一个实例，结果待核对')
        self.result_instance_id = instances[0]['id'] if len(instances) == 1 else None
        self.finish(True)
        return {'accepted': True, 'triggerCode': str(trigger), 'instances': instances,
                'instanceIds': [item['id'] for item in instances],
                'backfill': backfill, 'version': str(root['version']), 'verified': True,
                'executionMode': execution_mode or None, 'startTaskCode': task_only_code or start_task_code or None}

    async def instance_action(self, instance_id: str, action: str) -> dict[str, Any]:
        actions = {
            'pause': ('PAUSE', {'RUNNING_EXECUTION'}, {'PAUSE', 'READY_PAUSE'}),
            'stop': ('STOP', {'RUNNING_EXECUTION', 'READY_PAUSE'}, {'STOP', 'STOPPED'}),
            'resume': ('RECOVER_SUSPENDED_PROCESS', {'PAUSE', 'STOP'}, {'RUNNING_EXECUTION'}),
            'rerun': ('REPEAT_RUNNING', {'SUCCESS', 'FAILURE', 'STOP', 'PAUSE', 'BLOCK'}, {'RUNNING_EXECUTION'}),
            'retry-failed': ('START_FAILURE_TASK_PROCESS', {'FAILURE'}, {'RUNNING_EXECUTION'}),
        }
        if action not in actions:
            raise ToolError('实例动作未支持')
        execute_type, allowed_states, terminal_states = actions[action]
        if not re.fullmatch(r'[1-9][0-9]{0,9}', instance_id) or int(instance_id) > 2**31 - 1:
            raise ToolError('instance_id 必须是正整数')
        definition = await self.definition()
        root = definition['processDefinition']
        self.definition_digest = request_digest(definition)
        instance_payload = await self.client.get_workflow_instance(self.project, self.code, instance_id)
        instance = instance_payload.get('data', instance_payload)
        if not isinstance(instance, dict) or str(instance.get('id')) != instance_id:
            raise ToolError('实例身份回读不完整')
        state = str(instance.get('state', '')).upper()
        if state not in allowed_states:
            raise ToolError(f'动作 {action} 与实例状态 {state or "unknown"} 不兼容')
        execute = execute_type
        operation = 'execute_1'
        await self.client.check_deployment_contract(operation, {'processInstanceId', 'executeType'})
        policy_action = {'pause': 'instance.pause', 'stop': 'instance.stop', 'resume': 'instance.resume',
                         'rerun': 'instance.rerun', 'retry-failed': 'instance.rerun'}[action]
        request = self.request(instance_id=instance_id, action=action, expected_state=state)
        baseline = {'workflowId': root['id'], 'workflowVersion': root['version'],
                    'workflowReleaseState': root['releaseState'], 'instanceId': instance_id,
                    'instanceState': state, 'runTimes': instance.get('runTimes')}
        self.authorize(request, baseline, [(policy_action, operation)])
        current_definition = await self.definition()
        if current_definition != definition:
            raise ToolError('实例操作前工作流定义变化，停止派发')
        current = (await self.client.get_workflow_instance(self.project, self.code, instance_id)).get('data')
        if (not isinstance(current, dict) or str(current.get('id')) != instance_id
                or str(current.get('state', '')).upper() != state):
            raise ToolError('实例操作前状态变化，停止派发')
        response = await self.send(operation, {'processInstanceId': int(instance_id), 'executeType': execute}, instance_id)
        after = (await self.client.get_workflow_instance(self.project, self.code, instance_id)).get('data')
        if not isinstance(after, dict) or str(after.get('id')) != instance_id or str(after.get('processDefinitionCode')) != self.code:
            raise ToolError('实例操作已提交但写后身份回读失败，结果待核对')
        observed = str(after.get('state', '')).upper()
        confirmed = observed in terminal_states
        self.result_instance_id = instance_id
        self.finish(True)
        return {'accepted': True, 'action': action, 'instanceId': instance_id,
                'stateBefore': state, 'stateAfter': after.get('state'),
                'transitionConfirmed': confirmed, 'result': response}

    async def rollback_workflow_version(self, version: int) -> dict[str, Any]:
        root, schedule = await self.snapshot()
        if root.get('releaseState') != 'OFFLINE':
            raise ToolError('历史版本切换要求工作流 OFFLINE')
        if schedule and schedule.get('releaseState') == 'ONLINE':
            raise ToolError('历史版本切换前必须保持调度 OFFLINE')
        if type(version) is not int or version < 1 or version == int(root['version']):
            raise ToolError('rollback version 必须是不同于当前版本的正整数')
        await self.client.check_deployment_contract('switchProcessDefinitionVersion', set())
        historical = await pages(lambda n: self.client.list_workflow_versions(self.project, self.code, n, 100), 'version')
        if not any(int(item['version']) == version for item in historical):
            raise ToolError('目标历史版本不在完整版本清单中')
        request = self.request(target_version=version)
        baseline = {'id': root['id'], 'version': root['version'], 'releaseState': root['releaseState'],
                    'scheduleDigest': request_digest(schedule), 'definitionDigest': request_digest(await self.definition())}
        self.authorize(request, baseline, [('definition.rollback', 'switchProcessDefinitionVersion')])
        latest, latest_schedule = await self.snapshot()
        if latest != root or latest_schedule != schedule:
            raise ToolError('历史版本切换前工作流或调度基线变化')
        self.rollback_version = version
        self.expected_version = 'rollback'
        await self.send('switchProcessDefinitionVersion', {}, self.code)
        after = (await self.client.get_workflow_definition(self.project, self.code)).get('data', {})
        updated = after.get('processDefinition') or {}
        if (str(updated.get('code')) != self.code or str(updated.get('projectCode')) != self.project
                or updated.get('name') != self.name or int(updated.get('version', 0)) != version
                or updated.get('releaseState') != 'OFFLINE'):
            raise ToolError('历史版本切换写后回读身份、版本或状态不匹配')
        _, after_schedule = await self.snapshot()
        if after_schedule != schedule:
            raise ToolError('历史版本切换改变了调度基线')
        self.finish(True)
        return {'definition': updated, 'version': version, 'schedulePreserved': True, 'verified': True}

    async def _check_delete_references(self) -> None:
        rows = await pages(lambda n: self.client.list_workflow_definitions(self.project, n, 100), 'code')
        if not any(str(row.get('code')) == self.code and row.get('name') == self.name for row in rows):
            raise ToolError('项目列表未确认待删除工作流身份')
        own = await self.definition()
        own_tasks = {str(task.get('code')) for task in own.get('taskDefinitionList') or []}
        for row in rows:
            code = str(row.get('code'))
            if code == self.code:
                continue
            detail = (await self.client.get_workflow_definition(self.project, code)).get('data', {})
            identity = detail.get('processDefinition') or {}
            tasks = detail.get('taskDefinitionList')
            if (str(identity.get('code')) != code or str(identity.get('projectCode')) != self.project
                    or not isinstance(tasks, list)):
                raise ToolError('引用检查时工作流身份或任务列表不完整')
            for task in tasks:
                task_code = str(task.get('code'))
                if task_code in own_tasks:
                    raise ToolError(f'与工作流 {code} 共享任务 {task_code}，拒绝删除')
                task_type = task.get('taskType')
                if not isinstance(task_type, str) or not task_code:
                    raise ToolError('引用检查时任务身份不完整')
                if task_type == 'DEPENDENT':
                    params = _subprocess_params(task)
                    if any(node == (self.project, self.code) for node, _ in dependency_refs(params.get('dependence'))):
                        raise ToolError(f'工作流 {code} 仍有 DEPENDENT 引用，拒绝删除')
                if task_type != 'SUB_PROCESS':
                    continue
                params = task.get('taskParams') or {}
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except ValueError as exc:
                        raise ToolError(f'工作流 {code} 子流程参数无法解析，拒绝删除') from exc
                if not isinstance(params, dict) or not str(params.get('processDefinitionCode')).isdecimal():
                    raise ToolError('子流程引用不完整，拒绝删除')
                if str(params.get('processDefinitionCode')) == self.code:
                    raise ToolError(f'工作流 {code} 仍有子流程引用，拒绝删除')

    async def delete_workflow_offline(self, expected_instance_count: int = 0) -> dict[str, Any]:
        root, schedule = await self.snapshot()
        if root.get('releaseState') != 'OFFLINE' or schedule:
            raise ToolError('删除前要求工作流 OFFLINE 且无任何调度')
        if type(expected_instance_count) is not int or expected_instance_count < 0:
            raise ToolError('expected_instance_count 必须为非负整数')
        if self.instance_count != expected_instance_count:
            raise ToolError(f'删除会级联清理历史记录，当前可见实例 {self.instance_count} 条，与确认数量 {expected_instance_count} 不符')
        await self._check_delete_references()
        await self.client.check_deployment_contract('deleteProcessDefinitionByCode', set())
        baseline = {'id': root.get('id'), 'version': root.get('version'), 'releaseState': root.get('releaseState'),
                    'instanceCount': self.instance_count}
        self.authorize(self.request(action='delete', expected_instance_count=expected_instance_count), baseline,
                       [('definition.delete', 'deleteProcessDefinitionByCode')])
        await self._check_delete_references()
        latest, latest_schedule = await self.snapshot()
        if (latest.get('version') != root.get('version') or latest.get('releaseState') != 'OFFLINE'
                or latest_schedule or self.instance_count != expected_instance_count):
            raise ToolError('删除前工作流、实例或调度基线变化，停止删除')
        result = await self.send('deleteProcessDefinitionByCode', {}, self.code)
        remaining = await pages(lambda n: self.client.list_workflow_definitions(self.project, n, 100), 'code')
        if any(str(row.get('code')) == self.code for row in remaining):
            raise ToolError('DS 删除请求已返回，但工作流仍可见；需人工核对')
        self.finish(True)
        return {'result': result, 'definitionCode': self.code, 'deleted': True, 'verified': True}

    def check_scope(self, creation_key):
        if self.tool != 'release_workflow' or not creation_key:
            return
        with self.sessions() as session:
            job = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == creation_key))
            if (not job or job.kind != 'create_workflow_offline' or job.status != 'succeeded' or
                    job.project_code != self.project or job.workflow_code != self.code):
                raise ToolError('发布必须绑定本 MCP 已验收的同项目工作流创建作业')

    async def apply(self, schedule, worker, tenant, creation_key):
        self.check_scope(creation_key)
        root, current = await self.snapshot()
        base = {key: root[key] for key in ('id', 'version', 'releaseState')}
        keys = ('warningType', 'warningGroupId', 'failureStrategy', 'workerGroup', 'tenantCode',
                'environmentCode', 'processInstancePriority')
        base['schedule'] = {k: current[k] for k in (*keys, 'id', 'releaseState', 'crontab', 'timezoneId', 'startTime', 'endTime') if k in current}
        if schedule is None:
            actions = [] if root['releaseState'] == 'ONLINE' else [('definition.release', 'releaseProcessDefinition')]
            if actions:
                await self.client.check_deployment_contract('releaseProcessDefinition', {'releaseState'})
            self.authorize(self.request(), base, actions)
            if actions:
                if await self.snapshot() != (root, current):
                    raise ToolError('发布前基线变化')
                await self.send('releaseProcessDefinition', {'releaseState': 'ONLINE'}, self.code)
                root, after = await self.snapshot()
                if root['releaseState'] != 'ONLINE' or after != current:
                    raise ToolError('工作流发布或调度基线回读异常')
            self.finish(True)
            return self.result(root)
        if root['releaseState'] != 'ONLINE':
            raise ToolError('工作流未发布，拒绝启用调度')
        desired = schedule.fields(current)
        options = {k: current[k] for k in keys if current.get(k) is not None}
        if current and not {'warningType', 'failureStrategy'} <= options.keys():
            raise ToolError('缺少告警或失败策略基线')
        options.setdefault('warningType', 'NONE')
        options.setdefault('failureStrategy', 'END')
        if worker:
            options['workerGroup'] = worker
        if tenant:
            options['tenantCode'] = tenant
        expected = {**desired, **options}
        changed = any(current.get(k) != v for k, v in expected.items())
        online = current.get('releaseState') == 'ONLINE'
        fields = dict(schedule=json.dumps(desired), **options)
        actions = []
        if changed and online:
            actions.append(('schedule.offline', 'offlineSchedule'))
        if not current:
            fields['processDefinitionCode'] = self.code
            actions.append(('schedule.create', 'createSchedule_1'))
        elif changed:
            actions.append(('schedule.update', 'updateSchedule_1'))
        if changed or not online:
            actions.append(('schedule.online', 'publishScheduleOnline'))
        for action, op in actions:
            await self.client.check_deployment_contract(op, set(fields) if action in ('schedule.create', 'schedule.update') else set())
        self.authorize(self.request(schedule=schedule.model_dump(), worker=worker, tenant=tenant), base, actions)
        if not actions:
            self.finish(True)
            return self.result(root, dict(id=str(current.get('id', '')), releaseState='ONLINE', **expected))
        schedule_id = str(current.get('id', ''))
        for action, op in actions:
            if await self.snapshot() != (root, current):
                raise ToolError('调度变更前基线变化')
            result = await self.send(op, fields if action in ('schedule.create', 'schedule.update') else {}, schedule_id)
            if action == 'schedule.create':
                schedule_id = str(result.get('schedule', result)['id'])
            after, row = await self.snapshot()
            state = 'ONLINE' if action == 'schedule.online' else 'OFFLINE'
            check = base['schedule'] if action == 'schedule.offline' else expected
            if (after['releaseState'] != 'ONLINE' or str(row.get('id')) != schedule_id or row.get('releaseState') != state or
                    any(row.get(k) != v for k, v in check.items() if k != 'releaseState')):
                raise ToolError('调度写后回读不一致，已停止后续动作')
            current = row
        self.finish(True)
        return self.result(root, dict(id=schedule_id, releaseState='ONLINE', **desired))

