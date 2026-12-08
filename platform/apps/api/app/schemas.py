from pydantic import BaseModel


class RunSummary(BaseModel):
    id: str
    taskName: str
    status: str
    summary: str
    happenedAt: str


class ProjectOverview(BaseModel):
    id: str
    name: str
    isDemo: bool
    taskCount: int
    modules: list[str]
    recentRuns: list[RunSummary]


class UnitData(BaseModel):
    label: str
    unitId: str
    version: str
    detail: str
    inputs: list[str]
    outputs: list[str]
    executor: str


class UnitNode(BaseModel):
    id: str
    type: str
    position: dict[str, float]
    data: UnitData


class TaskEdge(BaseModel):
    id: str
    source: str
    target: str
    label: str | None = None


class TaskDefinition(BaseModel):
    id: str
    name: str
    projectId: str
    status: str
    revision: str
    isDemo: bool
    description: str
    nodes: list[UnitNode]
    edges: list[TaskEdge]
