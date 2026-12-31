"""Offline integration checks using only disposable local Git repositories."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from app.mcp import runtime

ROOT = Path(__file__).resolve().parents[4]
API = Path('platform/apps/api')


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    import update_checkout as updater
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', '/dev/null')
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    source, deploy = tmp_path / 'source', tmp_path / 'deploy'
    source.mkdir()
    git(source, 'init', '-q', '-b', 'main')
    git(source, 'config', 'user.name', 'Offline')
    git(source, 'config', 'user.email', 'offline@example.invalid')
    (source / '.gitignore').write_text('.venv\n*.local\n')
    shutil.copytree(ROOT / API / 'app', source / API / 'app', ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('pyproject.toml', 'uv.lock'):
        shutil.copy(ROOT / API / name, source / API)
    (source / 'scripts').mkdir()
    for name in ('update_checkout', 'check_mcp_update', 'run_mcp_deployment', 'run_platform_mcp_with_keychain'):
        shutil.copy(ROOT / 'scripts' / f'{name}.py', source / 'scripts')
    git(source, 'add', '.')
    git(source, 'commit', '-qm', 'baseline')
    git(tmp_path, 'clone', '-q', str(source), str(deploy))
    (deploy / API / '.venv').symlink_to(sys.prefix, target_is_directory=True)
    monkeypatch.setattr(updater, 'EXPECTED_REMOTES', {str(source)})
    monkeypatch.setenv('DS_ACCESS_TOKEN', 'SECRET_SENTINEL')
    monkeypatch.setenv('DS_MCP_GITHUB_WEBHOOK_SECRET', 'SECRET_SENTINEL')
    return updater, source, deploy


def commit(source, name, text):
    (source / name).write_text(text)
    git(source, 'add', '-f', str(name))
    git(source, 'commit', '-qm', 'candidate')
    return git(source, 'rev-parse', 'HEAD')


def test_real_stdio_and_http_before_fast_forward(repos):
    updater, source, deploy = repos
    name = API / 'app/mcp/server.py'
    target = commit(source, name, (source / name).read_text().replace('if __name__ == "__main__":', '''
import os
assert not os.getenv('DS_ACCESS_TOKEN') and not os.getenv('DS_MCP_GITHUB_WEBHOOK_SECRET')
assert os.environ['PLATFORM_DATABASE_URL'] == 'sqlite:///:memory:'
if __name__ == "__main__":'''))
    before = git(deploy, 'rev-parse', 'HEAD')
    assert updater.update_checkout(deploy, mcp=True) == dict(before=before, current=target, updated=True)
    assert git(deploy, 'rev-parse', 'HEAD') == target
    assert not git(deploy, 'status', '--porcelain')
    assert not updater.update_checkout(deploy, mcp=True)['updated']


@pytest.mark.parametrize('name,text,reason', [
    (API / 'app/mcp/server.py', 'raise Exception("SECRET_SENTINEL")', 'stdio_failed'),
    (API / 'app/mcp/http_server.py', 'raise Exception("SECRET_SENTINEL")', 'http_failed'),
    (API / 'uv.lock', 'not a lock', 'dependency_changed'),
    ('scripts/update_checkout.py', 'invalid syntax', 'entrypoint_failed'),
    ('scripts/run_mcp_deployment.py', 'update_checkout(root)', 'entrypoint_failed'),
    ('notes', 'candidate', 'tools_missing'),
])
def test_candidate_rejected_skill_independent(repos, name, text, reason, capsys):
    updater, source, deploy = repos
    before = git(deploy, 'rev-parse', 'HEAD')
    target = commit(source, name, text)
    loaded = {'loaded_only'} if name == 'notes' else {'dolphinscheduler_list_projects'}
    with pytest.raises(updater.UpdateError) as failed:
        updater.update_checkout(deploy, mcp=True, loaded=loaded, loaded_commit=before)
    assert failed.value.code == reason and failed.value.fallback
    assert git(deploy, 'rev-parse', 'HEAD') == before
    assert not git(deploy, 'status', '--porcelain')
    assert 'SECRET_SENTINEL' not in str(capsys.readouterr()) + str(failed.value)
    assert updater.update_checkout(deploy)['current'] == target


def test_recheck_local_edits_and_pin_target(repos, monkeypatch):
    updater, source, deploy = repos
    import check_mcp_update
    target = commit(source, 'notes', 'candidate')
    before = git(deploy, 'rev-parse', 'HEAD')
    local = deploy / 'local-edit'
    monkeypatch.setattr(check_mcp_update, 'check_candidate', lambda *_: local.write_text('mine'))
    with pytest.raises(updater.UpdateError, match='local changes'):
        updater.update_checkout(deploy, mcp=True)
    assert local.read_text() == 'mine'
    assert git(deploy, 'rev-parse', 'HEAD') == before
    local.rename(deploy / 'edit.local')

    def move_remote(*_):
        commit(source, 'notes', 'not checked')
        git(deploy, 'fetch', '-q', 'origin')

    monkeypatch.setattr(check_mcp_update, 'check_candidate', move_remote)
    assert updater.update_checkout(deploy, mcp=True)['current'] == target
    assert (deploy / 'notes').read_text() == 'candidate'
    commit(source, 'edit.local', 'upstream')
    with pytest.raises(updater.UpdateError):
        updater.update_checkout(deploy)
    assert (deploy / 'edit.local').read_text() == 'mine'


def test_failure_redaction_and_restart_recovery(monkeypatch):
    monkeypatch.setenv('DS_MCP_HTTP_API_KEY', 'test-only')
    monkeypatch.delenv('DS_MCP_RUNTIME_CONFIG_FILE', raising=False)
    from app.mcp import http_server
    controller = runtime.RuntimeController()
    controller.loaded_tools = {'loaded_only'}
    run = Mock(return_value=subprocess.CompletedProcess([], 2, '', json.dumps({
        'code': 'tools_missing', 'error': 'SECRET_SENTINEL'})))
    monkeypatch.setattr(runtime.subprocess, 'run', run)
    assert not controller.check_github_update_daily(force=True)
    cmd = run.call_args.args[0]
    assert '--mcp' in cmd and '--loaded-tool=loaded_only' in cmd
    assert controller.report()['githubUpdate']['reason'] == 'tools_missing'
    run.return_value.stderr = '{"code":"SECRET_SENTINEL"}'
    assert not controller.check_github_update_daily(force=True)
    assert 'SECRET_SENTINEL' not in str(controller.report()) and not controller.restart_pending()
    run.return_value = subprocess.CompletedProcess([], 0, json.dumps(dict(ok=True, updated=True, current='a'*40)))
    assert controller.check_github_update_daily(force=True) and controller.claim_restart()
    monkeypatch.setattr(http_server.os, 'execvpe', Mock(side_effect=OSError('SECRET_SENTINEL')))
    asyncio.run(http_server._restart_after_response(controller))
    status = controller.report()['githubUpdate']
    assert status['status'] == 'restart_failed' and not status['restartPending']
    assert status['manualRestartRequired'] and 'SECRET_SENTINEL' not in str(status)

    assert not controller.github_update_due()
    assert not asyncio.run(controller.update_when_idle(force=True))
    assert controller.report()['githubUpdate']['status'] == 'restart_failed'


def test_deployment_uses_old_interpreter_on_probe_failure(repos, monkeypatch, capsys):
    updater, source, deploy = repos
    import run_mcp_deployment as launcher
    commit(source, API / 'uv.lock', 'SECRET_SENTINEL')
    before = git(deploy, 'rev-parse', 'HEAD')
    monkeypatch.setattr(launcher, 'DEFAULT_ROOT', deploy)
    monkeypatch.setattr(launcher.sys, 'argv', ['launch', 'http'])
    monkeypatch.chdir(deploy)
    execute = Mock()
    monkeypatch.setattr(launcher.os, 'execvpe', execute)
    assert launcher.main() == 0
    executable, command, env = execute.call_args.args
    assert executable == str(deploy / API / '.venv/bin/python')
    assert command[1:3] == ['-m', 'uvicorn']
    assert env['DS_MCP_STARTUP_FAILURE'] == 'dependency_changed'
    monkeypatch.setenv('DS_MCP_STARTUP_FAILURE', env['DS_MCP_STARTUP_FAILURE'])
    status = runtime.RuntimeController().report()['githubUpdate']
    assert status['trigger'] == 'startup' and status['reason'] == 'dependency_changed'
    assert git(deploy, 'rev-parse', 'HEAD') == before
    assert 'SECRET_SENTINEL' not in str(capsys.readouterr())
    (deploy / 'local-edit').write_text('mine')
    assert launcher.main() == 2
    execute.assert_called_once()


def test_running_commit_mismatch_and_rollback_refused(repos):
    updater, source, deploy = repos
    before = git(deploy, 'rev-parse', 'HEAD')
    with pytest.raises(updater.UpdateError) as failed:
        updater.update_checkout(deploy, mcp=True, loaded_commit='b' * 40)
    assert failed.value.code == 'checkout_changed'
    newer = commit(source, 'notes', 'newer')
    updater.update_checkout(deploy)
    git(source, 'switch', '-qc', 'other')
    git(source, 'update-ref', 'refs/heads/main', before, newer)
    with pytest.raises(updater.UpdateError) as failed:
        updater.update_checkout(deploy, mcp=True)
    assert failed.value.code == 'diverged'
    assert git(deploy, 'rev-parse', 'HEAD') == newer


def test_probe_timeout_and_invalid_installed_lock(repos, monkeypatch):
    updater, source, deploy = repos
    import check_mcp_update as checks
    commit(source, 'notes', 'candidate')
    before = git(deploy, 'rev-parse', 'HEAD')
    with monkeypatch.context() as patch:
        async def timeout(*args):
            raise asyncio.TimeoutError('SECRET_SENTINEL')
        patch.setattr(checks, '_stdio', timeout)
        with pytest.raises(updater.UpdateError) as failed:
            updater.update_checkout(deploy, mcp=True)
        assert failed.value.code == 'probe_timeout'
    assert git(deploy, 'rev-parse', 'HEAD') == before
    lock = API / 'uv.lock'
    altered = (source / lock).read_text().replace('name = "mcp"\nversion = "', 'name = "mcp"\nversion = "999.')
    assert altered != (source / lock).read_text()
    commit(source, lock, altered)
    updater.update_checkout(deploy)
    commit(source, 'notes', 'new candidate')
    with pytest.raises(updater.UpdateError) as failed:
        updater.update_checkout(deploy, mcp=True)
    assert failed.value.code == 'dependency_failed'
