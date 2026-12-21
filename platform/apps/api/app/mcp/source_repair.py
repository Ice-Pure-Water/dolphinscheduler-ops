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
import time
from pathlib import Path
from typing import Any


DEFAULT_REPOSITORY = "Ice-Pure-Water/dolphinscheduler-ops"
DEFAULT_ALLOWED_PREFIXES = ("platform/apps/api/app/mcp/", "platform/apps/api/tests/")
_BRANCH_RE = re.compile(r"^repair/ds-mcp/[a-zA-Z0-9._/-]+$")


def _run(command: list[str], cwd: Path, *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False)


def _repo_root() -> Path:
    configured = os.getenv("DS_MCP_SOURCE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[5]


def _allowed_paths() -> tuple[str, ...]:
    raw = os.getenv("DS_MCP_SOURCE_ALLOWED_PREFIXES", "")
    values = tuple(item.strip().rstrip("/") + "/" for item in raw.split(",") if item.strip())
    return values or DEFAULT_ALLOWED_PREFIXES


def _assert_allowed(paths: list[str]) -> None:
    allowed = _allowed_paths()
    invalid = [item for item in paths if not any(item.startswith(prefix) for prefix in allowed)]
    if invalid:
        raise ValueError(f"修复补丁包含未允许的源码路径：{', '.join(invalid[:8])}")


def repair_and_upload(*, patch: str, branch: str, commit_message: str, run_tests: bool = True) -> dict[str, Any]:
    if not os.getenv("DS_MCP_SOURCE_REPAIR_ENABLED", "false").lower() == "true":
        raise PermissionError("源码自动修复上传未启用：设置 DS_MCP_SOURCE_REPAIR_ENABLED=true 后再执行")
    if not patch.strip():
        raise ValueError("patch 不能为空")
    if not _BRANCH_RE.fullmatch(branch):
        raise ValueError("branch 必须以 repair/ds-mcp/ 开头，禁止直接操作 main 或任意其他分支")
    if len(commit_message.strip()) < 8 or len(commit_message) > 200:
        raise ValueError("commit_message 长度必须在 8–200 字符之间")

    root = _repo_root()
    if not (root / ".git").exists():
        raise RuntimeError(f"源码仓库不存在：{root}")
    remote = _run(["git", "remote", "get-url", "origin"], root, timeout=20)
    if remote.returncode != 0:
        raise RuntimeError("无法读取源码仓库 origin")
    repository = os.getenv("DS_MCP_SOURCE_REPOSITORY", DEFAULT_REPOSITORY)
    if repository not in remote.stdout and repository not in remote.stderr:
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
        changed = _run(["git", "diff", "--name-only"], worktree, timeout=20)
        paths = [line.strip() for line in changed.stdout.splitlines() if line.strip()]
        _assert_allowed(paths)

        test_result: dict[str, Any] = {"ran": False, "passed": False, "command": None}
        if run_tests:
            command = ["uv", "run", "--project", "platform/apps/api", "pytest", "platform/apps/api/tests/test_ds_mcp.py", "-q"]
            tested = _run(command, worktree, timeout=600)
            test_result = {
                "ran": True,
                "passed": tested.returncode == 0,
                "command": " ".join(command),
                "output": (tested.stdout + tested.stderr)[-4000:],
            }
            if tested.returncode != 0:
                raise RuntimeError("MCP 回归测试未通过，已停止上传")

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
