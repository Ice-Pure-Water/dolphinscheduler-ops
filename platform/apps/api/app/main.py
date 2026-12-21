from contextlib import asynccontextmanager
from typing import Any
import logging
import os
import re
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Header
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import AuditEvent, ConnectionInstance, Project, ProjectModule, Run, Task, UnitAttempt
from app.demo_data import PROJECT as LEGACY_PROJECT, TASK as LEGACY_TASK
from app.schemas import ProjectOverview, TaskDefinition
from app.agent_providers import router as agents_router
from app.ds.router import router as ds_router

log = logging.getLogger("platform.api")
MODULES = [
    {"id": "jp.file", "name": "JP 文件处理", "kind": "execution", "version": "0.4.0", "capabilities": ["unit.parse", "unit.validate"], "unitCount": 17, "dependencies": []},
    {"id": "hive.connector", "name": "Hive", "kind": "connector", "connectionKind": "hive", "configFields": [{"name": "metastoreUri", "label": "Metastore URI", "type": "url", "required": True}, {"name": "database", "label": "数据库", "type": "string", "required": True}, {"name": "storageUri", "label": "存储 URI", "type": "url", "required": False}], "secretFields": ["username", "password"], "authMode": "basic", "version": "0.2.0", "capabilities": ["connection.hive"], "unitCount": 1, "dependencies": []},
    {"id": "postgresql.connector", "name": "PostgreSQL", "kind": "connector", "connectionKind": "postgresql", "configFields": [{"name": "host", "label": "主机", "type": "string", "required": True}, {"name": "port", "label": "端口", "type": "number", "required": True}, {"name": "database", "label": "数据库", "type": "string", "required": True}, {"name": "username", "label": "用户名", "type": "string", "required": False}], "secretFields": ["password"], "authMode": "password", "version": "0.1.0", "capabilities": ["connection.postgresql"], "unitCount": 0, "dependencies": []},
    {"id": "starrocks.connector", "name": "StarRocks", "kind": "connector", "connectionKind": "starrocks", "configFields": [{"name": "host", "label": "FE 主机", "type": "string", "required": True}, {"name": "port", "label": "端口", "type": "number", "required": True}, {"name": "database", "label": "数据库", "type": "string", "required": True}, {"name": "username", "label": "用户名", "type": "string", "required": False}], "secretFields": ["password"], "authMode": "password", "version": "0.1.0", "capabilities": ["connection.starrocks"], "unitCount": 0, "dependencies": []},
    {"id": "elasticsearch.connector", "name": "Elasticsearch", "kind": "connector", "connectionKind": "elasticsearch", "configFields": [{"name": "url", "label": "URL", "type": "url", "required": True}, {"name": "indexPrefix", "label": "索引前缀", "type": "string", "required": False}], "secretFields": ["apiKey", "username", "password"], "authMode": "api_key_or_basic", "version": "0.1.0", "capabilities": ["connection.elasticsearch"], "unitCount": 0, "dependencies": []},
    {"id": "dolphinscheduler.connector", "name": "DolphinScheduler", "kind": "connector", "connectionKind": "dolphinscheduler", "configFields": [{"name": "apiUrl", "label": "API URL", "type": "url", "required": True}, {"name": "projectCode", "label": "项目编码", "type": "string", "required": True}], "secretFields": ["apiKey"], "authMode": "api_key", "authModes": ["api_key", "oauth_session"], "version": "0.1.0", "capabilities": ["connection.dolphinscheduler"], "unitCount": 0, "dependencies": []},
    {"id": "run.observe", "name": "运行观测", "kind": "observability", "version": "0.1.0", "capabilities": ["run.observe"], "unitCount": 0, "dependencies": []},
    {"id": "ds.adapter", "name": "DolphinScheduler 执行适配器", "kind": "execution", "version": "0.1.0", "capabilities": ["execution.submit"], "unitCount": 0, "dependencies": ["run.observe"]},
]
CONNECTOR_MODULES = {m["id"]: m for m in MODULES if m["kind"] == "connector"}
MODULE_ID_BY_KIND = {m["connectionKind"]: m["id"] for m in CONNECTOR_MODULES.values()}
MODULE_ID_BY_KIND["pgsql"] = MODULE_ID_BY_KIND["postgresql"]
SECRET_KEYS = re.compile(r"password|passwd|token|secret|api.?key|private.?key|credential", re.I)


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    status: str = "active"

class ProjectPatch(BaseModel):
    revision: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    status: str | None = None


class TaskIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    status: str = "draft"
    graph: dict[str, Any] = Field(default_factory=dict)
    revision: int | None = None

    @model_validator(mode="after")
    def validate_task_graph(self):
        validate_graph(self.graph)
        return self

class TaskPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = None
    status: str | None = None
    graph: dict[str, Any] | None = None
    revision: int | None = None

    @model_validator(mode="after")
    def validate_task_graph(self):
        if self.graph is not None:
            validate_graph(self.graph)
        return self


def validate_graph(graph: dict[str, Any]) -> None:
    """Reject malformed and cyclic task graphs while allowing an empty draft."""
    if not graph:
        return
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("任务图必须包含 nodes 和 edges 数组")
    ids: list[str] = []
    for index, node in enumerate(nodes):
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"].strip():
            raise ValueError(f"任务图节点 {index + 1} 缺少有效 id")
        if not isinstance(node.get("data", {}), dict):
            raise ValueError(f"任务图节点 {node['id']} 的 data 必须是对象")
        ids.append(node["id"])
    if len(ids) != len(set(ids)):
        raise ValueError("任务图节点 id 不能重复")
    known = set(ids)
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in ids}
    for index, edge in enumerate(edges):
        if not isinstance(edge, dict):
            raise ValueError(f"任务图连线 {index + 1} 必须是对象")
        source, target = edge.get("source"), edge.get("target")
        if not isinstance(source, str) or not isinstance(target, str) or source not in known or target not in known:
            raise ValueError(f"任务图连线 {index + 1} 引用了不存在的节点")
        adjacency[source].append(target)
    visiting: set[str] = set()
    visited: set[str] = set()
    def visit(node_id: str) -> None:
        if node_id in visiting:
            raise ValueError("任务图必须是无环有向图")
        if node_id in visited:
            return
        visiting.add(node_id)
        for target in adjacency[node_id]:
            visit(target)
        visiting.remove(node_id)
        visited.add(node_id)
    for node_id in ids:
        visit(node_id)


class ConnectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    projectId: str
    name: str = Field(min_length=1, max_length=120)
    moduleId: str | None = None
    connectionType: str | None = Field(default=None, validation_alias=AliasChoices("connectionType", "typeId"))
    environment: str = "dev"
    settings: dict[str, Any] = Field(default_factory=dict, validation_alias=AliasChoices("settings", "config"))
    secretRef: str | None = None
    authMode: str | None = None
    clearSecretRef: bool = False
    status: str = "draft"
    revision: int | None = None

    @model_validator(mode="before")
    @classmethod
    def refuse_secrets(cls, value):
        def walk(obj):
            if isinstance(obj, dict):
                for key, val in obj.items():
                    if SECRET_KEYS.search(str(key)) and key.lower() not in {"secretref", "secret_ref", "clearsecretref"}:
                        raise ValueError("明文凭据字段不允许提交；请使用外部密钥引用")
                    walk(val)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)
        if isinstance(value, dict):
            walk(value)
        return value

    @model_validator(mode="after")
    def require_module_or_legacy_type(self):
        if not self.moduleId and not self.connectionType:
            raise ValueError("必须提供 moduleId 或兼容连接类型字段")
        return self

    @model_validator(mode="after")
    def validate_secret_reference(self):
        if self.secretRef is not None and not re.match(r"^(vault|secret)://\S+$", self.secretRef.strip(), re.I):
            raise ValueError("secretRef 仅接受 vault:// 或 secret:// 外部密钥引用")
        if self.clearSecretRef and self.secretRef:
            raise ValueError("clearSecretRef=true 时不可同时设置 secretRef")
        return self


def db():
    with SessionLocal() as session:
        yield session


@asynccontextmanager
async def lifespan(_app):
    if getattr(_app.state, "skip_startup_db", False):
        yield
        return
    migration_config = AlembicConfig(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(migration_config, "head")
    with SessionLocal() as session:
        if not session.get(Project, LEGACY_PROJECT.id):
            session.add(Project(id=LEGACY_PROJECT.id, name=LEGACY_PROJECT.name, description="本地演示项目", is_demo=True))
            session.add(Task(id=LEGACY_TASK.id, project_id=LEGACY_PROJECT.id, name=LEGACY_TASK.name, description=LEGACY_TASK.description,
                             graph={"nodes": [n.model_dump() for n in LEGACY_TASK.nodes], "edges": [e.model_dump(exclude_none=True) for e in LEGACY_TASK.edges]}))
            session.commit()
    yield


app = FastAPI(title="织流数据开发平台 API", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[origin.strip() for origin in os.getenv("AGENT_CHAT_ALLOWED_ORIGINS", "http://127.0.0.1:5173,http://localhost:5173").split(",") if origin.strip()], allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"], allow_headers=["*"])
app.include_router(agents_router)
app.include_router(ds_router)


@app.exception_handler(ValueError)
async def value_error(_request, exc):
    return __import__("fastapi").responses.JSONResponse(status_code=422, content={"error": {"code": "invalid_input", "message": str(exc)}})

@app.exception_handler(RequestValidationError)
async def request_validation_error(_request: Request, _exc: RequestValidationError):
    return __import__("fastapi").responses.JSONResponse(status_code=422, content={"error": {"code": "invalid_input", "message": "请求参数无效"}})


def record(db: Session, kind: str, object_id: str, action: str, detail: str = ""):
    db.add(AuditEvent(object_type=kind, object_id=object_id, action=action, detail=detail))

def check_revision(current: int, body_revision: int | None, if_match: str | None, kind: str):
    expected = body_revision
    if if_match is not None:
        try: header_revision = int(if_match.strip('"'))
        except ValueError: raise HTTPException(400, detail={"code": "invalid_if_match", "message": "If-Match 必须是修订号"})
        if expected is not None and expected != header_revision: raise HTTPException(400, detail={"code": "revision_mismatch", "message": "请求中的修订号不一致"})
        expected = header_revision
    if expected is not None and expected != current: raise HTTPException(409, detail={"code": "revision_conflict", "message": f"{kind}已被更新，请刷新后重试"})


def project_dict(p: Project, db: Session):
    return {"id": p.id, "name": p.name, "description": p.description, "status": p.status, "revision": p.revision, "isDemo": p.is_demo, "taskCount": len(db.scalars(select(Task).where(Task.project_id == p.id, Task.status != "archived")).all()), "createdAt": p.created_at.isoformat()}


def task_dict(t: Task):
    graph = t.graph or {}
    return {"id": t.id, "projectId": t.project_id, "name": t.name, "description": t.description, "status": t.status, "revision": t.revision, "isDemo": False, "nodes": graph.get("nodes", []), "edges": graph.get("edges", []), "graph": graph}


def connection_dict(c: ConnectionInstance):
    module = CONNECTOR_MODULES.get(c.module_id or "")
    connection_kind = module["connectionKind"] if module else c.connection_type
    auth_mode = module["authMode"] if c.auth_mode == "module" and module else c.auth_mode
    return {"id": c.id, "projectId": c.project_id, "name": c.name, "moduleId": c.module_id, "connectionType": connection_kind, "typeId": connection_kind, "environment": c.environment, "settings": c.settings or {}, "config": c.settings or {}, "authMode": auth_mode, "hasSecretRef": bool(c.secret_ref), "status": c.status, "revision": c.revision}


def resolve_connector(payload: ConnectionIn, effective_secret_ref: str | None = None, current_auth_mode: str | None = None) -> tuple[str, str, str]:
    module_id = payload.moduleId
    if module_id is None and payload.connectionType is not None:
        module_id = MODULE_ID_BY_KIND.get(payload.connectionType.lower())
    module = CONNECTOR_MODULES.get(module_id or "")
    if module is None:
        raise HTTPException(422, detail={"code": "unknown_connector_module", "message": "未知或非连接器模块"})
    kind = module["connectionKind"]
    legacy_kind = "postgresql" if payload.connectionType and payload.connectionType.lower() == "pgsql" else payload.connectionType.lower() if payload.connectionType else None
    if legacy_kind and legacy_kind != kind:
        raise HTTPException(422, detail={"code": "connector_type_mismatch", "message": "moduleId 与兼容连接类型不一致"})
    auth_mode = payload.authMode or current_auth_mode or module["authMode"]
    if auth_mode not in module.get("authModes", [module["authMode"]]):
        raise HTTPException(422, detail={"code": "unsupported_auth_mode", "message": "该连接器不支持所选认证方式"})
    allowed_settings = {field["name"] for field in module["configFields"]}
    unknown_settings = set(payload.settings) - allowed_settings
    if unknown_settings:
        raise HTTPException(422, detail={"code": "unknown_config_fields", "message": f"连接配置包含未声明字段：{', '.join(sorted(unknown_settings))}"})
    missing = [field["name"] for field in module["configFields"] if field["required"] and not str(payload.settings.get(field["name"], "")).strip()]
    if missing:
        raise HTTPException(422, detail={"code": "connector_config_required", "message": f"缺少必填连接配置：{', '.join(missing)}"})
    if auth_mode == "api_key" and not effective_secret_ref:
        raise HTTPException(422, detail={"code": "secret_ref_required", "message": "该连接器要求配置外部 API Key 引用"})
    if auth_mode == "oauth_session" and effective_secret_ref:
        raise HTTPException(422, detail={"code": "unused_secret_ref", "message": "OAuth 会话模式不能保留未使用的 API Key，请先清空旧密钥引用"})
    return module["id"], kind, auth_mode


@app.get("/api/v1/health")
def health():
    return {"status": "ok", "isDemo": False, "externalConnections": False, "database": "local-sqlite"}


@app.get("/api/v1/projects")
def projects(db: Session = Depends(db), q: str = "", status: str | None = None, limit: int = Query(100, ge=1, le=200)):
    stmt = select(Project).where(Project.status != "archived")
    if q:
        stmt = stmt.where(Project.name.ilike(f"%{q}%"))
    if status:
        stmt = stmt.where(Project.status == status)
    return [project_dict(p, db) for p in db.scalars(stmt.order_by(Project.created_at.desc()).limit(limit)).all()]


@app.post("/api/v1/projects", status_code=201)
def create_project(payload: ProjectIn, db: Session = Depends(db)):
    p = Project(**payload.model_dump())
    db.add(p); db.flush(); record(db, "project", p.id, "created"); db.commit(); db.refresh(p)
    return project_dict(p, db)


@app.get("/api/v1/projects/{project_id}")
def get_project(project_id: str, db: Session = Depends(db)):
    p = db.get(Project, project_id)
    if not p: raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    return project_dict(p, db)


@app.patch("/api/v1/projects/{project_id}")
def update_project(project_id: str, payload: ProjectPatch, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    p = db.get(Project, project_id)
    if not p: raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    check_revision(p.revision, payload.revision, if_match, "项目")
    for k, v in payload.model_dump(exclude_unset=True, exclude={"revision"}).items(): setattr(p, k, v)
    p.revision += 1; record(db, "project", p.id, "updated"); db.commit(); db.refresh(p)
    return project_dict(p, db)


@app.delete("/api/v1/projects/{project_id}")
def archive_project(project_id: str, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    p = db.get(Project, project_id)
    if not p: raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    check_revision(p.revision, None, if_match, "项目")
    p.status = "archived"; p.revision += 1; record(db, "project", p.id, "archived"); db.commit()
    return {"id": p.id, "status": p.status}


@app.get("/api/v1/projects/{project_id}/tasks")
def project_tasks(project_id: str, db: Session = Depends(db), q: str = "", status: str | None = None, limit: int = Query(100, ge=1, le=200)):
    if not db.get(Project, project_id): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    stmt = select(Task).where(Task.project_id == project_id, Task.status != "archived")
    if q: stmt = stmt.where(Task.name.ilike(f"%{q}%"))
    if status: stmt = stmt.where(Task.status == status)
    return [task_dict(t) for t in db.scalars(stmt.limit(limit)).all()]


@app.get("/api/v1/tasks")
def all_tasks(db: Session = Depends(db), projectId: str | None = None, q: str = "", status: str | None = None, limit: int = Query(100, ge=1, le=200)):
    """Return active local tasks for the cross-project task and dashboard views."""
    stmt = select(Task).where(Task.status != "archived")
    if projectId: stmt = stmt.where(Task.project_id == projectId)
    if q: stmt = stmt.where(Task.name.ilike(f"%{q}%"))
    if status: stmt = stmt.where(Task.status == status)
    return [task_dict(t) for t in db.scalars(stmt.order_by(Task.created_at.desc()).limit(limit)).all()]


@app.post("/api/v1/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: str, payload: TaskIn, db: Session = Depends(db)):
    if not db.get(Project, project_id): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    t = Task(project_id=project_id, **payload.model_dump(exclude={"revision"})); db.add(t); db.flush(); record(db, "task", t.id, "created"); db.commit(); db.refresh(t)
    return task_dict(t)


@app.get("/api/v1/tasks/{task_id}")
def get_task(task_id: str, db: Session = Depends(db)):
    t = db.get(Task, task_id)
    if not t: raise HTTPException(404, detail={"code": "task_not_found", "message": "任务不存在"})
    return task_dict(t)


@app.patch("/api/v1/tasks/{task_id}")
def update_task(task_id: str, payload: TaskPatch, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    t = db.get(Task, task_id)
    if not t: raise HTTPException(404, detail={"code": "task_not_found", "message": "任务不存在"})
    check_revision(t.revision, payload.revision, if_match, "任务")
    for k, v in payload.model_dump(exclude={"revision"}, exclude_unset=True).items(): setattr(t, k, v)
    t.revision += 1; record(db, "task", t.id, "updated"); db.commit(); db.refresh(t)
    return task_dict(t)


@app.delete("/api/v1/tasks/{task_id}")
def archive_task(task_id: str, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    t = db.get(Task, task_id)
    if not t: raise HTTPException(404, detail={"code": "task_not_found", "message": "任务不存在"})
    check_revision(t.revision, None, if_match, "任务")
    t.status = "archived"; t.revision += 1; record(db, "task", t.id, "archived"); db.commit()
    return {"id": t.id, "status": t.status}


@app.get("/api/v1/connections")
def connections(db: Session = Depends(db), projectId: str | None = None, q: str = "", limit: int = Query(100, ge=1, le=200)):
    stmt = select(ConnectionInstance).where(ConnectionInstance.status != "archived")
    if projectId: stmt = stmt.where(ConnectionInstance.project_id == projectId)
    if q: stmt = stmt.where(ConnectionInstance.name.ilike(f"%{q}%"))
    return [connection_dict(c) for c in db.scalars(stmt.limit(limit)).all()]


@app.post("/api/v1/connections", status_code=201)
def create_connection(payload: ConnectionIn, db: Session = Depends(db)):
    if not db.get(Project, payload.projectId): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    effective_secret_ref = None if payload.clearSecretRef else payload.secretRef
    module_id, connection_kind, auth_mode = resolve_connector(payload, effective_secret_ref)
    c = ConnectionInstance(project_id=payload.projectId, name=payload.name, module_id=module_id, connection_type=connection_kind, environment=payload.environment, settings=payload.settings, secret_ref=None if payload.clearSecretRef else payload.secretRef, auth_mode=auth_mode, status=payload.status)
    db.add(c); db.flush(); record(db, "connection", c.id, "created"); db.commit(); db.refresh(c)
    return connection_dict(c)


@app.patch("/api/v1/connections/{connection_id}")
def update_connection(connection_id: str, payload: ConnectionIn, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    c = db.get(ConnectionInstance, connection_id)
    if not c: raise HTTPException(404, detail={"code": "connection_not_found", "message": "连接不存在"})
    check_revision(c.revision, payload.revision, if_match, "连接")
    effective_secret_ref = None if payload.clearSecretRef else payload.secretRef if payload.secretRef else c.secret_ref
    module_id, connection_kind, auth_mode = resolve_connector(payload, effective_secret_ref, c.auth_mode)
    if not db.get(Project, payload.projectId): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    c.project_id=payload.projectId; c.name=payload.name; c.module_id=module_id; c.connection_type=connection_kind; c.environment=payload.environment; c.settings=payload.settings; c.secret_ref=effective_secret_ref; c.auth_mode=auth_mode; c.status=payload.status; c.revision += 1
    record(db, "connection", c.id, "updated"); db.commit(); db.refresh(c)
    return connection_dict(c)


@app.delete("/api/v1/connections/{connection_id}")
def archive_connection(connection_id: str, db: Session = Depends(db), if_match: str | None = Header(default=None, alias="If-Match")):
    c = db.get(ConnectionInstance, connection_id)
    if not c: raise HTTPException(404, detail={"code": "connection_not_found", "message": "连接不存在"})
    check_revision(c.revision, None, if_match, "连接")
    c.status="archived"; c.revision += 1; record(db, "connection", c.id, "archived"); db.commit()
    return {"id": c.id, "status": c.status}


@app.get("/api/v1/connection-types")
def connection_types():
    return [{"id": m["connectionKind"], "name": m["name"], "fields": [field["name"] for field in m["configFields"]], "moduleId": m["id"], "kind": m["kind"], "configFields": m["configFields"], "secretFields": m["secretFields"], "authMode": m["authMode"], "authModes": m.get("authModes", [m["authMode"]])} for m in CONNECTOR_MODULES.values()]


@app.get("/api/v1/modules")
def modules(): return MODULES


@app.get("/api/v1/projects/{project_id}/modules")
def project_modules(project_id: str, db: Session = Depends(db)):
    if not db.get(Project, project_id): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    enabled = {m.module_id for m in db.scalars(select(ProjectModule).where(ProjectModule.project_id == project_id, ProjectModule.enabled)).all()}
    return [{**m, "enabled": m["id"] in enabled} for m in MODULES]


@app.put("/api/v1/projects/{project_id}/modules")
def set_project_modules(project_id: str, payload: dict[str, list[str]], db: Session = Depends(db)):
    if not db.get(Project, project_id): raise HTTPException(404, detail={"code": "project_not_found", "message": "项目不存在"})
    ids=set(payload.get("moduleIds", [])); unknown=ids-{m["id"] for m in MODULES}
    if unknown: raise HTTPException(422, detail={"code": "unknown_module", "message": "包含未登记模块"})
    module_by_id = {module["id"]: module for module in MODULES}
    missing_dependencies = {dependency for module_id in ids for dependency in module_by_id[module_id]["dependencies"] if dependency not in ids}
    if missing_dependencies:
        raise HTTPException(409, detail={"code": "module_dependency_missing", "message": f"启用模块依赖未满足：{', '.join(sorted(missing_dependencies))}"})
    existing = {m.module_id for m in db.scalars(select(ProjectModule).where(ProjectModule.project_id == project_id, ProjectModule.enabled)).all()}
    removed = existing - ids
    if removed:
        used = set()
        for task in db.scalars(select(Task).where(Task.project_id == project_id, Task.status != "archived")).all():
            for node in (task.graph or {}).get("nodes", []):
                module_id = node.get("data", {}).get("moduleId") if isinstance(node, dict) else None
                if module_id in removed: used.add(module_id)
        if used:
            raise HTTPException(409, detail={"code": "module_in_use", "message": f"以下模块仍被任务引用，无法停用：{', '.join(sorted(used))}"})
    for old in db.scalars(select(ProjectModule).where(ProjectModule.project_id == project_id)).all(): db.delete(old)
    for module_id in ids: db.add(ProjectModule(project_id=project_id, module_id=module_id, enabled=True))
    record(db, "project", project_id, "modules_updated"); db.commit()
    return project_modules(project_id, db)


@app.post("/api/v1/tasks/{task_id}/simulate", status_code=201)
def simulate_run(task_id: str, db: Session = Depends(db)):
    t=db.get(Task, task_id)
    if not t: raise HTTPException(404, detail={"code": "task_not_found", "message": "任务不存在"})
    run=Run(task_id=t.id, task_name=t.name, task_revision=t.revision, status="simulated", is_simulated=True, summary="本地模拟；未提交 DolphinScheduler")
    db.add(run); db.flush()
    for node in (t.graph or {}).get("nodes", []): db.add(UnitAttempt(run_id=run.id, unit_id=node.get("data", {}).get("unitId", node["id"]), status="simulated", detail="未执行，仅用于界面验收"))
    record(db, "run", run.id, "simulated", "isSimulated=true"); db.commit(); db.refresh(run)
    return run_dict(run, db)


def run_dict(r: Run, db: Session):
    attempts=db.scalars(select(UnitAttempt).where(UnitAttempt.run_id == r.id)).all()
    return {"id":r.id,"taskId":r.task_id,"taskName":r.task_name,"taskRevision":r.task_revision,"status":r.status,"isSimulated":r.is_simulated,"summary":r.summary,"createdAt":r.created_at.isoformat(),"attempts":[{"id":a.id,"unitId":a.unit_id,"status":a.status,"detail":a.detail} for a in attempts],"audit":[{"id":a.id,"action":a.action,"detail":a.detail,"createdAt":a.created_at.isoformat()} for a in db.scalars(select(AuditEvent).where(AuditEvent.object_type=="run",AuditEvent.object_id==r.id)).all()]}


@app.get("/api/v1/runs")
def runs(db: Session = Depends(db), taskId: str | None = None, status: str | None = None, limit: int = Query(100, ge=1, le=200)):
    stmt=select(Run)
    if taskId: stmt=stmt.where(Run.task_id==taskId)
    if status: stmt=stmt.where(Run.status==status)
    return [run_dict(r,db) for r in db.scalars(stmt.order_by(Run.created_at.desc()).limit(limit)).all()]


@app.get("/api/v1/runs/{run_id}")
def get_run(run_id: str, db: Session = Depends(db)):
    r=db.get(Run,run_id)
    if not r: raise HTTPException(404, detail={"code":"run_not_found","message":"运行记录不存在"})
    return run_dict(r,db)


# Compatibility for the initial read-only demo API.
@app.get("/api/v1/projects/{project_id}/legacy", response_model=ProjectOverview)
def legacy_project(project_id: str):
    if project_id != LEGACY_PROJECT.id: raise HTTPException(404, detail="Demo project not found")
    return LEGACY_PROJECT


@app.get("/api/v1/tasks/{task_id}/legacy", response_model=TaskDefinition)
def legacy_task(task_id: str):
    if task_id != LEGACY_TASK.id: raise HTTPException(404, detail="Demo task not found")
    return LEGACY_TASK
