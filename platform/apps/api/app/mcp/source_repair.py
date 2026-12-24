"""Controlled source repair and upload for the HTTP MCP.

A repair receives an explicit unified diff, applies it only in a temporary
worktree, runs the MCP regression test, and pushes a repair branch. It never
pushes main, force pushes, deletes branches, or changes DS permissions.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any


DEFAULT_REPOSITORY = "Ice-Pure-Water/dolphinscheduler-ops"
DEFAULT_ALLOWED_PREFIXES = ("platform/apps/api/app/mcp/", "platform/apps/api/tests/")
_BRANCH_RE = re.compile(r"^repair/ds-mcp/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_MAX_PATCH_BYTES = 1024 * 1024


def _run(command: list[str], cwd: Path, *, timeout: int = 300, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False, env=env)


def _remote_matches(repository: str, remote: str) -> bool:
    remote = remote.strip()
    accepted = {
        f"https://github.com/{repository}",
        f"https://github.com/{repository}.git",
        f"git@github.com:{repository}.git",
        f"ssh://git@github.com/{repository}.git",
    }
    return remote in accepted


def _validate_branch(branch: str, root: Path) -> None:
    if not _BRANCH_RE.fullmatch(branch):
        raise ValueError("branch 必须以 repair/ds-mcp/ 开头，禁止直接操作 main 或任意其他分支")
    if any(part in {".", ".."} for part in branch.split("/")):
        raise ValueError("branch 不能包含 . 或 .. 路径段")
    checked = _run(["git", "check-ref-format", "--branch", branch], root, timeout=20)
    if checked.returncode != 0:
        raise ValueError("branch 不是有效的 Git 分支名")


def _repo_root() -> Path:
    configured = os.getenv("DS_MCP_SOURCE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[5]


_SENSITIVE_ENV = re.compile(
    r"^(?:DS_|GH_|GITHUB_|AWS_|AZURE_|GOOGLE_|GIT_ASKPASS$|SSH_AUTH_SOCK$|SSH_ASKPASS$)"
    r"|(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_KEY|PRIVATE_KEY)$",
    re.IGNORECASE,
)


def _allowed_paths() -> tuple[str, ...]:
    raw = os.getenv("DS_MCP_SOURCE_ALLOWED_PREFIXES", "")
    values = tuple(item.strip().rstrip("/") + "/" for item in raw.split(",") if item.strip())
    return values or DEFAULT_ALLOWED_PREFIXES


def _sanitized_env() -> dict[str, str]:
    """Run patched code without inheriting DS, GitHub, or cloud credentials."""
    return {key: value for key, value in os.environ.items() if not _SENSITIVE_ENV.search(key)}


def _changed_paths(worktree: Path) -> list[str]:
    tracked = _run(["git", "diff", "--name-only", "--no-renames", "-z", "HEAD"], worktree, timeout=20)
    if tracked.returncode != 0:
        raise RuntimeError("无法列出修复补丁的已跟踪变更")
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard", "-z"], worktree, timeout=20)
    if untracked.returncode != 0:
        raise RuntimeError("无法列出修复补丁的新增文件")
    paths = sorted({item for item in tracked.stdout.split("\0") if item} | {item for item in untracked.stdout.split("\0") if item})
    for item in paths:
        target = worktree / item
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"修复补丁包含不允许的文件类型：{item}")
    return paths


def _assert_allowed(paths: list[str]) -> None:
    allowed = _allowed_paths()
    invalid = []
    for item in paths:
        parsed = PurePosixPath(item)
        if (not item or item.startswith("/") or "\\" in item or "\x00" in item
                or any(part in {".", ".."} for part in parsed.parts)
                or not any(item.startswith(prefix) for prefix in allowed)):
            invalid.append(item)
    if invalid:
        raise ValueError(f"修复补丁包含未允许的源码路径：{', '.join(invalid[:8])}")


def repair_and_upload(*, patch: str, branch: str, commit_message: str, run_tests: bool = True) -> dict[str, Any]:
    if not os.getenv("DS_MCP_SOURCE_REPAIR_ENABLED", "false").lower() == "true":
        raise PermissionError("源码自动修复上传未启用：设置 DS_MCP_SOURCE_REPAIR_ENABLED=true 后再执行")
    if not patch.strip():
        raise ValueError("patch 不能为空")
    if len(patch.encode("utf-8")) > _MAX_PATCH_BYTES:
        raise ValueError("patch 超过 1 MiB 上限")
    if not run_tests:
        raise ValueError("源码修复必须执行 MCP 基线回归测试，不能跳过")
    if len(commit_message.strip()) < 8 or len(commit_message) > 200:
        raise ValueError("commit_message 长度必须在 8–200 字符之间")

    root = _repo_root()
    if not (root / ".git").exists():
        raise RuntimeError(f"源码仓库不存在：{root}")
    _validate_branch(branch, root)
    remote = _run(["git", "remote", "get-url", "origin"], root, timeout=20)
    if remote.returncode != 0:
        raise RuntimeError("无法读取源码仓库 origin")
    repository = os.getenv("DS_MCP_SOURCE_REPOSITORY", DEFAULT_REPOSITORY)
    if not _remote_matches(repository, remote.stdout):
        raise RuntimeError("origin 与 DS_MCP_SOURCE_REPOSITORY 不匹配，已拒绝上传")

    temp_root = Path(tempfile.mkdtemp(prefix="ds-mcp-repair-"))
    try:
        worktree = temp_root / "repo"
        added = _run(["git", "worktree", "add", "--detach", str(worktree), "HEAD"], root, timeout=60)
        if added.returncode != 0:
            raise RuntimeError(f"创建临时源码工作树失败：{added.stderr[-1000:]}")
        patch_file = temp_root / "repair.patch"
        patch_file.write_text(patch, encoding="utf-8")
        checked = _run(["git", "apply", "--check", "--whitespace=error", str(patch_file)], worktree, timeout=60)
        if checked.returncode != 0:
            raise ValueError(f"补丁校验失败：{checked.stderr[-1500:]}")
        applied = _run(["git", "apply", "--whitespace=error", str(patch_file)], worktree, timeout=60)
        if applied.returncode != 0:
            raise ValueError(f"补丁应用失败：{applied.stderr[-1500:]}")
        paths = _changed_paths(worktree)
        if not paths:
            raise ValueError("补丁没有产生源码变更")
        _assert_allowed(paths)

        baseline_test = _run(
            ["git", "show", "HEAD:platform/apps/api/tests/test_ds_mcp.py"], worktree, timeout=20,
        )
        if baseline_test.returncode != 0 or not baseline_test.stdout.strip():
            raise RuntimeError("无法读取基线 MCP 回归测试")
        baseline_file = temp_root / "test_ds_mcp_baseline.py"
        baseline_file.write_text(baseline_test.stdout, encoding="utf-8")
        env = _sanitized_env()
        api_root = str(worktree / "platform" / "apps" / "api")
        env["PYTHONPATH"] = api_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        patched_tests = worktree / "platform" / "apps" / "api" / "tests" / "test_ds_mcp.py"
        test_files = [str(baseline_file)]
        if patched_tests.is_file():
            test_files.append(str(patched_tests))
        command = [
            "uv", "run", "--project", api_root, "pytest", "-q", "-p", "no:cacheprovider",
            *test_files,
        ]
        tested = _run(command, worktree, timeout=600, env=env)
        test_result = {
            "ran": True,
            "passed": tested.returncode == 0,
            "command": "baseline test_ds_mcp.py via pytest -q",
            "output": (tested.stdout + tested.stderr)[-4000:],
        }
        if tested.returncode != 0:
            raise RuntimeError("MCP 基线回归测试未通过，已停止上传")

        committed = _run(["git", "checkout", "-b", branch], worktree, timeout=30)
        if committed.returncode != 0:
            raise RuntimeError(f"创建修复分支失败：{committed.stderr[-1000:]}")
        committed = _run(["git", "add", *paths], worktree, timeout=30)
        if committed.returncode != 0:
            raise RuntimeError(f"暂存修复文件失败：{committed.stderr[-1000:]}")
        committed = _run(["git", "commit", "-m", commit_message.strip()], worktree, timeout=60)
        if committed.returncode != 0:
            raise RuntimeError(f"提交修复失败：{committed.stderr[-1000:]}")
        commit_sha = _run(["git", "rev-parse", "HEAD"], worktree, timeout=20).stdout.strip()
        pushed = _run(["git", "push", "origin", f"HEAD:{branch}"], worktree, timeout=180)
        if pushed.returncode != 0:
            raise RuntimeError(f"推送修复分支失败：{pushed.stderr[-1500:]}")
        return {
            "repository": repository,
            "account": os.getenv("DS_MCP_SOURCE_ACCOUNT", "configured GitHub account"),
            "branch": branch,
            "commit": commit_sha,
            "changedFiles": paths,
            "tests": test_result,
            "restartRequired": True,
            "message": "修复已通过测试并上传到 repair 分支；需由 supervisor 重启 HTTP MCP 才会加载源码。",
        }
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
        _run(["git", "worktree", "prune"], root, timeout=30)
