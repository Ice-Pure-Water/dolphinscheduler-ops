"""DS 3.2 deployments. Keep task scripts in memory only."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.ds.client import DSClientError
from app.ds.definition_diff import validate_definition_structure
from app.ds.jobs import (approved_for_change, create_change_set, create_job, record_tool_call,
                         request_approval, request_digest, transition_job)
from app.ds.policy import PolicyService
from app.ds.task_types import TaskTypeContract, TaskTypeError, TaskTypeRegistry
from app.models import AgentJob, Approval, ChangeSet, ToolCall, now


class Step(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    dependencies: list[str]
    task_type: Literal['SHELL', 'SQL', 'SUB_PROCESS'] = 'SHELL'
    command: str | None = Field(default=None, max_length=65536)
    description: str = ""
    environment_code: int = Field(default=-1, ge=-1, strict=True)
    fail_retry_times: int = Field(default=0, ge=0, strict=True)
    fail_retry_interval: int = Field(default=1, ge=0, strict=True)
    task_params: dict[str, Any] | None = None


class TaskParamsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    task_code: str = Field(pattern=r'^[1-9][0-9]*$')
    task_type: Literal['SHELL', 'SQL', 'SUB_PROCESS']
    patch: dict[str, Any]


_TASK_PARAM_SCHEMAS = {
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
}


def _task_registry() -> TaskTypeRegistry:
    return TaskTypeRegistry('3.2.0', [
        TaskTypeContract('3.2.0', kind, schema, verification='verified', write_enabled=True,
                         writable_paths=('taskParams',))
        for kind, schema in _TASK_PARAM_SCHEMAS.items()
    ])


def validate_task_params(task_type: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        _task_registry().validate_write(task_type, params)
    except TaskTypeError as exc:
        raise ToolError(f'{task_type} task_params 校验失败：{exc}') from exc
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
    return validate_task_params(step.task_type, params)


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
    rows = []
    seen = set()
    total = None
    for page_no in range(1, 51):
        page = (await fetch(page_no))['data']
        batch = page.get('totalList')
        if total is None:
            total = page.get('total')
        if type(total) is not int or page.get('total') != total or not isinstance(batch, list):
            break
        for row in batch:
            identity = str(row.get(key))
            if not re.fullmatch('[1-9][0-9]*', identity) or identity in seen:
                raise ToolError('DS 分页标识缺失或重复')
            seen.add(identity)
        rows.extend(batch)
        if len(rows) == total:
            return rows
        if len(batch) != 100 or len(rows) > total:
            break
    raise ToolError('DS 分页不完整或总数变化')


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
                          # DS 3.2 transformTask calls getIsCache().getCode() without a null check.
                          isCache='NO', taskExecuteType='BATCH', description=step.description,
                          failRetryTimes=step.fail_retry_times, failRetryInterval=step.fail_retry_interval,
                          timeoutFlag='CLOSE', timeoutNotifyStrategy='WARN', timeout=0,
                          environmentCode=step.environment_code, delayTime=0, cpuQuota=-1, memoryMax=-1))
        for pre in [mapping[d] for d in step.dependencies] or [0]:
            edges.append(dict(preTaskCode=pre, postTaskCode=code, preTaskVersion=0 if not pre else 1,
                              postTaskVersion=1, conditionType='NONE', conditionParams={}, name=''))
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
    def __init__(self, client, sessions, policy, tool, project, code, name, version, key):
        self.client, self.sessions, self.policy = client, sessions, policy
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
        for row in instances:
            if str(row['processDefinitionCode']) != self.code or row['state'] not in {'SUCCESS', 'FAILURE', 'FAILED', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED'}:
                raise ToolError('存在活动实例或实例身份、状态未知')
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
            approval = None
            if created:
                transition_job(session, job, status='planning', stage='preflight', expected_revision=job.revision)
                change = create_change_set(session, job, baseline_digest=request_digest(baseline), proposed_digest=digest,
                                           diff_summary=[{'actions': actions, 'before': baseline}], structural_issues=[], task_types_verified=True)
            elif job.status == 'approval_required':
                change = session.scalar(select(ChangeSet).where(ChangeSet.job_id == job.id))
                record = session.scalar(select(Approval).where(Approval.job_id == job.id))
                if not change or change.proposed_digest != digest or not record:
                    raise ToolError('变更基线已变化，审批失效')
                approval = approved_for_change(session, record.id, change)
                if approval is None:
                    raise ToolError('审批尚未通过、已拒绝或过期')
            else:
                raise ToolError('已有未决作业，请先核对 DS 状态，禁止重发')
            count = session.scalar(select(func.count()).select_from(ToolCall).join(AgentJob).where(
                AgentJob.project_code == self.project, ToolCall.started_at >= now() - timedelta(hours=1),
                ToolCall.outcome.in_(['dispatched', 'verified', 'reconcile_required'])))
            for i, (action, op) in enumerate(actions):
                decision = PolicyService(self.policy).evaluate(
                    action=action, operation_id=op, operation_reviewed=True, project_code=self.project,
                    workflow_code=self.code or '', created_name=self.scope, baseline_present=True,
                    no_active_instances=True, idempotency_key=self.key, recent_action_count=count + i,
                    approval_id=approval.id if approval else None, proposed_change_digest=digest,
                    approval_change_digest=approval.change_digest if approval else None)
                if decision.outcome == 'approval_required':
                    if created:
                        request_approval(session, job, change, requested_by='mcp-agent')
                        session.commit()
                    raise ToolError(f'需要审批，作业 {job.id}')
                if decision.outcome != 'allowed':
                    raise ToolError(decision.reason)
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

    async def _verify_subprocess_targets(self, steps):
        for step in steps:
            if step.task_type != 'SUB_PROCESS':
                continue
            target_code = str(step.task_params['processDefinitionCode'])
            if not target_code.isdecimal() or target_code == self.code:
                raise ToolError('SUB_PROCESS 必须引用同项目中的其他有效工作流')
            try:
                response = await self.client.get_workflow_definition(self.project, target_code)
                target = response['data']['processDefinition']
            except (DSClientError, KeyError, TypeError) as exc:
                raise ToolError('SUB_PROCESS 目标工作流读取失败，拒绝创建') from exc
            if str(target.get('code')) != target_code or str(target.get('projectCode')) != self.project:
                raise ToolError('SUB_PROCESS 目标工作流不属于当前项目，拒绝创建')
            version = step.task_params.get('processDefinitionVersion')
            if version is not None and int(version) < 1:
                raise ToolError('SUB_PROCESS processDefinitionVersion 必须为正整数')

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
        await self._verify_subprocess_targets(steps)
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

    async def _check_subprocess_target(self, target_code: Any) -> None:
        pending = [str(target_code)]
        seen = set()
        while pending:
            code = pending.pop()
            if code == self.code:
                raise ToolError('SUB_PROCESS 引用将形成循环')
            if code in seen:
                continue
            if not code.isdecimal():
                raise ToolError('SUB_PROCESS 目标编号无效')
            seen.add(code)
            try:
                response = await self.client.get_workflow_definition(self.project, code)
                doc = response['data']
                target = doc['processDefinition']
                if str(target.get('code')) != code or str(target.get('projectCode')) != self.project:
                    raise ToolError('SUB_PROCESS 目标工作流不属于当前项目')
                for task in doc['taskDefinitionList']:
                    task_type = task.get('taskType')
                    if not isinstance(task_type, str) or not task_type:
                        raise ToolError('子流程依赖缺少任务类型，拒绝写入')
                    if task_type == 'SUB_PROCESS':
                        params = task.get('taskParams')
                        if isinstance(params, str):
                            params = json.loads(params)
                        pending.append(str(params['processDefinitionCode']))
            except (DSClientError, KeyError, TypeError, ValueError) as exc:
                raise ToolError('子流程依赖无法完整核验，拒绝写入') from exc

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
        task = (await self.client.get_task_definition(self.project, task_code))['data']
        if (str(task.get('projectCode')) != self.project or
                any(task.get(k) != expected.get(k) for k in
                    ('code', 'version', 'name', 'taskType', 'taskParams', 'workerGroup', 'environmentCode'))):
            raise ToolError('任务详情与工作流版本或参数不一致')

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
        patch_allowlists = {
            'SHELL': {'rawScript', 'localParams', 'resourceList'},
            'SQL': {'type', 'datasource', 'sqlType', 'sql', 'localParams', 'preStatements',
                    'postStatements', 'resourceList', 'displayRows'},
            'SUB_PROCESS': {'processDefinitionCode', 'processDefinitionVersion', 'localParams',
                            'resourceList', 'runMode', 'varPool'},
        }
        for update in updates:
            target = task_by_code.get(update.task_code)
            if target is None or str(target.get('taskType')) != update.task_type:
                raise ToolError(f"任务 {update.task_code} 不存在或类型不匹配")
            allowed = patch_allowlists[update.task_type]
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
            next_params = {**raw_params, **update.patch}
            if next_params == raw_params:
                raise ToolError('任务补丁未产生变化')
            validated = validate_task_params(update.task_type, next_params)
            if update.task_type == 'SUB_PROCESS':
                await self._check_subprocess_target(validated['processDefinitionCode'])
            changed[update.task_code] = validated

        task_keys = ('id', 'code', 'name', 'version', 'description', 'projectCode', 'userId', 'taskType',
                     'taskParams', 'flag', 'isCache', 'taskPriority', 'workerGroup', 'environmentCode',
                     'failRetryTimes', 'failRetryInterval', 'timeoutFlag', 'timeoutNotifyStrategy', 'timeout',
                     'delayTime', 'resourceIds', 'taskGroupId', 'taskGroupPriority', 'cpuQuota', 'memoryMax',
                     'taskExecuteType', 'dependence')
        task_payloads = []
        for task in source_tasks:
            code = str(task.get('code'))
            payload = {key: task[key] for key in task_keys if key in task}
            if code in changed:
                payload.pop('id', None)
                payload['taskParams'] = changed[code]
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
        # The task endpoint updates all relations using this code. Only use it for
        # a single, uniquely owned child pointer. Never retry a failed workflow PUT.
        if (len(updates) == 1 and updates[0].task_type == 'SUB_PROCESS'
                and set(updates[0].patch) == {'processDefinitionCode'}):
            target = updates[0].task_code
            if not any(str(edge.get('postTaskCode')) == target for edge in source_relations):
                raise ToolError('子流程任务缺少入边')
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
        try:
            if operation == 'updateTaskDefinition_1':
                await self._verify_task_owner(target, task_by_code[target])
                await self._check_subprocess_target(changed[target]['processDefinitionCode'])
                if await self.snapshot() != (root, schedule):
                    raise ToolError('单任务提交前工作流或调度变化')
            result = await self.send(operation, fields, target)
        except DSClientError as exc:
            # A rejected or interrupted PUT may still have changed the remote object.
            try:
                observed = (await self.client.get_workflow_definition(self.project, self.code))['data']
                state = '定义未变' if observed == data else '定义有变更'
            except (DSClientError, KeyError, TypeError):
                state = '定义回读失败'
            raise ToolError(f'更新未确认（{exc.code}），{state}，请核对调度，禁止自动重发') from exc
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
            # DS recomputes resourceIds on a single task update. Empty bindings
            # may round-trip as "" even if the workflow log originally used null.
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
            current = (await self.client.get_task_definition(self.project, target))['data']
            if (str(current.get('projectCode')) != self.project or str(current.get('code')) != target
                    or current.get('version') != updated['version']
                    or current.get('taskParams') != updated.get('taskParams')):
                raise ToolError('单任务详情与工作流回读不一致')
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

    async def start_workflow(self, *, start_params: dict[str, str] | None = None,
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
        start_params_text = json.dumps(params, ensure_ascii=False, sort_keys=True) if params else None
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
        action = 'workflow.backfill' if backfill else 'workflow.start'
        request = self.request(action=action, start_params=params, backfill_start=backfill_start,
                               backfill_end=backfill_end, worker_group=worker_group, tenant_code=tenant_code)
        baseline = {'id': root.get('id'), 'version': root.get('version'), 'releaseState': root.get('releaseState'),
                    'scheduleId': schedule.get('id'), 'scheduleReleaseState': schedule.get('releaseState')}
        self.authorize(request, baseline, [(action, operation)])
        latest, latest_schedule = await self.snapshot()
        if latest != root or latest_schedule != schedule:
            raise ToolError('启动前工作流或调度基线变化')
        fields = {'processDefinitionCode': int(self.code), 'scheduleTime': schedule_time,
                  'failureStrategy': 'END', 'warningType': 'NONE', 'processInstancePriority': 'MEDIUM',
                  'workerGroup': worker_group, 'tenantCode': tenant_code, 'execType': exec_type,
                  'version': int(root['version'])}
        if run_mode:
            fields['runMode'] = run_mode
        if start_params_text:
            fields['startParams'] = start_params_text
        result = await self.send(operation, fields, '')
        trigger = result.get('triggerCode', result.get('code')) if isinstance(result, dict) else result
        if isinstance(trigger, bool) or not str(trigger).isdecimal() or int(str(trigger)) < 1:
            raise ToolError('DS 未返回有效 triggerCode；启动结果待核对，禁止重试')
        self.result_trigger_code = str(trigger)
        payload = await self.client.list_instances_by_trigger(self.project, str(trigger))
        rows = payload.get('data', payload) if isinstance(payload, dict) else payload
        if isinstance(rows, dict):
            rows = rows.get('totalList', rows.get('list'))
        if not isinstance(rows, list) or not rows:
            raise ToolError('启动已接受但 trigger 尚无实例回读；结果待核对，禁止重试')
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
                'backfill': backfill, 'version': str(root['version']), 'verified': True}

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
        if self.code in self.policy.allowed_workflows:
            return
        with self.sessions() as session:
            job = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == creation_key))
            if (self.tool != 'release_workflow' or not job or job.kind != 'create_workflow_offline' or job.status != 'succeeded' or
                    job.project_code != self.project or job.workflow_code != self.code or
                    self.name not in self.policy.allowed_workflow_create_names):
                raise ToolError('工作流不在服务端授权范围')
            self.scope = self.name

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

