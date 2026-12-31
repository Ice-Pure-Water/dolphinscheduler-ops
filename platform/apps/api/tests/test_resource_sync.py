import asyncio

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.ds.policy import PolicySettings
from app.mcp import resource_sync
from app.models import AgentJob, ToolCall


UPLOAD = "dolphinscheduler_batch_upload_resources"
SYNC = "dolphinscheduler_sync_resource_directory"
ROOT = "/team/resources"
KEY = "batch-for-resource-sync-1"


class FakeDS:
    base_url = "https://example.invalid"

    def __init__(self):
        self.files = {}
        self.writes = []
        self.lists = []
        self.bad_readback = None
        self.on_check = None
        self.identity = 12

    def remaining_requests(self):
        return 60

    async def list_resources(self, parent, tenant, kind, page, size):
        self.lists.append(parent)
        rows = [{"fullName": path, "id": self.identity, "type": "FILE"}
                for path in self.files if path.rsplit("/", 1)[0] == parent]
        return {"data": {"totalList": rows, "total": len(rows)}}

    async def view_resource(self, path, tenant, offset, limit):
        return {"data": self.files[path]}

    async def check_deployment_contract(self, operation, fields):
        assert operation in {"onlineCreateResource", "updateResourceContent"}
        if self.on_check:
            self.on_check()

    async def deploy_operation(self, operation, project, target, fields):
        assert project == "42"
        path = fields.get("fullName") or fields["currentDir"] + "/" + fields["fileName"]
        self.writes.append((operation, path))
        self.files[path] = "wrong" if path == self.bad_readback else fields["content"]


def file(path, content="private sql text"):
    return {"relative_path": path, "content": content}


@pytest.fixture
def batch(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(resource_sync, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    ds = FakeDS()
    ds.prefixes = {ROOT, "hdfs://example/team"}
    monkeypatch.setattr(PolicySettings, "for_mcp", classmethod(lambda cls: PolicySettings(frozenset(ds.prefixes))))
    server = MCPServer("local")
    events = []
    resource_sync.register(server, lambda: ds, lambda *args: events.append(args))

    def call(files, tool=SYNC, *, error=False, **overrides):
        args = dict(project_code="42", tenant_code="team", target_dir=ROOT, files=files)
        args.update(overrides)
        if error:
            with pytest.raises(ToolError) as caught:
                asyncio.run(server.call_tool(tool, args))
            return str(caught.value)
        result = asyncio.run(server.call_tool(tool, args))
        assert not result.is_error, result
        return result.structured_content

    yield ds, call, events, server
    engine.dispose()


def approved(plan):
    return dict(confirm=True, expected_digest=plan["planDigest"], idempotency_key=KEY)


def test_sync_preview_apply_and_verified_replay(batch):
    ds, call, events, server = batch
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {UPLOAD, SYNC}
    assert all(tool.annotations.destructive_hint and tool.annotations.open_world_hint is False for tool in tools)
    ds.files = {ROOT + "/a.sql": "old", ROOT + "/same.sql": "same", ROOT + "/extra.sql": "keep"}
    files = [file("a.sql"), file("sub/b.sql"), file("same.sql", "same")]
    plan = call(files)
    assert plan["preview"] and not ds.writes
    assert [item["action"] for item in plan["items"]] == ["update", "create", "skip"]
    assert "private sql text" not in str(plan)
    assert call(files, **approved(plan))["verified"]
    assert call(files, **approved(plan))["idempotentReplay"]
    assert ds.files[ROOT + "/extra.sql"] == "keep"
    assert ds.writes == [("updateResourceContent", ROOT + "/a.sql"),
                         ("onlineCreateResource", ROOT + "/sub/b.sql")]
    assert events[0] == (SYNC, "preview") and events[-1] == (SYNC, "success_verified")
    with resource_sync.SessionLocal() as session:
        assert len(session.scalars(select(AgentJob)).all()) == 3
        assert [c.outcome for c in session.scalars(select(ToolCall))] == ["verified", "verified"]
    ds.files[ROOT + "/a.sql"] = "drift"
    call(files, error=True, **approved(plan))
    other = [file("other.sql")]
    call(other, error=True, **approved(call(other)))
    assert len(ds.writes) == 2


def test_upload_conflict_blocks_whole_manifest(batch):
    ds, call, _, _ = batch
    files = [file("new.sql"), file("existing.sql")]
    ds.files[ROOT + "/existing.sql"] = "different"
    plan = call(files, UPLOAD)
    assert plan["items"][1]["action"] == "conflict"
    call(files, UPLOAD, error=True, **approved(plan))
    assert not ds.writes
    files = files[:1]
    assert call(files, UPLOAD, **approved(call(files, UPLOAD)))["verified"]


@pytest.mark.parametrize("path", ["../a.sql", "/etc/x.sql", "a//b.sql", "./a.sql", "a\\b.sql", "x%2fy.sql",
                                  "s3a://bucket/a.sql", "a.sql?x", "a\x00.sql", "a.sql/", "no_extension"])
def test_unsafe_manifest_never_reads_ds(batch, path):
    ds, call, _, _ = batch
    call([file("ok.sql"), file(path)], error=True)
    assert not ds.lists


def test_scope_and_limits(batch):
    ds, call, _, _ = batch
    for root in ("/", ROOT + "2", ROOT + "/../x", "file:///tmp", "relative", "//host/path"):
        call([file("a.sql")], target_dir=root, error=True)
    for files in ([], [file("a.sql"), file("a.sql")], [file("a.sql"), file("a.sql/b.sql")],
                  [file("a.sql", "")], [file("a.sql", "字" * 350000)],
                  [file(f"{n}.sql") for n in range(51)], [{**file("a.sql"), "local_path": "/etc/passwd"}]):
        call(files, error=True)
    assert not ds.lists
    assert call([file("sub/a.sql")], target_dir="hdfs://example/team")["preview"]
    ds.prefixes.clear()
    assert call([file("a.sql")], target_dir="/other")["preview"]


def test_confirmation_binds_manifest_scope_and_baseline(batch):
    ds, call, _, _ = batch
    files = [file("a.sql")]
    ds.files[ROOT + "/a.sql"] = "old"
    plan = call(files)
    call(files, confirm=True, error=True)
    call(files, confirm=True, expected_digest=plan["planDigest"], error=True)
    call([file("a.sql", "changed")], **approved(plan), error=True)
    call(files, tenant_code="other", **approved(plan), error=True)
    ds.identity += 1
    call(files, **approved(plan), error=True)
    ds.identity -= 1
    ds.files[ROOT + "/a.sql"] = "edited"
    call(files, **approved(plan), error=True)
    assert not ds.writes


def test_concurrent_change_during_contract_check(batch):
    ds, call, _, _ = batch
    files = [file("a.sql")]
    ds.files[ROOT + "/a.sql"] = "original"
    plan = call(files)
    ds.on_check = lambda: ds.files.update({ROOT + "/a.sql": "concurrent"})
    call(files, **approved(plan), error=True)
    assert not ds.writes


def test_skip_rechecked_after_earlier_write(batch):
    ds, call, _, _ = batch
    files = [file("a.sql"), file("same.sql", "original"), file("last.sql")]
    ds.files[ROOT + "/same.sql"] = "original"
    plan = call(files)
    ds.on_check = lambda: ds.files.update({ROOT + "/same.sql": "concurrent"})
    message = call(files, **approved(plan), error=True)
    assert "same.sql" in message
    assert ds.writes == [("onlineCreateResource", ROOT + "/a.sql")]


def test_failed_readback_stops_and_blocks_replay(batch):
    ds, call, events, _ = batch
    files = [file(name + ".sql") for name in "abc"]
    ds.bad_readback = ROOT + "/b.sql"
    plan = call(files)
    message = call(files, error=True, **approved(plan))
    assert "b.sql" in message and "private sql text" not in message
    call(files, error=True, **approved(plan))
    assert len(ds.writes) == 2 and ROOT + "/c.sql" not in ds.files
    assert events[-1][1].startswith("error:")
    with resource_sync.SessionLocal() as session:
        assert [c.outcome for c in session.scalars(select(ToolCall))] == ["verified", "reconcile_required"]


def test_insufficient_capacity_before_dispatch(batch):
    ds, call, _, _ = batch
    files = [file('a.sql'), file('b.sql')]
    plan = call(files)
    assert plan['minimumApplyRequests'] == 10
    ds.remaining_requests = lambda: 9
    assert '额度不足' in call(files, error=True, **approved(plan))
    assert not ds.writes
    ds.remaining_requests = lambda: 60
    assert call(files, **approved(plan))['verified']
