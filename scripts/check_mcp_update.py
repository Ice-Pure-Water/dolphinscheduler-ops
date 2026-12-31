"""Offline pre-switch checks. Only the installed updater supplies the probe code."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


API = Path('platform/apps/api')
CORE = {'dolphinscheduler_get_mcp_version', 'dolphinscheduler_get_write_boundary',
        'dolphinscheduler_list_projects'}


class CheckFailed(Exception):
    pass


def _child(mode: str) -> None:
    # Runs under the deployment interpreter in isolated mode, with no DS settings.
    import runpy
    import tomllib
    from importlib.metadata import version

    def offline(event: str, args: tuple) -> None:
        if event in {'socket.connect', 'socket.bind', 'socket.getaddrinfo'}:
            raise PermissionError('offline probe')

    sys.addaudithook(offline)
    if mode == 'lock':
        lock = tomllib.loads(Path('uv.lock').read_text())
        project = tomllib.loads(Path('pyproject.toml').read_text())['project']
        packages = lock['package']
        root = next(p for p in packages if p['name'] == project['name'])
        if not root['dependencies'] or len(root['dependencies']) != len(project['dependencies']):
            raise ValueError('missing dependencies')
        for dep in root['dependencies']:
            if not any(p['name'] == dep['name'] and p['version'] == version(dep['name']) for p in packages):
                raise ValueError('dependency mismatch')
        return

    sys.path.insert(0, str(Path.cwd()))
    import app.mcp
    if Path(app.mcp.__file__).resolve().parent != Path.cwd() / 'app/mcp':
        raise ImportError('unexpected source')
    if mode == 'stdio':
        runpy.run_module('app.mcp.server', run_name='__main__')
    elif mode == 'http':
        import uvicorn  # noqa: F401
        from app.mcp.http_server import app, server
        if not callable(app):
            raise TypeError('invalid ASGI app')
        print(json.dumps([tool.name for tool in asyncio.run(server.list_tools())]))


def _command(python: Path, mode: str) -> list[str]:
    return [str(python), '-I', '-B', str(Path(__file__).resolve()), mode]


async def _stdio(python: Path, api: Path, env: dict[str, str]) -> set[str]:
    proc = await asyncio.create_subprocess_exec(
        *_command(python, 'stdio'), cwd=api, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, limit=4 * 1024 * 1024,
    )
    try:
        async def rpc(method: str, seq: int | None = None, **params) -> dict:
            message = dict(jsonrpc='2.0', method=method, params=params)
            if seq is not None:
                message['id'] = seq
            proc.stdin.write(json.dumps(message).encode() + b'\n')
            await proc.stdin.drain()
            if seq is None:
                return {}
            reply = json.loads(await proc.stdout.readline())
            if reply['jsonrpc'] != '2.0' or reply['id'] != seq or 'error' in reply:
                raise CheckFailed('stdio_failed')
            return reply['result']

        init = await rpc('initialize', 1, protocolVersion='2025-06-18', capabilities={},
                         clientInfo={'name': 'upgrade-check', 'version': '1'})
        if 'tools' not in init['capabilities']:
            raise CheckFailed('stdio_failed')
        await rpc('notifications/initialized')
        names: set[str] = set()
        cursors: set[str] = set()
        params = {}
        while True:
            result = await rpc('tools/list', 2 + len(cursors), **params)
            for tool in result['tools']:
                name = tool['name']
                if (not isinstance(name, str) or not name or name in names
                        or not isinstance(tool['inputSchema'], dict)):
                    raise CheckFailed('stdio_failed')
                names.add(name)
            cursor = result.get('nextCursor')
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise CheckFailed('stdio_failed')
            cursors.add(cursor)
            params = {'cursor': cursor}
        proc.stdin.close()
        if await proc.wait():
            raise CheckFailed('stdio_failed')
        return names
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


def check_candidate(root: Path, target: str, python: Path, loaded: set[str] | None) -> None:
    stage = 'snapshot_failed'
    try:
        with tempfile.TemporaryDirectory(prefix='mcp-check-') as tmp:
            scratch = Path(tmp).resolve()
            snapshot = scratch / 'source'
            api = snapshot / API
            # A private index avoids changing HEAD, registered worktrees or deployment files.
            for args in (['read-tree', target], ['checkout-index', '--all', f'--prefix={snapshot}/']):
                subprocess.run(['git', '-C', str(root), *args], check=True, timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=dict(os.environ, GIT_INDEX_FILE=str(scratch / 'index')))
            if (api / '.venv').exists() or any(p.is_symlink() for p in snapshot.rglob('*')):
                raise CheckFailed(stage)
            stage = 'dependency_failed'
            for name in ('pyproject.toml', 'uv.lock'):
                if (api / name).read_bytes() != (root / API / name).read_bytes():
                    raise CheckFailed('dependency_changed')
            env = {'HOME': str(scratch), 'TMPDIR': str(scratch), 'PATH': os.defpath,
                   'PLATFORM_DATABASE_URL': 'sqlite:///:memory:', 'DS_MCP_HTTP_API_KEY': 'probe-only'}

            def run(command: list[str]) -> bytes:
                return subprocess.run(command, env=env, cwd=api, check=True, timeout=10,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL).stdout

            run(_command(python, 'lock'))
            uv = shutil.which('uv')
            if uv:
                run([uv, 'lock', '--check', '--offline', '--no-config', '--no-python-downloads',
                     '--python', str(python)])
            stage = 'entrypoint_failed'
            for name in ('check_mcp_update', 'update_checkout', 'run_mcp_deployment', 'run_platform_mcp_with_keychain'):
                script = snapshot / 'scripts' / f'{name}.py'
                contents = script.read_bytes()
                compile(contents, script.name, 'exec')
                # Catch accidental reverts to launchers predating the MCP guard.
                if name == 'update_checkout' and b'--mcp' not in contents:
                    raise CheckFailed(stage)
                if name.startswith('run_'):
                    calls = [node for node in ast.walk(ast.parse(contents)) if isinstance(node, ast.Call)
                             and isinstance(node.func, ast.Name) and node.func.id == 'update_checkout']
                    if not calls or not all(any(kw.arg == 'mcp' and isinstance(kw.value, ast.Constant)
                                                and kw.value.value is True for kw in call.keywords) for call in calls):
                        raise CheckFailed(stage)
            stage = 'stdio_failed'
            if loaded is None:
                loaded = asyncio.run(asyncio.wait_for(_stdio(python, root / API, env), 10))
            names = asyncio.run(asyncio.wait_for(_stdio(python, api, env), 10))
            if not loaded or not (CORE | loaded) <= names:
                raise CheckFailed('tools_missing')
            stage = 'http_failed'
            if set(json.loads(run(_command(python, 'http')))) != names:
                raise CheckFailed('tools_missing')
    except CheckFailed:
        raise
    except (asyncio.TimeoutError, subprocess.TimeoutExpired):
        raise CheckFailed('probe_timeout') from None
    except Exception:
        raise CheckFailed(stage) from None


if __name__ == '__main__':
    _child(sys.argv[1])
