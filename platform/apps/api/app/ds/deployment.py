"""DS 3.2 deployments. Keep task scripts in memory only."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.ds.jobs import (approved_for_change, create_change_set, create_job, record_tool_call,
                         request_approval, request_digest, transition_job)
from app.ds.policy import PolicyService
from app.models import AgentJob, Approval, ChangeSet, ToolCall, now


class Step(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    command: str = Field(min_length=1, max_length=65536)
    dependencies: list[str]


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


def definition_fields(name, steps, codes, worker):
    if not steps or len(steps) > 100 or len(steps) != len(set(codes)) or len(codes) != len(steps):
        raise ToolError('工作流任务数量或编码无效')
    if len({s.name for s in steps}) != len(steps) or len({s.id for s in steps}) != len(steps):
        raise ToolError('任务名称或标识重复')
    mapping, levels, tasks, edges, locations = {}, {}, [], [], []
    for step, raw in zip(steps, codes):
        if not step.command.strip() or not step.name.strip() or not re.fullmatch('[1-9][0-9]*', str(raw)):
            raise ToolError('缺少执行命令、名称或任务编码')
        if len(set(step.dependencies)) != len(step.dependencies) or not set(step.dependencies) <= mapping.keys():
            raise ToolError('任务需要按依赖排序，且上游不可重复或缺失')
        code = int(raw)
        layer = 1 + max((levels[d] for d in step.dependencies), default=-1)
        locations.append(dict(taskCode=code, x=100 + 500 * layer, y=100 + 180 * list(levels.values()).count(layer)))
        levels[step.id] = layer
        mapping[step.id] = code
        params = dict(rawScript=step.command, localParams=[], resourceList=[])
        tasks.append(dict(code=code, name=step.name, taskType='SHELL', taskParams=json.dumps(params),
                          taskPriority='MEDIUM', workerGroup=worker or 'default', flag='YES',
                          failRetryTimes=0, failRetryInterval=1, timeoutFlag='CLOSE', timeout=0,
                          environmentCode=-1, delayTime=0))
        for pre in [mapping[d] for d in step.dependencies] or [0]:
            edges.append(dict(preTaskCode=pre, postTaskCode=code, preTaskVersion=0 if not pre else 1,
                              postTaskVersion=1, conditionType=0, conditionParams='{}', name=''))
    return dict(name=name, locations=json.dumps(locations), taskDefinitionJson=json.dumps(tasks),
                taskRelationJson=json.dumps(edges), globalParams='[]')


def verify_definition(data, fields):
    def unpack(value):
        return json.loads(value) if isinstance(value, str) else value

    def tasks(rows):
        return sorted((int(t['code']), t['name'], t['taskType'], t['workerGroup'],
                       unpack(t['taskParams'])['rawScript']) for t in rows)

    def edges(rows):
        return sorted((int(t['preTaskCode']), int(t['postTaskCode'])) for t in rows)

    if (tasks(data['taskDefinitionList']) != tasks(unpack(fields['taskDefinitionJson'])) or
            edges(data['processTaskRelationList']) != edges(unpack(fields['taskRelationJson'])) or
            unpack(data['processDefinition']['locations']) != unpack(fields['locations'])):
        raise ToolError('工作流任务、依赖或布局回读不一致')


class Deployment:
    def __init__(self, client, sessions, policy, tool, project, code, name, version, key):
        self.client, self.sessions, self.policy = client, sessions, policy
        self.tool, self.project, self.code, self.name, self.version, self.key = tool, project, code, name, version, key
        self.job_id = None
        self.scope = None
        self.operations = []

    async def definition(self):
        data = (await self.client.get_workflow_definition(self.project, self.code))['data']
        root = data['processDefinition']
        if (str(root['projectCode']) != self.project or str(root['code']) != self.code or
                root['name'] != self.name or not root['id'] or root['releaseState'] not in ('ONLINE', 'OFFLINE') or
                not root['version'] or (self.version and str(root['version']) != self.version)):
            raise ToolError('工作流身份、版本或状态不匹配')
        return data

    async def find(self):
        rows = await pages(lambda n: self.client.list_workflow_definitions(self.project, n, 100), 'code')
        found = [row for row in rows if row.get('name') == self.name]
        if len(found) > 1:
            raise ToolError('工作流重名')
        return str(found[0]['code']) if found else None

    async def snapshot(self):
        root = (await self.definition())['processDefinition']
        instances = await pages(lambda n: self.client.list_workflow_instances(self.project, self.code, n, 100), 'id')
        for row in instances:
            if str(row['processDefinitionCode']) != self.code or row['state'] not in {'SUCCESS', 'FAILURE', 'FAILED', 'STOP', 'STOPPED', 'CANCEL', 'CANCELED'}:
                raise ToolError('存在活动实例或实例身份、状态未知')
        schedules = await pages(lambda n: self.client.list_schedules(self.project, str(root['id']), n, 100, self.code), 'id')
        if len(schedules) > 1:
            raise ToolError('一个工作流存在多条定时，拒绝自动变更')
        for row in schedules:
            if (str(row['processDefinitionCode']) != self.code or row['releaseState'] not in ('ONLINE', 'OFFLINE') or
                    str(row.get('processDefinitionId', root['id'])) != str(root['id'])):
                raise ToolError('调度身份或状态不匹配')
        return root, schedules[0] if schedules else {}

    def authorize(self, request, baseline, actions):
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
            else:
                raise ToolError('已有未决作业，请先核对 DS 状态，禁止重发')
            count = session.scalar(select(func.count()).select_from(ToolCall).join(AgentJob).where(
                AgentJob.project_code == self.project, ToolCall.started_at >= now() - timedelta(hours=1),
                ToolCall.outcome == 'dispatched'))
            for i, (action, op) in enumerate(actions):
                decision = PolicyService(self.policy).evaluate(
                    action=action, operation_id=op, operation_reviewed=True, project_code=self.project,
                    workflow_code=self.code or '', created_name=self.scope, baseline_present=True,
                    no_active_instances=True, idempotency_key=self.key, recent_action_count=count + i,
                    approval_id=approval.id if approval else None, proposed_change_digest=digest,
                    approval_change_digest=approval.change_digest if approval else None)
                if decision.outcome == 'approval_required':
                    if created:
                        request_approval(session, job, change)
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
        if not self.operations or self.operations.pop(0) != operation:
            raise ToolError('写入动作与审批不一致')
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            if job.status != 'executing' or job.cancel_requested:
                raise ToolError('作业已停止')
            record_tool_call(session, job_id=job.id, tool_name='dolphinscheduler_' + self.tool,
                             operation_id=operation, request=fields, outcome='dispatched', ds_object_id=target or None)
            session.commit()
        return (await self.client.deploy_operation(operation, self.project, target, fields)).get('data')

    def finish(self, ok):
        if not self.job_id:
            return
        with self.sessions() as session:
            job = session.get(AgentJob, self.job_id)
            job.workflow_code = self.code
            transition_job(session, job, status='succeeded' if ok else 'reconcile_required',
                           stage='verified' if ok else 'readback_required', expected_revision=job.revision)
            session.commit()

    async def disable(self, worker, tenant, creation_key):
        self.check_scope(creation_key)
        root, current = await self.snapshot()
        if root['releaseState'] != 'ONLINE':
            raise ToolError('工作流未发布，拒绝停用调度')
        if not current or current.get('releaseState') != 'ONLINE':
            return root, current
        base = {key: root[key] for key in ('id', 'version', 'releaseState')}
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

    async def create(self, steps, worker):
        self.scope = self.name
        request = self.request(steps=[s.model_dump() for s in steps], worker=worker)
        fields = definition_fields(self.name, steps, list(range(1, len(steps)+1)), worker)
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
            codes = {t['name']: t['code'] for t in data['taskDefinitionList']}
            verify_definition(data, definition_fields(self.name, steps, [codes[s.name] for s in steps], worker))
            return self.result(data['processDefinition'])
        self.authorize(request, {'absent': True}, [('definition.create', 'genTaskCodeList'),
                                                   ('definition.create', 'createProcessDefinition')])
        codes = await self.send('genTaskCodeList', {'genNum': len(steps)})
        fields = definition_fields(self.name, steps, codes, worker)
        if await self.find():
            raise ToolError('同名工作流已出现')
        created = await self.send('createProcessDefinition', fields)
        self.code = await self.find()
        if not self.code or str(created['code']) != self.code:
            raise ToolError('新建工作流身份回读失败')
        data = await self.definition()
        root = data['processDefinition']
        if root['releaseState'] != 'OFFLINE':
            raise ToolError('新建工作流未处于 OFFLINE')
        verify_definition(data, fields)
        self.finish(True)
        return self.result(root)

    def check_scope(self, creation_key):
        if self.code in self.policy.allowed_workflows:
            return
        with self.sessions() as session:
            job = session.scalar(select(AgentJob).where(AgentJob.idempotency_key == creation_key))
            if (not job or job.kind != 'save_workflow_offline' or job.status != 'succeeded' or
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

