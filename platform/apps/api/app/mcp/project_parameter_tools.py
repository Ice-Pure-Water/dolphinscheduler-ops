"""Project parameter Base64 conversion and reference diagnostics.

Parameter values stay in process memory and are never returned, logged, or
stored in MCP job/audit rows. Outputs contain names, codes, hashes, and counts.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from hashlib import sha256
import json
import re
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictBool
from sqlalchemy import select

from app.database import SessionLocal
from app.ds.client import DSClientError, DolphinSchedulerClient
from app.ds.jobs import create_job, record_tool_call, request_digest, transition_job
from app.ds.pagination import collect
from app.models import AgentJob, now

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,119}")
_NUMERIC = re.compile(r"[1-9][0-9]{0,18}")


def _validate_names(values: list[str]) -> list[str]:
    if not 1 <= len(values) <= 10 or len(set(values)) != len(values):
        raise ToolError("请指定 1–10 个不重复的项目参数名。")
    if any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in values):
        raise ToolError("项目参数名仅支持大写字母、数字和下划线。")
    return values


def _project(value: str) -> str:
    if not isinstance(value, str) or not _NUMERIC.fullmatch(value) or int(value) >= 2**63:
        raise ToolError("project_code 必须是有效的正整数 ID。")
    return value


def _sha(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _encode(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _decode(value: str) -> str:
    try:
        raw = base64.b64decode(value, validate=True)
        if base64.b64encode(raw).decode("ascii") != value or not raw:
            raise ValueError
        return raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise ToolError("项目参数值不是带填充的标准 UTF-8 Base64。") from None


async def _read_parameters(ds: DolphinSchedulerClient, project: str) -> list[dict[str, Any]]:
    rows = await collect(lambda page: ds.list_project_parameters(project, page, 50),
                         key="code", page_size=50, max_pages=10)
    result = []
    names = set()
    for row in rows:
        raw_code = row.get("code")
        if type(raw_code) is int:
            code = raw_code
        elif isinstance(raw_code, str) and raw_code.isdecimal():
            code = int(raw_code)
        else:
            code = None
        name, value = row.get("paramName"), row.get("paramValue")
        if (code is None or code <= 0 or code >= 2**63
                or not isinstance(name, str) or not _NAME.fullmatch(name)
                or not isinstance(value, str) or not value
                or name in names or str(row.get("projectCode", project)) != project):
            raise ToolError("DS 返回的项目参数记录身份、名称或值无效。")
        names.add(name)
        result.append({"code": code, "name": name, "value": value})
    return result


def _plan(project: str, parameters: list[dict[str, Any]], names: list[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    by_name = {item["name"]: item for item in parameters}
    missing = [name for name in names if name not in by_name]
    if missing:
        raise ToolError("指定项目参数不存在：" + ",".join(missing))
    items = []
    bound = []
    for name in names:
        row = by_name[name]
        before, after = row["value"], _encode(row["value"])
        items.append({"name": name, "code": str(row["code"]),
                      "beforeSha256": _sha(before), "afterSha256": _sha(after),
                      "afterChars": len(after)})
        bound.append(dict(row, after=after))
    digest = request_digest(["project-parameter-base64-v1", project, items])
    return {"projectCode": project, "readOnly": True, "planDigest": digest, "items": items}, bound


async def _references(ds: DolphinSchedulerClient, project: str, names: list[str]) -> dict[str, Any]:
    workflows = await collect(lambda page: ds.list_workflow_definitions(project, page, 50),
                              key="code", page_size=50, max_pages=10)
    patterns = re.compile(r"\$(?:\{(" + "|".join(map(re.escape, names)) +
                         r")\}|(" + "|".join(map(re.escape, names)) + r"))(?![A-Za-z0-9_])")
    references = []
    for row in workflows:
        code = str(row["code"])
        detail = (await ds.get_workflow_definition(project, code)).get("data", {})
        root = detail.get("processDefinition") or {}
        tasks = detail.get("taskDefinitionList")
        if (str(root.get("code")) != code or str(root.get("projectCode")) != project
                or str(root.get("name")) != str(row.get("name")) or not isinstance(tasks, list)):
            raise ToolError("引用扫描遇到工作流身份或任务列表不完整。")
        def fields(value: Any, path: str = "") -> list[dict[str, Any]]:
            found = []
            if isinstance(value, str):
                matched = sorted({m.group(1) or m.group(2) for m in patterns.finditer(value)})
                if matched:
                    found.append({"names": matched, "field": path or "value", "characters": len(value)})
            elif isinstance(value, dict):
                for key, item in value.items():
                    found.extend(fields(item, f"{path}.{key}" if path else str(key)))
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    found.extend(fields(item, f"{path}[{index}]"))
            return found
        global_matches = fields(root.get("globalParams"))
        if global_matches:
            references.append({"definitionCode": code, "taskCode": None, "matches": global_matches})
        for task in tasks:
            if not isinstance(task, dict) or type(task.get("code")) not in (int, str):
                raise ToolError("引用扫描遇到无效任务记录。")
            raw = task.get("taskParams", {})
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raise ToolError("引用扫描遇到无法解析的任务参数。") from None
            matches = fields(raw)
            if matches:
                references.append({"definitionCode": code, "taskCode": str(task["code"]), "matches": matches})
    return {"projectCode": project, "names": names, "readOnly": True,
            "references": references, "scannedWorkflows": len(workflows), "complete": True,
            "scope": "当前可见工作流定义的参数正文；不扫描外部脚本、资源文件或历史版本"}


def _finish(job_id: str, ok: bool) -> None:
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        transition_job(session, job, status="succeeded" if ok else "reconcile_required",
                       stage="verified" if ok else "readback_required", expected_revision=job.revision)
        session.commit()


def _reconcile(job_id: str) -> None:
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        if job.status != "reconcile_required":
            transition_job(session, job, status="reconcile_required",
                           stage="readback_required", expected_revision=job.revision)
            session.commit()


async def _apply(ds: DolphinSchedulerClient, project: str, names: list[str],
                 expected_digest: str, key: str) -> dict[str, Any]:
    parameters = await _read_parameters(ds, project)
    plan, bound = _plan(project, parameters, names)
    if expected_digest != plan["planDigest"]:
        raise ToolError("确认摘要与当前项目参数预览不一致，请重新预览。")
    request = {"projectCode": project, "planDigest": expected_digest,
               "items": [{k: i[k] for k in ("name", "code", "beforeSha256", "afterSha256")}
                         for i in plan["items"]]}
    with SessionLocal() as session:
        job, created = create_job(session, kind="project_parameter_base64",
                                  idempotency_key=key, request=request,
                                  provider_id="mcp", project_code=project)
        if not created:
            if job.status == "succeeded":
                return {**plan, "readOnly": False, "preview": False, "verified": True,
                        "idempotentReplay": True}
            raise ToolError("该转换作业未完成或待核对，拒绝重复执行，请先回读项目参数。")
        transition_job(session, job, status="planning", stage="parameter_precheck",
                       expected_revision=job.revision)
        job_id = job.id
        session.commit()
    try:
        if await _read_parameters(ds, project) != parameters:
            raise ToolError("项目参数基线在写入前发生变化，已停止。")
    except Exception as exc:
        with SessionLocal() as session:
            job = session.get(AgentJob, job_id)
            transition_job(session, job, status="failed", stage="precheck",
                           expected_revision=job.revision)
            session.commit()
        if isinstance(exc, ToolError):
            raise
        raise ToolError("项目参数写入前读取未完成，未发写请求。") from None
    with SessionLocal() as session:
        job = session.get(AgentJob, job_id)
        transition_job(session, job, status="executing", stage="parameter_update",
                       expected_revision=job.revision)
        session.commit()
    for row in bound:
        code, name, after = str(row["code"]), row["name"], row["after"]
        try:
            await ds.update_project_parameter(project, code, name, after)
        except DSClientError as exc:
            try:
                current = {p["name"]: p for p in await _read_parameters(ds, project)}
                applied = current.get(name, {}).get("value") == after
            except Exception:
                applied = False
            with SessionLocal() as session:
                record_tool_call(session, job_id=job_id,
                                 tool_name="dolphinscheduler_apply_project_parameter_base64",
                                 operation_id="updateProjectParameter",
                                 request={"code": code, "name": name, "sha256": _sha(after)},
                                 outcome="verified" if applied else "reconcile_required",
                                 ds_object_id=code, error_code=exc.code)
                job = session.get(AgentJob, job_id)
                transition_job(session, job, status="reconcile_required",
                               stage="readback_required", expected_revision=job.revision)
                session.commit()
            raise ToolError("项目参数写入回执未确认，请回读参数核对；禁止自动重发。") from None
        with SessionLocal() as session:
            record_tool_call(session, job_id=job_id,
                             tool_name="dolphinscheduler_apply_project_parameter_base64",
                             operation_id="updateProjectParameter",
                             request={"code": code, "name": name, "sha256": _sha(after)},
                             outcome="verified", ds_object_id=code)
            session.commit()
    try:
        observed = {p["name"]: p for p in await _read_parameters(ds, project)}
        for row in bound:
            current = observed.get(row["name"])
            if not current or current["value"] != row["after"]:
                raise ToolError(f"项目参数 {row['name']} 写后回读与原值摘要不一致。")
            if _sha(row["value"]) != _sha(_decode(current["value"])):
                raise ToolError(f"项目参数 {row['name']} 写后回读校验失败。")
    except Exception:
        _reconcile(job_id)
        raise
    _finish(job_id, True)
    return {**plan, "readOnly": False, "preview": False, "verified": True,
            "idempotentReplay": False, "changed": [r["name"] for r in bound]}


def register(server: MCPServer, client: Callable[[], DolphinSchedulerClient],
             audit: Callable[[str, str], None]) -> None:
    @server.tool(annotations=_READ)
    async def dolphinscheduler_scan_project_parameter_references(
        project_code: str, parameter_names: list[str],
    ) -> dict[str, Any]:
        """只读扫描指定项目当前工作流定义中对指定项目参数的显式引用；只返回工作流/任务编码、字段路径和参数名。"""
        name = "dolphinscheduler_scan_project_parameter_references"
        try:
            project = _project(project_code)
            names = _validate_names(parameter_names)
            result = await _references(client(), project, names)
        except DSClientError as exc:
            audit(name, "error:" + exc.code)
            raise ToolError(f"DS 项目参数引用查询失败（{exc.code}）。") from None
        except ToolError:
            audit(name, "error:validation")
            raise
        except (KeyError, TypeError, ValueError):
            audit(name, "error:invalid_or_incomplete")
            raise ToolError("项目参数引用无法完整核实。") from None
        audit(name, "success")
        return result

    @server.tool(annotations=_READ)
    async def dolphinscheduler_preview_project_parameter_base64(
        project_code: str, parameter_names: list[str],
    ) -> dict[str, Any]:
        """只读生成将指定项目参数从原值一次性转为标准 Base64 的计划；只返回哈希和长度，不返回值。"""
        name = "dolphinscheduler_preview_project_parameter_base64"
        try:
            project = _project(project_code)
            names = _validate_names(parameter_names)
            plan, _ = _plan(project, await _read_parameters(client(), project), names)
        except DSClientError as exc:
            audit(name, "error:" + exc.code)
            raise ToolError(f"DS 项目参数读取失败（{exc.code}）。") from None
        except ToolError:
            audit(name, "error:validation")
            raise
        except (KeyError, TypeError, ValueError):
            audit(name, "error:invalid_or_incomplete")
            raise ToolError("项目参数读取未完整核实。") from None
        audit(name, "preview")
        return plan

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def dolphinscheduler_apply_project_parameter_base64(
        project_code: str, parameter_names: list[str], expected_digest: str,
        idempotency_key: str, confirm: StrictBool = False,
    ) -> dict[str, Any]:
        """把指定项目参数从原值转为标准 Base64；默认仅预览。确认需原样传入预览参数、planDigest、16–128 字符幂等键和 confirm=true。独立参数无依赖，切换前须让使用方支持解码。"""
        name = "dolphinscheduler_apply_project_parameter_base64"
        try:
            project = _project(project_code)
            names = _validate_names(parameter_names)
            if type(confirm) is not bool:
                raise ToolError("confirm 必须为布尔值。")
            if not confirm:
                if expected_digest or idempotency_key:
                    raise ToolError("预览不能同时提供确认摘要或幂等键。")
                plan, _ = _plan(project, await _read_parameters(client(), project), names)
                audit(name, "preview")
                return plan
            if (not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest)
                    or not isinstance(idempotency_key, str) or idempotency_key.strip() != idempotency_key
                    or not 16 <= len(idempotency_key) <= 128):
                raise ToolError("确认须提供有效 planDigest 和 16–128 字符幂等键。")
            result = await _apply(client(), project, names, expected_digest, idempotency_key)
        except DSClientError as exc:
            audit(name, "error:" + exc.code)
            raise ToolError(f"DS 项目参数更新失败（{exc.code}），请回读参数。") from None
        except ToolError:
            audit(name, "error:validation_or_readback")
            raise
        except (KeyError, TypeError, ValueError):
            audit(name, "error:invalid_or_incomplete")
            raise ToolError("项目参数更新未完整核实，请回读参数，禁止重发。") from None
        audit(name, "success_verified" if result.get("verified") else "preview")
        return result
