#!/usr/bin/env python3
"""Trusted local client. Never send archive keys or plaintext backups through MCP."""
from __future__ import annotations

import argparse
import base64
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys

from cryptography.fernet import Fernet
from app.ds.client import DSClientError, DSSettings, DolphinSchedulerClient
from app.ds.deployment import pages
from app.ds.jobs import request_digest
from app.ds.pagination import collect
from app.ds.policy import PolicySettings
from app.ds.resource_refs import numeric_code, parse_references
from app.ds.resources import ResourceDeployment
from app.ds.restore_plan import restore_plan
from app.mcp.preflight import _resource_row, verify_resource
from app.mcp.workflow_definition import inspect_definition, plugin_params, portable, remap, unpack
from app.mcp import server

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 48 * 1024 * 1024


def require(condition):
    if not condition:
        raise ValueError('unverified')


def outside_repo(path: Path):
    require(path.is_absolute() and not path.resolve().is_relative_to(ROOT) and not path.is_symlink())


def save(path: Path, data: bytes):
    outside_repo(path)
    require(len(data) <= LIMIT)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def load(path: Path) -> bytes:
    outside_repo(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as src:
        mode = os.fstat(src.fileno())
        require(stat.S_ISREG(mode.st_mode) and mode.st_uid == os.getuid() and not mode.st_mode & 0o077)
        data = src.read(LIMIT + 1)
        require(0 < len(data) <= LIMIT)
        return data


PROJECT_FORMAT = 'ds-project-backup-v1'
TEXT_SUFFIXES = {'txt', 'sql', 'py', 'sh', 'json', 'xml', 'properties', 'conf', 'yaml', 'yml', 'csv'}


def encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()


def seal(box: Fernet, path: Path, archive: dict) -> None:
    raw = encode(archive)
    require(len(raw) <= LIMIT)
    save(path, box.encrypt(raw))
    require(box.decrypt(load(path)) == raw)


async def resource_backup(ds, tenant: str, bindings: set, cache: dict, include_binary: bool = False) -> dict:
    path = next(iter(bindings)).path
    resource = ResourceDeployment(ds, None, PolicySettings.for_mcp(), '', tenant, path, '')
    _, suffix = resource.validate_target()
    for binding in bindings:
        require(await verify_resource(ds, tenant, binding, cache=cache))
    row = await _resource_row(ds, tenant, path, cache)
    # viewResource is a line-oriented projection. It cannot recover arbitrary bytes.
    mimes = [(row.get(key) or '').split(';')[0].strip().lower() for key in ('contentType', 'mimeType')]
    if (suffix.lower() not in TEXT_SUFFIXES or row.get('binary') or row.get('isBinary')
            or any(m and not m.startswith('text/') and m not in {'application/json', 'application/xml'} for m in mimes)):
        if not include_binary:
            return dict(metadata=row, mode='metadataOnly')
        require(row.get('id') is not None and row.get('directory', row.get('isDirectory')) is False)
        raw = await ds.download_archive_resource(path, row['size'])
        require(len(raw) == row['size'] and await _resource_row(ds, tenant, path) == row)
        return dict(metadata=row, mode='binary', content=base64.b64encode(raw).decode('ascii'),
                    sha256=sha256(raw).hexdigest())
    text = await resource._content()
    require('\x00' not in text and '\ufffd' not in text and await _resource_row(ds, tenant, path) == row)
    return dict(metadata=row, mode='viewResourceUtf8', content=text, sha256=sha256(text.encode()).hexdigest())


def project_summary(archive: dict) -> dict:
    resources = archive['resources']
    missing = sum(item['mode'] == 'metadataOnly' for item in resources)
    binaries = sum(item['mode'] == 'binary' for item in resources)
    return dict(binaryResourceCount=binaries, definitionCount=len(archive['definitions']), scheduleCount=len(archive['schedules']),
                resourceCount=len(resources), metadataOnlyCount=missing, textResourceCount=len(resources) - missing - binaries,
                archiveDigest=request_digest(archive))


class _ArchiveReader:
    """Only archive GETs may wait for the per-client budget. Never retry a write."""
    def __init__(self, ds):
        self.ds = ds
        self.base_url = ds.base_url

    def __getattr__(self, name):
        if name not in {'list_workflow_definitions', 'get_workflow_definition', 'list_schedules',
                        'list_resources', 'view_resource', 'download_archive_resource'}:
            raise AttributeError(name)

        async def read(*args, **kwargs):
            method = getattr(self.ds, name)
            try:
                return await method(*args, **kwargs)
            except DSClientError as exc:
                if exc.code != 'rate_limited':
                    raise
                delay = self.ds.request_budget()['retryAfterSeconds']
                require(type(delay) is int and 0 <= delay <= 61)
                await asyncio.sleep(max(1, delay))
                return await method(*args, **kwargs)
        return read


async def backup_project(ds, project: str, tenant: str, include_binary: bool = False) -> dict:
    require(tenant and tenant == tenant.strip() and len(tenant) <= 120)
    ds = _ArchiveReader(ds)
    catalog = await pages(lambda n: ds.list_workflow_definitions(project, n, 100), 'code')
    require(1 <= len(catalog) <= 1000)
    definitions, schedules, resources = [], [], []
    identities, schedule_ids = set(), set()
    paths, cache = {}, {}
    size = 0
    for entry in catalog:
        code = numeric_code(entry['code'])
        require(str(entry.get('projectCode', project)) == project)
        payload = await ds.get_workflow_definition(project, code)
        require(str(payload.get('code', 0)) == '0' and payload.get('success') is not False)
        data = payload['data']
        root, tasks, _, parents = inspect_definition(data, (project, code))
        identity = numeric_code(root['id'])
        require(identity not in identities and all(str(entry[k]) == str(root[k])
                for k in ('id', 'version', 'name', 'releaseState') if k in entry))
        identities.add(identity)
        for task in tasks.values():
            refs = parse_references({**task, 'taskParams': plugin_params(task, parents)})
            require(not refs.id_only)
            for binding in refs.bindings:
                paths.setdefault(binding.path, set()).add(binding)
        rows = await collect(lambda n: ds.list_schedules(project, identity, n, 100, code),
                             key='id', page_size=100, keys=('totalList', 'list', 'schedules'))
        for row in rows:
            sid = numeric_code(row['id'])
            require(sid not in schedule_ids and str(row['processDefinitionCode']) == code
                    and str(row.get('projectCode', project)) == project
                    and str(row.get('processDefinitionId', identity)) == identity
                    and isinstance(row['crontab'], str) and row['crontab'].strip()
                    and row['releaseState'] in ('ONLINE', 'OFFLINE'))
            schedule_ids.add(sid)
        size += len(encode(data)) + len(encode(rows))
        require(size <= LIMIT)
        definitions.append(data)
        schedules.extend(rows)
    # Refuse to publish an archive the offline planner cannot parse.
    restore_plan(project, definitions)
    for path in sorted(paths):
        item = await resource_backup(ds, tenant, paths[path], cache, include_binary)
        size += len(encode(item))
        require(size <= LIMIT)
        resources.append(item)
    def catalog_identity(rows):
        return {str(row['code']): tuple(row.get(k) for k in ('id', 'projectCode', 'name', 'version', 'releaseState'))
                for row in rows}
    latest = await pages(lambda n: ds.list_workflow_definitions(project, n, 100), 'code')
    require(catalog_identity(catalog) == catalog_identity(latest))
    return dict(format=PROJECT_FORMAT, endpoint=request_digest(ds.base_url), projectCode=project,
                tenant=tenant, definitions=definitions, schedules=schedules, resources=resources)


async def run(args):
    if args.command == 'keygen':
        save(args.key, Fernet.generate_key())
        return {'generated': True}
    box = Fernet(load(args.key))
    if args.command in ('backup', 'backup-project'):
        ds = DolphinSchedulerClient(DSSettings.from_environment())
        project = numeric_code(args.project)
        require((await ds.discover_capabilities())['version'] == '3.2.0')
        if args.command == 'backup-project':
            archive = await backup_project(ds, project, args.tenant, getattr(args, 'include_binary', False))
            seal(box, args.archive, archive)
            return dict(saved=True, **project_summary(archive))
        code = numeric_code(args.code)
        data = (await ds.get_workflow_definition(project, code))['data']
        root = data['processDefinition']
        require(str(root['projectCode']) == project and str(root['code']) == code)
        require(isinstance(data['taskDefinitionList'], list) and isinstance(data['processTaskRelationList'], list))
        archive = dict(format='ds-backup-v1', endpoint=request_digest(ds.base_url), definition=data)
        seal(box, args.archive, archive)
        return dict(saved=True, definitionDigest=request_digest(data), version=numeric_code(root['version']))
    archive = unpack(box.decrypt(load(args.archive)).decode())
    if archive['format'] == PROJECT_FORMAT:
        plan = restore_plan(archive['projectCode'], archive['definitions'])
        if args.command == 'extract-resource':
            item, = [r for r in archive['resources'] if r['metadata']['fullName'] == args.resource]
            require(item['mode'] in ('binary', 'viewResourceUtf8'))
            raw = (base64.b64decode(item['content'], validate=True) if item['mode'] == 'binary'
                   else item['content'].encode('utf-8'))
            require(sha256(raw).hexdigest() == item['sha256'])
            save(args.output, raw)
            return dict(extracted=True, sha256=item['sha256'], size=len(raw))
        if args.command == 'plan':
            return dict(**plan, **project_summary(archive), schedulesApplied=False, resourcesApplied=False)
        if args.command == 'verify':
            return dict(archiveVerified=True, **project_summary(archive))
        code = numeric_code(args.code)
        original, = [data for data in archive['definitions'] if str(data['processDefinition']['code']) == code]
    else:
        require(archive['format'] == 'ds-backup-v1')
        original = archive['definition']
        if args.command == 'verify':
            return dict(archiveVerified=True, definitionDigest=request_digest(original))
        if args.command == 'plan':
            return restore_plan(str(original['processDefinition']['projectCode']), [original])
        if getattr(args, 'code', None) is not None:
            require(numeric_code(args.code) == str(original['processDefinition']['code']))
    require(args.command == 'restore')
    ds = DolphinSchedulerClient(DSSettings.from_environment())
    project = numeric_code(args.project)
    moved = (archive['endpoint'] != request_digest(ds.base_url) or
             str(original['processDefinition']['projectCode']) != project)
    mappings = unpack(load(args.mapping).decode()) if args.mapping else {}
    data = remap(original, mappings, project, moved)
    node = project, numeric_code(data['processDefinition']['code'])
    steps, worker, _ = portable(data, inspect_definition(data, node), args.name)
    # Both CLI paths must pass the importer's full target catalog and name checks.
    from app.mcp.workflow_tools import _import
    review = await _import(ds, project, args.name, data, False, '', '')
    step_data = [s.model_dump() for s in steps]
    ready = await server.dolphinscheduler_preflight_workflow(project, args.name, step_data, args.tenant, worker)
    plan = request_digest(['restore-v2', ds.base_url, ds._token, project, args.name, args.tenant,
                           request_digest(archive), data])
    if not args.apply:
        return dict(preview=True, ready=ready['ready'], checks=ready['checks'], planDigest=plan,
                    sourceDigest=request_digest(original), targetDigest=request_digest(data), mapped=moved,
                    restoresSchedules=False, restoresResources=False, resourceContentsVerified=False)
    require(ready['ready'] and args.expected_digest == plan and args.idempotency_key
            and 16 <= len(args.idempotency_key.strip()) <= 128 and args.idempotency_key.strip() == args.idempotency_key)
    result = await _import(ds, project, args.name, data, True, review['planDigest'], args.idempotency_key)
    return {k: result[k] for k in ('created', 'verified', 'definitionCode', 'version', 'releaseState')}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest='command', required=True)
    for mode in ('keygen', 'backup', 'backup-project', 'verify', 'plan', 'restore', 'extract-resource'):
        sub = modes.add_parser(mode, allow_abbrev=False)
        sub.add_argument('--key', type=Path, required=True)
        if mode != 'keygen':
            sub.add_argument('--archive', type=Path, required=True)
        if mode in ('backup', 'backup-project', 'restore'):
            sub.add_argument('--project', required=True)
        if mode in ('backup', 'restore'):
            sub.add_argument('--code', required=mode == 'backup')
        if mode in ('backup-project', 'restore'):
            sub.add_argument('--tenant', required=True)
        if mode == 'backup-project':
            sub.add_argument('--include-binary', action='store_true')
        if mode == 'extract-resource':
            sub.add_argument('--resource', required=True)
            sub.add_argument('--output', type=Path, required=True)
        if mode == 'restore':
            sub.add_argument('--name', required=True)
            sub.add_argument('--mapping', type=Path)
            sub.add_argument('--apply', choices=['true', 'false'], default='false')
            sub.add_argument('--expected-digest')
            sub.add_argument('--idempotency-key')
    args = parser.parse_args()
    if args.command == 'restore':
        args.apply = args.apply == 'true'
    try:
        print(json.dumps(asyncio.run(run(args)), ensure_ascii=False))
    except Exception as exc:
        if args.command == 'restore' and not args.apply:
            print('拒绝恢复预览。请检查归档、目标重名、目录完整性、映射及 DEPENDENT/SWITCH 引用。', file=sys.stderr)
        else:
            print(f'操作未核实（{type(exc).__name__}）。请检查输入、文件权限、映射及 DS 状态，提交后请先回读，不要重发。', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
