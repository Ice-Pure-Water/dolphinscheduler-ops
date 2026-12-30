import pytest
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy import create_engine

from app.database import Base
from app.main import app, db as db_dependency

@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    def override_db():
        with Session() as session:
            yield session
    app.dependency_overrides[db_dependency] = override_db
    app.state.skip_startup_db = True
    with TestClient(app) as c:
        c._session_factory = Session
        yield c
    app.dependency_overrides.clear()
    app.state.skip_startup_db = False
    Base.metadata.drop_all(engine)
    engine.dispose()

def test_project_task_dag_and_simulated_runs(client):
    p = client.post("/api/v1/projects", json={"name":"Alpha"}).json()
    assert p["revision"] == 1
    t = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"name":"Flow", "graph":{"nodes":[{"id":"n1","data":{"unitId":"unit.parse"}}],"edges":[]}}).json()
    updated = client.patch(f"/api/v1/tasks/{t['id']}", json={"revision":1,"graph":{"nodes":[],"edges":[]}})
    assert updated.status_code == 200 and updated.json()["revision"] == 2
    assert client.patch(f"/api/v1/tasks/{t['id']}", json={"revision":1,"name":"stale"}).status_code == 409
    run = client.post(f"/api/v1/tasks/{t['id']}/simulate").json()
    assert run["isSimulated"] is True and run["status"] == "simulated"
    assert client.get(f"/api/v1/runs/{run['id']}").json()["audit"][0]["action"] == "simulated"
    archived = client.delete(f"/api/v1/tasks/{t['id']}", headers={"If-Match": str(updated.json()["revision"])})
    assert archived.status_code == 200 and archived.json()["status"] == "archived"
    assert t["id"] not in {item["id"] for item in client.get("/api/v1/tasks").json()}
    assert client.get(f"/api/v1/runs/{run['id']}").status_code == 200

def test_ds_capabilities_stays_local_when_unconfigured(client, monkeypatch):
    monkeypatch.delenv("DS_API_URL", raising=False)
    monkeypatch.delenv("DS_ACCESS_TOKEN", raising=False)
    response = client.get("/api/v1/ds/capabilities")
    assert response.status_code == 200
    assert response.json() == {"status": "not_configured", "version": None, "operationCount": 0, "operations": []}
    status = client.get("/api/v1/ds/workbench-status")
    assert status.status_code == 200 and status.json()["status"] == "not_configured"
    assert len(status.json()["tools"]) == 35
    assert len({tool["name"] for tool in status.json()["tools"]}) == 35
    assert {tool["name"] for tool in status.json()["tools"]} >= {"dolphinscheduler_list_projects", "dolphinscheduler_list_workflow_definitions"}
    assert status.json()["policy"]["dsAclAuthoritative"] is True
    assert status.json()["policy"]["resourcePathWhitelistConfigured"] is False

def test_ds_audit_endpoint_returns_only_bounded_tool_metadata(client, monkeypatch):
    from app.ds import router as ds_router_module
    from app.models import AuditEvent
    monkeypatch.setattr(ds_router_module, "SessionLocal", client._session_factory)
    with client._session_factory() as session:
        session.add(AuditEvent(object_type="ds_mcp_tool", object_id="dolphinscheduler", action="dolphinscheduler_list_schedules", detail="success"))
        session.commit()
    response = client.get("/api/v1/ds/audit?limit=1")
    assert response.status_code == 200
    assert response.json()["items"][0]["tool"] == "dolphinscheduler_list_schedules"
    assert "token" not in response.text.lower()

def test_ds_agent_job_api_exposes_only_agent_metadata_and_persists_cancel_request(client, monkeypatch):
    from app.ds import router as ds_router_module
    from app.models import AgentJob
    monkeypatch.setattr(ds_router_module, "SessionLocal", client._session_factory)
    job = AgentJob(id="job-test", kind="preview", status="planning", stage="preview", request_digest="d" * 64, idempotency_key="0123456789abcdef")
    with client._session_factory() as session:
        session.add(job)
        session.commit()
    assert client.get("/api/v1/ds/jobs").json()["items"][0]["id"] == "job-test"
    details = client.get("/api/v1/ds/jobs/job-test")
    assert details.status_code == 200 and details.json()["status"] == "planning"
    cancelled = client.post("/api/v1/ds/jobs/job-test/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["cancelRequested"] is True

def test_connection_secret_ref_only_and_secret_not_echoed(client, caplog):
    p=client.post("/api/v1/projects",json={"name":"Alpha"}).json()
    bad={"projectId":p["id"],"name":"Hive","connectionType":"hive","settings":{"password":"SENTINEL_SECRET"}}
    response=client.post("/api/v1/connections",json=bad)
    assert response.status_code == 422
    assert "SENTINEL_SECRET" not in response.text
    assert "SENTINEL_SECRET" not in caplog.text
    good={"projectId":p["id"],"name":"Hive","typeId":"hive","config":{"database":"raw", "metastoreUri":"thrift://local:9083"},"secretRef":"vault://local/hive"}
    created=client.post("/api/v1/connections",json=good)
    assert created.status_code == 201 and created.json()["hasSecretRef"] is True
    assert "secretRef" not in created.json()
    assert "SENTINEL_SECRET" not in str(created.json())
    connection = created.json()
    revised = client.patch(f"/api/v1/connections/{connection['id']}", json={**good, "name": "Hive revised", "revision": connection["revision"]})
    assert revised.status_code == 200 and revised.json()["revision"] == connection["revision"] + 1
    stale_archive = client.delete(f"/api/v1/connections/{connection['id']}", headers={"If-Match": str(connection["revision"])})
    assert stale_archive.status_code == 409
    cleared_payload = {key: value for key, value in good.items() if key != "secretRef"}
    cleared = client.patch(f"/api/v1/connections/{connection['id']}", json={**cleared_payload, "name": "Hive revised", "clearSecretRef": True, "revision": revised.json()["revision"]})
    assert cleared.status_code == 200 and cleared.json()["hasSecretRef"] is False, cleared.text
    archived = client.delete(f"/api/v1/connections/{connection['id']}", headers={"If-Match": str(cleared.json()["revision"])})
    assert archived.status_code == 200 and client.get("/api/v1/connections").json() == []
    from app.models import ConnectionInstance
    with client._session_factory() as session:
        stored = session.get(ConnectionInstance, created.json()["id"])
        assert stored.secret_ref is None
        assert "SENTINEL_SECRET" not in repr(stored.settings)

def test_project_lifecycle_global_tasks_and_module_configuration(client):
    project = client.post("/api/v1/projects", json={"name": "Alpha", "description": "Lifecycle test"}).json()
    task = client.post(f"/api/v1/projects/{project['id']}/tasks", json={"name": "Flow", "graph": {"nodes": [], "edges": []}}).json()
    assert task["id"] in {item["id"] for item in client.get("/api/v1/tasks").json()}
    assert client.get(f"/api/v1/tasks?projectId={project['id']}&status=draft").json()[0]["projectId"] == project["id"]

    modules = client.get(f"/api/v1/projects/{project['id']}/modules").json()
    assert modules and all(item["enabled"] is False for item in modules)
    enabled = client.put(f"/api/v1/projects/{project['id']}/modules", json={"moduleIds": ["jp.file"]})
    assert enabled.status_code == 200
    assert next(item for item in enabled.json() if item["id"] == "jp.file")["enabled"] is True
    assert client.put(f"/api/v1/projects/{project['id']}/modules", json={"moduleIds": ["unknown"]}).status_code == 422
    dependency = client.put(f"/api/v1/projects/{project['id']}/modules", json={"moduleIds": ["ds.adapter"]})
    assert dependency.status_code == 409 and dependency.json()["detail"]["code"] == "module_dependency_missing"
    client.post(f"/api/v1/projects/{project['id']}/tasks", json={"name": "Uses JP module", "graph": {"nodes": [{"id": "parse", "data": {"moduleId": "jp.file"}}], "edges": []}})
    in_use = client.put(f"/api/v1/projects/{project['id']}/modules", json={"moduleIds": []})
    assert in_use.status_code == 409 and in_use.json()["detail"]["code"] == "module_in_use"

    update = client.patch(f"/api/v1/projects/{project['id']}", headers={"If-Match": str(project["revision"])}, json={"description": "Updated"})
    assert update.status_code == 200 and update.json()["revision"] == project["revision"] + 1
    conflict = client.patch(f"/api/v1/projects/{project['id']}", headers={"If-Match": str(project["revision"])}, json={"name": "Stale"})
    assert conflict.status_code == 409
    archived = client.delete(f"/api/v1/projects/{project['id']}", headers={"If-Match": str(update.json()["revision"])})
    assert archived.status_code == 200 and archived.json()["status"] == "archived"
    assert client.get("/api/v1/projects").json() == []
    assert task["id"] in {item["id"] for item in client.get(f"/api/v1/projects/{project['id']}/tasks").json()}

def test_task_graph_rejects_unknown_edges_and_cycles(client):
    project=client.post("/api/v1/projects",json={"name":"Graph test"}).json()
    unknown=client.post(f"/api/v1/projects/{project['id']}/tasks",json={"name":"Unknown edge","graph":{"nodes":[{"id":"a"}],"edges":[{"source":"a","target":"missing"}]}})
    assert unknown.status_code == 422
    cycle=client.post(f"/api/v1/projects/{project['id']}/tasks",json={"name":"Cycle","graph":{"nodes":[{"id":"a"},{"id":"b"}],"edges":[{"source":"a","target":"b"},{"source":"b","target":"a"}]}})
    assert cycle.status_code == 422

def test_connector_registry_and_module_references(client):
    modules = client.get("/api/v1/modules").json()
    connectors = {m["id"]: m for m in modules if m["kind"] == "connector"}
    assert set(connectors) == {"hive.connector", "postgresql.connector", "starrocks.connector", "elasticsearch.connector", "dolphinscheduler.connector"}
    assert all(field["type"] in {"string", "number", "url"} for module in connectors.values() for field in module["configFields"])
    assert next(f for f in connectors["postgresql.connector"]["configFields"] if f["name"] == "port")["type"] == "number"
    assert next(f for f in connectors["dolphinscheduler.connector"]["configFields"] if f["name"] == "apiUrl")["type"] == "url"
    types = client.get("/api/v1/connection-types").json()
    assert {item["moduleId"] for item in types} == set(connectors)

    project = client.post("/api/v1/projects", json={"name": "Connector project"}).json()
    payload = {"projectId": project["id"], "name": "Hive A", "moduleId": "hive.connector", "settings": {"metastoreUri": "thrift://localhost:9083", "database": "raw"}}
    created = client.post("/api/v1/connections", json=payload)
    assert created.status_code == 201
    assert created.json()["moduleId"] == "hive.connector"
    assert created.json()["connectionType"] == created.json()["typeId"] == "hive"
    for invalid_module in ("does.not.exist", "jp.file"):
        assert client.post("/api/v1/connections", json={**payload, "moduleId": invalid_module}).status_code == 422
    unknown_setting = {**payload, "settings": {**payload["settings"], "undocumentedOption": "x"}}
    assert client.post("/api/v1/connections", json=unknown_setting).json()["detail"]["code"] == "unknown_config_fields"
    pgsql = {"projectId": project["id"], "name": "PG A", "typeId": "pgsql", "settings": {"host": "localhost", "port": "5432", "database": "app"}}
    pg_created = client.post("/api/v1/connections", json=pgsql)
    assert pg_created.status_code == 201 and pg_created.json()["moduleId"] == "postgresql.connector"

def test_dolphinscheduler_requires_api_key_reference_and_rejects_plaintext(client):
    project = client.post("/api/v1/projects", json={"name": "DS project"}).json()
    base = {"projectId": project["id"], "name": "DS local", "moduleId": "dolphinscheduler.connector", "settings": {"apiUrl": "http://localhost:12345", "projectCode": "local"}}
    assert client.post("/api/v1/connections", json=base).status_code == 422
    bad_ref = {**base, "secretRef": "http://localhost/api-key"}
    assert client.post("/api/v1/connections", json=bad_ref).status_code == 422
    leaked_value = "API_KEY_SENTINEL_9481"
    bad = {**base, "secretRef": "vault://local/ds", "settings": {**base["settings"], "apiKey": leaked_value}}
    response = client.post("/api/v1/connections", json=bad)
    assert response.status_code == 422 and leaked_value not in response.text
    assert client.post("/api/v1/connections", json={**base, "secretRef": "vault://local/ds", "authMode": "password"}).status_code == 422
    good = {**base, "secretRef": "vault://local/ds/api-key"}
    created = client.post("/api/v1/connections", json=good)
    assert created.status_code == 201 and created.json()["hasSecretRef"] is True
    assert created.json()["authMode"] == "api_key"
    module = next(m for m in client.get("/api/v1/modules").json() if m["id"] == created.json()["moduleId"])
    assert module["authMode"] == "api_key"
    assert module["authModes"] == ["api_key", "oauth_session"]
    patch = {key: value for key, value in good.items() if key != "secretRef"}
    updated = client.patch(f"/api/v1/connections/{created.json()['id']}", json={**patch, "name": "DS revised", "revision": created.json()["revision"]})
    assert updated.status_code == 200 and updated.json()["hasSecretRef"] is True
    assert "secretRef" not in updated.json()
    from app.models import ConnectionInstance
    with client._session_factory() as session:
        assert session.get(ConnectionInstance, created.json()["id"]).secret_ref == "vault://local/ds/api-key"
    cleared = client.patch(f"/api/v1/connections/{created.json()['id']}", json={**patch, "clearSecretRef": True, "revision": updated.json()["revision"]})
    assert cleared.status_code == 422

def test_dolphinscheduler_oauth_session_mode_and_key_cleanup(client):
    project = client.post("/api/v1/projects", json={"name": "DS OAuth project"}).json()
    base = {"projectId": project["id"], "name": "DS OAuth", "moduleId": "dolphinscheduler.connector", "settings": {"apiUrl": "https://ds.example.test", "projectCode": "1001"}, "authMode": "oauth_session"}
    created = client.post("/api/v1/connections", json=base)
    assert created.status_code == 201, created.text
    assert created.json()["authMode"] == "oauth_session"
    assert created.json()["hasSecretRef"] is False
    assert "secretRef" not in created.json()

    invalid_mode = client.post("/api/v1/connections", json={**base, "name": "bad mode", "authMode": "bearer"})
    assert invalid_mode.status_code == 422
    unused_key = client.post("/api/v1/connections", json={**base, "name": "unused key", "secretRef": "vault://local/unused"})
    assert unused_key.status_code == 422

    api_key = {**base, "name": "DS key", "authMode": "api_key", "secretRef": "vault://local/ds/key"}
    keyed = client.post("/api/v1/connections", json=api_key)
    assert keyed.status_code == 201
    switch_without_clear = client.patch(f"/api/v1/connections/{keyed.json()['id']}", json={**base, "name": "DS key", "revision": keyed.json()["revision"]})
    assert switch_without_clear.status_code == 422
    switched = client.patch(f"/api/v1/connections/{keyed.json()['id']}", json={**base, "name": "DS key", "clearSecretRef": True, "revision": keyed.json()["revision"]})
    assert switched.status_code == 200 and switched.json()["authMode"] == "oauth_session"
    assert switched.json()["hasSecretRef"] is False

def test_connection_module_migration_backfills_known_legacy_types(tmp_path):
    from sqlalchemy import create_engine, text
    from alembic.runtime.migration import MigrationContext
    from alembic.operations import Operations

    migration_path = Path(__file__).parents[1] / "migrations/versions/0002_connection_module.py"
    spec = importlib.util.spec_from_file_location("migration_0002_connection_module", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE connections (id TEXT PRIMARY KEY, name TEXT NOT NULL, connection_type TEXT NOT NULL, settings TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO connections VALUES ('a','Hive A','hive','{}'), ('b','PG A','pgsql','{}'), ('c','PG B','postgresql','{}'), ('d','SR A','starrocks','{}'), ('e','DS A','dolphinscheduler','{}'), ('f','ES A','elasticsearch','{}'), ('g','Mystery','unknown','{}')"))
        operations = Operations(MigrationContext.configure(connection))
        original_op = migration.op
        migration.op = operations
        migration.upgrade()
        migration.upgrade()
        migration.op = original_op
        auth_migration_path = Path(__file__).parents[1] / "migrations/versions/0003_connection_auth_mode.py"
        auth_spec = importlib.util.spec_from_file_location("migration_0003_connection_auth_mode", auth_migration_path)
        auth_migration = importlib.util.module_from_spec(auth_spec)
        auth_spec.loader.exec_module(auth_migration)
        original_auth_op = auth_migration.op
        auth_migration.op = Operations(MigrationContext.configure(connection))
        auth_migration.upgrade()
        auth_migration.upgrade()
        auth_migration.op = original_auth_op
        auth_modes = connection.execute(text("SELECT id, auth_mode FROM connections ORDER BY id")).all()
        rows = connection.execute(text("SELECT id, module_id, name, settings FROM connections ORDER BY id")).all()
    engine.dispose()
    assert {row.id: row.module_id for row in rows} == {"a":"hive.connector", "b":"postgresql.connector", "c":"postgresql.connector", "d":"starrocks.connector", "e":"dolphinscheduler.connector", "f":"elasticsearch.connector", "g":None}
    assert all(row.settings == "{}" for row in rows)
    assert next(row for row in rows if row.id == "g").name == "Mystery"
    assert {row.id: row.auth_mode for row in auth_modes} == {"a":"module", "b":"module", "c":"module", "d":"module", "e":"api_key", "f":"module", "g":"module"}

def test_agent_provider_discovery_reports_installed_and_missing_clis(client, monkeypatch):
    from app import agent_providers

    monkeypatch.setattr(agent_providers.shutil, "which", lambda name: "/opt/bin/pi" if name == "pi" else None)
    monkeypatch.setattr(agent_providers.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="pi 1.8.0\n"))

    response = client.get("/api/v1/agents/providers")

    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["items"]}
    assert items["pi"]["status"] == "installed_unverified"
    assert items["pi"]["version"] == "pi 1.8.0"
    assert items["pi"]["authentication"] == "not_checked"
    assert items["pi"]["canChat"] is True
    assert items["codex"]["canChat"] is False
    assert "executablePath" not in items["pi"]
    assert items["codex"]["status"] == "not_installed"
    assert items["claude"]["authentication"] == "not_checked"
