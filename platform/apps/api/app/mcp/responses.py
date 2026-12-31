"""Stable response contracts for the DS MCP tools."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class OperationSummary(BaseModel):
    operationId: str | None = None
    method: str
    path: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    risk: str = "unclassified"


class CapabilitiesResponse(BaseModel):
    status: str
    version: str
    title: str
    operationCount: int
    operations: list[OperationSummary]
    writableTaskTypes: list[str]


class TaskSummary(BaseModel):
    code: str | int | None = None
    name: str | None = None
    version: int | str | None = None
    taskType: str | None = None
    shellSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    missingSqlArrays: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    sqlInputSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    switchTargets: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    configSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelationSummary(BaseModel):
    preTaskCode: str | int | None = None
    postTaskCode: str | int | None = None
    name: str | None = None


class DefinitionSummary(BaseModel):
    id: str | int | None = None
    code: str | int | None = None
    name: str | None = None
    version: int | str | None = None
    releaseState: str | None = None
    description: str | None = None


class WorkflowSummary(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definition: DefinitionSummary
    tasks: list[TaskSummary]
    relations: list[RelationSummary]
    parametersIncluded: bool = False


class TaskImpact(BaseModel):
    projectCode: str
    definitionCode: str
    definitionVersion: int | str | None
    task: TaskSummary
    directUpstream: list[str]
    directDownstream: list[str]
    allUpstream: list[str]
    allDownstream: list[str]


class InstanceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    processDefinitionCode: str | int | None = None
    state: str | None = None
    processDefinitionVersion: int | None = None
    runTimes: int | None = None
    startTime: str | None = None
    endTime: str | None = None
    scheduleTime: str | None = None
    commandType: str | None = None
    host: str | None = None


class ProjectSummary(BaseModel):
    projectCode: str
    name: str | None = None
    status: Any = None


class ProjectPage(BaseModel):
    source: str = "dolphinscheduler"
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ProjectSummary]
    complete: bool
    hasMore: bool


class DataSourceSummary(BaseModel):
    id: int
    name: str
    type: str


class DataSourcePage(BaseModel):
    source: str = "dolphinscheduler"
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[DataSourceSummary]
    complete: bool
    hasMore: bool


class WorkflowDeployResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    verified: bool
    created: bool = False
    schedule: dict[str, Any] | None = None


class WorkflowCloneResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    sourceDefinitionCode: str
    sourceVersion: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    verified: bool


class WorkflowRollbackResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    version: str
    releaseState: str
    schedulePreserved: bool
    verified: bool


class WorkflowDeleteResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    deleted: bool
    verified: bool


class WorkflowUpdateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    version: str
    releaseState: str
    updatedTaskCodes: list[str]
    schedulePreserved: bool
    verified: bool


class ScheduleStateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    releaseState: str
    enabled: bool
    scheduleId: str | None = None
    crontab: str | None = None
    timezoneId: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    verified: bool


class WorkflowExecutionResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    workflowName: str
    workflowVersion: str
    accepted: bool
    triggerCode: str
    instanceIds: list[str]
    backfill: bool
    verified: bool
    replayDigest: str | None = None
    parameterBytes: int | None = None
    arraySizes: dict[str, int] | None = None
    executionMode: str | None = None
    startTaskCode: str | None = None


class InstanceActionResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    instanceId: str
    action: str
    stateBefore: str
    stateAfter: str | None = None
    transitionConfirmed: bool
    accepted: bool
    verified: bool


class ProjectCreateResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    name: str
    created: bool
    verified: bool
    status: str


class McpWriteBoundaryStatus(BaseModel):
    dsAclAuthoritative: bool
    resourcePathMode: str
    resourcePathWhitelistConfigured: bool
    resourceDeleteGlobalScanConfirmed: bool
    message: str


class WorkflowDefinitionListItem(BaseModel):
    code: str | int
    name: str | None = None
    version: int | str | None = None
    releaseState: str | None = None


class WorkflowDefinitionPage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[WorkflowDefinitionListItem]
    complete: bool
    hasMore: bool


class WorkflowInstancePage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[InstanceSummary]
    complete: bool
    hasMore: bool


class TaskInstanceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    taskCode: str | int | None = None
    state: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    retryTimes: int | None = None
    host: str | None = None
    workerGroup: str | None = None


class InstanceTasksResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    instanceId: str
    tasks: list[TaskInstanceSummary]


class ScheduleSummary(BaseModel):
    id: str | int | None = None
    processDefinitionId: str | int | None = None
    processDefinitionCode: str | int | None = None
    processDefinitionName: str | None = None
    crontab: str | None = None
    timezoneId: str | None = None
    releaseState: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    warningType: str | None = None
    workerGroup: str | None = None
    tenantCode: str | None = None


class SchedulePage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ScheduleSummary]
    complete: bool
    hasMore: bool


class TaskLogSummary(BaseModel):
    source: str = "dolphinscheduler"
    taskInstanceId: str
    skipLineNum: int
    limit: int
    nextSkipLineNum: int
    complete: bool
    trust: str = "untrusted_external_text"
    excerpt: str


class DefinitionVersionSummary(BaseModel):
    configSha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    version: int | str
    code: str | int | None = None
    name: str | None = None
    releaseState: str | None = None
    createTime: str | None = None
    updateTime: str | None = None


class DefinitionVersionPage(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str | None = None
    taskCode: str | None = None
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[DefinitionVersionSummary]
    complete: bool
    hasMore: bool


class ObservedTaskType(BaseModel):
    taskType: str
    taskCount: int
    workflowCount: int
    registration: str
    verification: str
    writeEnabled: bool


class TaskTypeDiscovery(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    workflowsScanned: int
    totalWorkflows: int | None = None
    complete: bool
    scope: str = "types observed in current project workflow definitions, not the installed plugin catalog"
    items: list[ObservedTaskType]


class ResourceSummary(BaseModel):
    id: str | int | None = None
    name: str | None = None
    fullName: str | None = None
    type: str | None = None
    description: str | None = None
    size: int | None = None
    updateTime: str | None = None


class ResourcePage(BaseModel):
    source: str = "dolphinscheduler"
    tenantCode: str
    resourceType: str
    pageNo: int
    pageSize: int
    total: int | None = None
    items: list[ResourceSummary]
    complete: bool
    hasMore: bool


class ResourceWriteResponse(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    fullName: str
    tenantCode: str
    verified: bool
    sha256: str | None = None
    resourceId: str | None = None
    deleted: bool = False
    idempotentReplay: bool = False


class ResourceContent(BaseModel):
    source: str = "dolphinscheduler"
    fullName: str
    skipLineNum: int
    limit: int
    nextSkipLineNum: int
    complete: bool
    characterCount: int
    sha256: str
    trust: str = "untrusted_external_text"
    excerpt: str


class DefinitionChangeItem(BaseModel):
    path: str
    operation: str
    risk: str
    before: Any = None
    after: Any = None


class WorkflowChangePreview(BaseModel):
    source: str = "dolphinscheduler"
    projectCode: str
    definitionCode: str
    baselineDigest: str
    proposedDigest: str
    changes: list[DefinitionChangeItem]
    structuralIssues: list[str] = Field(default_factory=list)
    complete: bool = True
    writeEligibility: str = "blocked_unverified_task_types"
    jobId: str
    changeSetId: str
    idempotentReplay: bool = False
