import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.ds.client import DSClientError
from app.ds.policy import PolicySettings
from app.mcp import server
from app.models import AgentJob


class FakeClient:
    def __init__(self):
        self.files = {}
        self.calls = []
        self.reject = False

    async def list_projects(self, page, size):
        return {"data": {"total": 1, "totalList": [{"code": 12}]}}

    async def list_resources(self, parent, tenant, kind, page, size):
        self.calls.append(("list_resources", parent, tenant, kind, page, size))
        rows = [{"id": 10, "fullName": p, "type": "FILE"}
                for p in self.files if p.startswith(parent.rstrip("/") + "/")]
        return {"data": {"total": len(rows), "totalList": rows}}

    async def view_resource(self, path, tenant, skip, limit):
        self.calls.append(("view_resource", path, tenant, skip, limit))
        text = self.files.get(path, "")
        return {"data": text}

    async def check_deployment_contract(self, operation, fields):
        assert operation in {"onlineCreateResource", "updateResourceContent", "deleteResource"}

    async def list_workflow_definitions(self, project, page, size):
        return {"data": {"total": 0, "totalList": []}}

    async def deploy_operation(self, operation, project, target, fields):
        self.calls.append((operation, project, target, dict(fields)))
        if self.reject:
            raise DSClientError("business_error", "rejected")
        if operation == "onlineCreateResource":
            path = fields["currentDir"].rstrip("/") + "/" + fields["fileName"]
            self.files[path] = fields["content"]
            return {"data": {"id": 10}}
        if operation == "updateResourceContent":
            self.files[fields["fullName"]] = fields["content"]
            return {"data": None}
        if operation == "deleteResource":
            self.files.pop(fields["fullName"], None)
            return {"data": None}
        raise AssertionError(operation)


@pytest.fixture
def resource(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    server.Base.metadata.create_all(engine)
    monkeypatch.setattr(server, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(server, "_record_tool_audit", lambda *_: None)
    fake = FakeClient()
    monkeypatch.setattr(server, "_client", lambda: fake)
    policy = PolicySettings(allowed_resource_prefixes=frozenset({"/root/project"}),
                            resource_delete_global_scan_confirmed=True)
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: policy))
    return fake, engine


def test_resource_text_create_update_delete_are_verified_with_readback(resource):
    fake, engine = resource
    created = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name="/root/project/a.sql", tenant_code="default",
        content="SELECT 1 -- private-marker", idempotency_key="resource-write-key-001"))
    assert created.verified and created.sha256
    assert "/root/project/a.sql" in fake.files
    replay = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name="/root/project/a.sql", tenant_code="default",
        content="SELECT 1 -- private-marker", idempotency_key="resource-write-key-001"))
    assert replay.idempotentReplay and replay.verified
    updated = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name="/root/project/a.sql", tenant_code="default",
        content="SELECT 2", update=True, idempotency_key="resource-update-key-001"))
    assert updated.verified and fake.files["/root/project/a.sql"] == "SELECT 2"
    deleted = asyncio.run(server.dolphinscheduler_delete_resource(
        project_code="12", full_name="/root/project/a.sql", tenant_code="default",
        idempotency_key="resource-delete-key-01"))
    assert deleted.deleted and "/root/project/a.sql" not in fake.files
    assert "private-marker" not in str(created.model_dump())
    with server.SessionLocal() as session:
        assert all(job.status == "succeeded" for job in session.scalars(select(AgentJob)).all())
    engine.dispose()


def test_resource_write_checks_path_prefix_when_configured(resource, monkeypatch):
    fake, engine = resource
    with pytest.raises(ToolError, match="PREFIX"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name="/etc/passwd", tenant_code="default",
            content="x", idempotency_key="resource-bad-prefix-1"))
    with pytest.raises(ToolError, match="路径|资源"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name="/root/project/../x.sql", tenant_code="default",
            content="x", idempotency_key="resource-bad-path-1"))
    fake.files["/root/project/a.sql"] = "old"
    with pytest.raises(ToolError, match="已存在"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name="/root/project/a.sql", tenant_code="default",
            content="new", idempotency_key="resource-exists-01"))
    restricted = PolicySettings(allowed_resource_prefixes=frozenset({"/root/project"}))
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: restricted))
    result = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name="/root/project/b.sql", tenant_code="default",
        content="new", idempotency_key="resource-prefix-write-001"))
    assert result.verified and "/root/project/b.sql" in fake.files
    global_scope = PolicySettings()
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: global_scope))
    unrestricted = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name="/other/resource/c.sql", tenant_code="default",
        content="new", idempotency_key="resource-global-write-01"))
    assert unrestricted.verified and "/other/resource/c.sql" in fake.files
    with server.SessionLocal() as session:
        assert all(job.status != "approval_required" for job in session.scalars(select(AgentJob)).all())
    engine.dispose()


def test_resource_hdfs_uri_targets_are_scoped_to_prefix(resource, monkeypatch):
    fake, engine = resource
    root = "hdfs://zgg-prod/dolphinscheduler/root/resources"
    policy = PolicySettings(allowed_resource_prefixes=frozenset({root + "/Legal/"}))
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: policy))
    updated = asyncio.run(server.dolphinscheduler_write_resource_text(
        project_code="12", full_name=root + "/Legal/a.sql", tenant_code="root",
        content="SELECT 1", idempotency_key="resource-uri-write-001"))
    assert updated.verified and updated.fullName == root + "/Legal/a.sql"
    assert fake.files[root + "/Legal/a.sql"] == "SELECT 1"
    with pytest.raises(ToolError, match="PREFIX|ALLOWED_RESOURCE"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name=root + "/Legaltask/a.sql", tenant_code="root",
            content="x", idempotency_key="resource-uri-prefix-001"))
    with pytest.raises(ToolError, match="路径|资源"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name=root + "/Legal/../escape.sql", tenant_code="root",
            content="x", idempotency_key="resource-uri-traversal-1"))
    with pytest.raises(ToolError, match="路径|资源"):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            project_code="12", full_name=root + "/Legal/dir/", tenant_code="root",
            content="x", idempotency_key="resource-uri-directory-1"))
    engine.dispose()


def test_resource_delete_requires_explicit_global_reference_scan_confirmation(resource, monkeypatch):
    fake, engine = resource
    fake.files["/root/project/a.sql"] = "SELECT 1"
    unsafe = PolicySettings(allowed_resource_prefixes=frozenset({"/root/project"}),
                            resource_delete_global_scan_confirmed=False)
    monkeypatch.setattr(PolicySettings, "from_environment", classmethod(lambda cls: unsafe))
    with pytest.raises(ToolError, match="默认拒绝"):
        asyncio.run(server.dolphinscheduler_delete_resource(
            project_code="12", full_name="/root/project/a.sql", tenant_code="default",
            idempotency_key="resource-delete-global-01"))
    assert fake.files["/root/project/a.sql"] == "SELECT 1"
    engine.dispose()


def test_resource_delete_scans_references_across_visible_projects(resource):
    fake, engine = resource
    fake.files["/root/project/a.sql"] = "SELECT 1"
    async def list_projects(page, size):
        return {"data": {"total": 2, "totalList": [{"code": 12}, {"code": 13}]}}
    async def list_workflows(project, page, size):
        rows = [{"code": 44}] if project == "13" else []
        return {"data": {"total": len(rows), "totalList": rows}}
    async def get_workflow(project, code):
        return {"data": {"processDefinition": {"code": 44, "projectCode": 13},
                         "taskDefinitionList": [{"code": 101, "taskParams": {"resourceList": [{"id": 10}]},
                                                 "resourceIds": "10"}]}}
    fake.list_projects = list_projects
    fake.list_workflow_definitions = list_workflows
    fake.get_workflow_definition = get_workflow
    with pytest.raises(ToolError, match="引用"):
        asyncio.run(server.dolphinscheduler_delete_resource(
            project_code="12", full_name="/root/project/a.sql", tenant_code="default",
            idempotency_key="resource-delete-cross-project"))
    assert fake.files["/root/project/a.sql"] == "SELECT 1"
    engine.dispose()


def test_resource_delete_rejects_referenced_resource(resource):
    fake, engine = resource
    fake.files["/root/project/a.sql"] = "SELECT 1"
    async def list_workflows(project, page, size):
        return {"data": {"total": 1, "totalList": [{"code": 44}]}}
    async def get_workflow(project, code):
        return {"data": {"processDefinition": {"code": 44, "projectCode": 12},
                         "taskDefinitionList": [{"code": 101, "taskParams": {"resourceList": [{"id": 10}]},
                                                 "resourceIds": "10"}]}}
    fake.list_workflow_definitions = list_workflows
    fake.get_workflow_definition = get_workflow
    with pytest.raises(ToolError, match="引用"):
        asyncio.run(server.dolphinscheduler_delete_resource(
            project_code="12", full_name="/root/project/a.sql", tenant_code="default",
            idempotency_key="resource-delete-referenced"))
    assert fake.files["/root/project/a.sql"] == "SELECT 1"
    engine.dispose()


@pytest.mark.parametrize('params', [
    {'resourceList': [{'resourceName': '/root/project/a.sql'}]},
    {'resourceList': ['/root/project/a.sql']},
    {'resourceList': [{'fullName': '/root/project/a.sql'}]},
    {'mainJar': {'resourceName': '/root/project/a.sql'}},
    {'mainJar': {'id': 10}},
    {'resourceList': [{'unsupported': 'x'}]},
    {'resourceList': ['relative.sql']},
    {'resourceIds': '12, 10'},
    {'resourceList': [None]},
])
def test_delete_rejects_explicit_or_ambiguous_references(resource, params):
    import json
    from unittest.mock import AsyncMock
    fake, engine = resource
    path = '/root/project/a.sql'
    fake.files[path] = 'v1'
    fake.list_workflow_definitions = AsyncMock(return_value={'data': {'total': 1, 'totalList': [{'code': 44}]}})
    fake.get_workflow_definition = AsyncMock(return_value={'data': {
        'processDefinition': {'code': 44, 'projectCode': 12},
        'taskDefinitionList': [{'code': 101, 'taskParams': json.dumps(params)}]}})
    with pytest.raises(ToolError, match='引用'):
        asyncio.run(server.dolphinscheduler_delete_resource('12', path, 'default', 'resource-delete-blocked'))
    assert fake.files[path] == 'v1' and not any(c[0] == 'deleteResource' for c in fake.calls)
    engine.dispose()


def test_single_update_rechecks_content_and_stops_before_dispatch(resource):
    fake, engine = resource
    path = '/root/project/a.sql'
    fake.files[path] = 'v1'

    async def edit(*args):
        fake.files[path] = 'concurrent'

    fake.check_deployment_contract = edit
    with pytest.raises(ToolError, match='内容变化'):
        asyncio.run(server.dolphinscheduler_write_resource_text(
            '12', path, 'default', 'new', 'resource-update-concurrency', update=True))
    assert fake.files[path] == 'concurrent' and not any(c[0] == 'updateResourceContent' for c in fake.calls)
    with server.SessionLocal() as session:
        assert session.scalar(select(AgentJob)).stage == 'stopped_before_dispatch'
    engine.dispose()


def test_expected_sha256_binds_baseline_and_allows_verified_replay(resource):
    from hashlib import sha256
    from app.ds.resources import ResourceDeployment
    fake, engine = resource
    path = '/root/project/a.sql'
    fake.files[path] = 'old'
    target = ResourceDeployment(fake, server.SessionLocal, PolicySettings.for_mcp(), '12', 'default', path,
                                'conditional-resource-update')
    before = sha256(b'old').hexdigest()
    for bad in ['bad', '0' * 64]:
        with pytest.raises(ValueError, match='expected_sha256'):
            asyncio.run(target.write_text('new', update=True, expected_sha256=bad))
    with pytest.raises(ValueError, match='expected_sha256'):
        asyncio.run(target.write_text('new', expected_sha256=before))
    assert not any(c[0] == 'updateResourceContent' for c in fake.calls)
    assert asyncio.run(target.write_text('new', update=True, expected_sha256=before))['verified']
    assert asyncio.run(target.write_text('new', update=True, expected_sha256=before))['idempotentReplay']
    assert sum(c[0] == 'updateResourceContent' for c in fake.calls) == 1
    engine.dispose()
