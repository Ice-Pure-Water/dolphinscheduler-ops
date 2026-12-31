#!/usr/bin/env python3
"""Trusted local client. Never send archive keys or plaintext backups through MCP."""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import sys

from cryptography.fernet import Fernet
from app.ds.client import DSSettings, DolphinSchedulerClient
from app.ds.jobs import request_digest
from app.ds.resource_refs import numeric_code
from app.mcp.workflow_definition import inspect_definition, portable, unpack
from app.mcp import server

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 8 * 1024 * 1024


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


def remap(data: dict, mappings: dict, project: str, require_all: bool) -> dict:
    """Only change explicit, structured links. Never rewrite SQL or scripts."""
    doc = deepcopy(data)
    root = doc['processDefinition']
    inspect_definition(doc, (numeric_code(root['projectCode']), numeric_code(root['code'])))
    require(set(mappings) <= {'sources', 'children', 'resources', 'environments', 'workers', 'queues'})
    used = set()

    def mapped(kind, value):
        k = str(value)
        if k not in mappings.get(kind, {}):
            require(not require_all)
            return value
        used.add((kind, k))
        return mappings[kind][k]

    root['projectCode'] = int(project)
    for edge in doc['processTaskRelationList']:
        if 'projectCode' in edge:
            edge['projectCode'] = int(project)
    for task in doc['taskDefinitionList']:
        task['projectCode'] = int(project)
        params = unpack(task['taskParams'])
        task['taskParams'] = params
        if task['taskType'] == 'SQL':
            params['datasource'] = int(numeric_code(mapped('sources', params['datasource'])))
        if task['taskType'] == 'SUB_PROCESS':
            code = params['processDefinitionCode']
            if str(code) in mappings.get('children', {}):
                target = mapped('children', code)
                require(set(target) == {'code', 'version'})
                params.update(processDefinitionCode=int(numeric_code(target['code'])),
                              processDefinitionVersion=int(numeric_code(target['version'])))
            else:
                require(not require_all)
        if task.get('environmentCode', -1) != -1:
            task['environmentCode'] = int(numeric_code(mapped('environments', task['environmentCode'])))
        task['workerGroup'] = mapped('workers', task.get('workerGroup', 'default'))
        if params.get('yarnQueue'):
            params['yarnQueue'] = mapped('queues', params['yarnQueue'])
        refs = params.get('resourceList', [])
        if params.get('mainJar'):
            refs = [*refs, params['mainJar']]
        for ref in refs:
            require(isinstance(ref, dict))
            keys = [k for k in ('resourceName', 'fullName') if ref.get(k)]
            require(keys and len({ref[k] for k in keys}) == 1)
            old = ref[keys[0]]
            if old in mappings.get('resources', {}):
                target = mapped('resources', old)
                require(set(target) == {'path', 'id'})
                for k in keys:
                    ref[k] = target['path']
                ref['id'] = int(numeric_code(target['id']))
            else:
                require(not require_all)
    require(used == {(k, old) for k, section in mappings.items() for old in section})
    return doc


async def run(args):
    if args.command == 'keygen':
        save(args.key, Fernet.generate_key())
        return {'generated': True}
    box = Fernet(load(args.key))
    if args.command == 'backup':
        ds = DolphinSchedulerClient(DSSettings.from_environment())
        project, code = numeric_code(args.project), numeric_code(args.code)
        require((await ds.discover_capabilities())['version'] == '3.2.0')
        data = (await ds.get_workflow_definition(project, code))['data']
        root = data['processDefinition']
        require(str(root['projectCode']) == project and str(root['code']) == code)
        require(isinstance(data['taskDefinitionList'], list) and isinstance(data['processTaskRelationList'], list))
        archive = dict(format='ds-backup-v1', endpoint=request_digest(ds.base_url), definition=data)
        encrypted = box.encrypt(json.dumps(archive, ensure_ascii=False, allow_nan=False).encode())
        save(args.archive, encrypted)
        require(box.decrypt(load(args.archive)) == box.decrypt(encrypted))
        return dict(saved=True, definitionDigest=request_digest(data), version=numeric_code(root['version']))
    archive = unpack(box.decrypt(load(args.archive)).decode())
    require(archive['format'] == 'ds-backup-v1')
    original = archive['definition']
    if args.command == 'verify':
        return dict(archiveVerified=True, definitionDigest=request_digest(original))
    ds = DolphinSchedulerClient(DSSettings.from_environment())
    project = numeric_code(args.project)
    moved = (archive['endpoint'] != request_digest(ds.base_url) or
             str(original['processDefinition']['projectCode']) != project)
    mappings = unpack(load(args.mapping).decode()) if args.mapping else {}
    data = remap(original, mappings, project, moved)
    node = project, numeric_code(data['processDefinition']['code'])
    steps, worker, options = portable(data, inspect_definition(data, node), args.name)
    step_data = [s.model_dump() for s in steps]
    ready = await server.dolphinscheduler_preflight_workflow(project, args.name, step_data, args.tenant, worker)
    plan = request_digest(['restore-v1', ds.base_url, ds._token, project, args.name, args.tenant, data])
    if not args.apply:
        return dict(preview=True, ready=ready['ready'], checks=ready['checks'], planDigest=plan,
                    sourceDigest=request_digest(original), targetDigest=request_digest(data), mapped=moved)
    require(ready['ready'] and args.expected_digest == plan and args.idempotency_key
            and 16 <= len(args.idempotency_key.strip()) <= 128 and args.idempotency_key.strip() == args.idempotency_key)
    # Reuse the server's same-project preview, name collision guard and verified OFFLINE creation.
    from app.mcp.workflow_tools import _import
    review = await _import(ds, project, args.name, data, False, '', '')
    result = await _import(ds, project, args.name, data, True, review['planDigest'], args.idempotency_key)
    return {k: result[k] for k in ('created', 'verified', 'definitionCode', 'version', 'releaseState')}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest='command', required=True)
    for mode in ('keygen', 'backup', 'verify', 'restore'):
        sub = modes.add_parser(mode, allow_abbrev=False)
        sub.add_argument('--key', type=Path, required=True)
        if mode != 'keygen':
            sub.add_argument('--archive', type=Path, required=True)
        if mode in ('backup', 'restore'):
            sub.add_argument('--project', required=True)
        if mode == 'backup':
            sub.add_argument('--code', required=True)
        if mode == 'restore':
            sub.add_argument('--tenant', required=True)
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
        print(f'操作未核实（{type(exc).__name__}）。请检查输入、文件权限、映射及 DS 状态，提交后请先回读，不要重发。', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
