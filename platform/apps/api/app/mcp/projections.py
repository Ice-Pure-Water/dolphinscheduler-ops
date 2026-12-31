"""Validate DS responses and project only the reviewed fields into MCP results."""
from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from app.ds.pagination import metadata as _page_metadata
from app.ds.sql_params import sql_summary
from app.mcp.responses import (
    WorkflowSummary, ProjectPage, DataSourcePage, WorkflowDefinitionPage, WorkflowInstancePage,
    InstanceTasksResponse, SchedulePage, TaskLogSummary, DefinitionVersionPage,
)


def _require_numeric_id(value: str, name: str, max_value: int = 2**63 - 1) -> None:
    if not value.isdecimal() or int(value) < 1 or int(value) > max_value:
        raise ToolError(f"{name} 必须是目标 DS OpenAPI 范围内的正整数 ID。")


def _data(payload: Any) -> Any:
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def _config_digest(task: dict) -> str | None:
    params = task.get("taskParams")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            return None
    if not isinstance(params, dict):
        return None
    fields = ("name", "taskType", "description", "workerGroup", "environmentCode",
              "failRetryTimes", "failRetryInterval", "timeoutFlag", "timeoutNotifyStrategy",
              "timeout", "delayTime", "isCache", "flag", "taskPriority", "taskGroupId",
              "taskGroupPriority", "cpuQuota", "memoryMax", "taskExecuteType")
    config = {k: task.get(k) for k in fields}
    config["taskParams"] = params
    config["resourceIds"] = task.get("resourceIds") or ""
    return sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _definition_summary(payload: Any, project_code: str, definition_code: str) -> WorkflowSummary:
    data = _data(payload)
    root = data.get("processDefinition", data) if isinstance(data, dict) else {}
    if not isinstance(root, dict):
        raise ToolError("DS 工作流定义响应结构无法识别。")
    if str(root.get("code", "")) != definition_code or str(root.get("projectCode", project_code)) != project_code:
        raise ToolError("DS 返回的工作流身份与请求不匹配。")
    task_rows = data.get("taskDefinitionList", data.get("tasks", root.get("taskDefinitionList", []))) if isinstance(data, dict) else []
    relation_rows = data.get("processTaskRelationList", data.get("relations", root.get("processTaskRelationList", []))) if isinstance(data, dict) else []
    if task_rows is None:
        task_rows = []
    if relation_rows is None:
        relation_rows = []
    if not isinstance(task_rows, list) or not isinstance(relation_rows, list):
        raise ToolError("DS 工作流任务或依赖列表结构无法识别。")
    tasks = []
    task_codes: set[str] = set()
    for item in task_rows:
        if not isinstance(item, dict):
            raise ToolError("DS 工作流任务列表含无法识别记录。")
        if str(item.get("projectCode", project_code)) != project_code:
            raise ToolError("任务所属项目不一致。")
        raw_code = item.get("code")
        code = _catalog_code(raw_code, "工作流任务")
        if code in task_codes:
            raise ToolError("DS 工作流任务列表含重复任务编码。")
        task_codes.add(code)
        task_type = item.get("taskType")
        if not isinstance(task_type, str) or not task_type.strip():
            raise ToolError("DS 工作流任务缺少任务类型。")
        summary = {key: item[key] for key in ("code", "name", "version", "taskType") if key in item}
        if task_type == "SHELL":
            params = item.get("taskParams")
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except ValueError:
                    params = None
            if isinstance(params, dict) and isinstance(params.get("rawScript"), str):
                summary["shellSha256"] = sha256(params["rawScript"].strip().encode()).hexdigest()
        summary["configSha256"] = _config_digest(item)
        if task_type == "SQL":
            summary.update(sql_summary(item.get("taskParams")))
        if task_type == "SWITCH":
            try:
                params = item.get("taskParams") or {}
                if isinstance(params, str):
                    params = json.loads(params)
                switch = params.get("switchResult") or {}
                if isinstance(switch, str):
                    switch = json.loads(switch)
                targets = []
                branches = switch.get("dependTaskList", [])
                if not isinstance(branches, list):
                    raise ToolError("SWITCH 分支列表结构无效。")
                for branch in [switch, *branches]:
                    target = branch.get("nextNode", [])
                    targets.extend(str(v) for v in (target if isinstance(target, list) else [target])
                                   if str(v).isdecimal())
                summary["switchTargets"] = targets
            except (ValueError, AttributeError, TypeError):
                raise ToolError("SWITCH 分支配置无法解析。") from None
        tasks.append(summary)
    relations = []
    edges: set[tuple[str, str]] = set()
    for item in relation_rows:
        if not isinstance(item, dict):
            raise ToolError("DS 工作流依赖列表含无法识别记录。")
        source, target = item.get("preTaskCode"), item.get("postTaskCode")
        if source is None or target is None:
            raise ToolError("DS 工作流依赖缺少端点。")
        source_text, target_text = str(source), str(target)
        if not source_text.isdecimal() or not target_text.isdecimal():
            raise ToolError("DS 工作流依赖端点编码无效。")
        edge = (source_text, target_text)
        if edge in edges:
            raise ToolError("DS 工作流依赖列表含重复边。")
        if target_text not in task_codes or (source_text != "0" and source_text not in task_codes):
            raise ToolError("DS 工作流依赖引用了未知任务。")
        edges.add(edge)
        relations.append({key: item[key] for key in ("preTaskCode", "postTaskCode", "name") if key in item})
    return WorkflowSummary.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definition": {key: root[key] for key in ("id", "code", "name", "version", "releaseState", "description") if key in root},
        "tasks": tasks,
        "relations": relations,
        "parametersIncluded": False,
    })


def _page_data(payload: Any, candidate_keys: tuple[str, ...], error_label: str) -> tuple[dict, list]:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = next((page[key] for key in candidate_keys if key in page), None)
    if not isinstance(rows, list):
        raise ToolError(f"DS {error_label}响应结构无法识别。")
    return page, rows


def _catalog_code(value: Any, label: str) -> str:
    if value is None or isinstance(value, bool):
        raise ToolError(f"DS {label}记录缺少有效编码，已拒绝返回。")
    code = str(value)
    if not code.isdecimal() or int(code) < 1:
        raise ToolError(f"DS {label}记录编码无效，已拒绝返回。")
    return code


def _project_page(payload: Any, page_no: int, page_size: int) -> ProjectPage:
    page, rows = _page_data(payload, ("totalList", "list", "projects"), "项目列表")
    items = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 项目列表含无法识别记录，已拒绝返回。")
        raw_code = row.get("code")
        if raw_code is None:
            raw_code = row.get("projectCode")
        code = _catalog_code(raw_code, "项目列表")
        if code in seen:
            raise ToolError("DS 项目列表含重复项目编码，已拒绝返回。")
        seen.add(code)
        item = {"projectCode": code}
        name = row.get("name")
        if isinstance(name, str):
            item["name"] = name
        status = row.get("status", row.get("flag"))
        if isinstance(status, (str, int, bool)):
            item["status"] = status
        items.append(item)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return ProjectPage.model_validate({"pageNo": page_no, "pageSize": page_size, "total": total, "items": items, "complete": complete, "hasMore": has_more})


_DS_32_DATA_SOURCE_TYPES = {
    0: "MYSQL", 1: "POSTGRESQL", 2: "HIVE", 3: "SPARK", 4: "CLICKHOUSE",
    5: "ORACLE", 6: "SQLSERVER", 7: "DB2", 8: "PRESTO", 9: "H2",
    10: "REDSHIFT", 11: "ATHENA", 12: "TRINO", 13: "STARROCKS", 14: "AZURESQL",
    15: "DAMENG", 16: "OCEANBASE", 17: "SSH", 18: "KYUUBI", 19: "DATABEND",
    20: "SNOWFLAKE", 21: "VERTICA", 22: "HANA", 23: "DORIS",
}


def _data_source_page(payload: Any, page_no: int, page_size: int) -> DataSourcePage:
    page, rows = _page_data(payload, ("totalList", "list", "dataSourceList"), "数据源中心列表")
    items = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 数据源中心列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if type(raw_id) is not int or raw_id < 1:
            raise ToolError("DS 数据源中心列表含无效 ID，已拒绝返回。")
        if raw_id in seen:
            raise ToolError("DS 数据源中心列表含重复 ID，已拒绝返回。")
        seen.add(raw_id)
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError("DS 数据源中心列表含缺失名称，已拒绝返回。")
        raw_type = row.get("type")
        if type(raw_type) is int:
            type_name = _DS_32_DATA_SOURCE_TYPES.get(raw_type)
        elif isinstance(raw_type, str) and raw_type.strip():
            type_name = raw_type.strip().upper()
        else:
            type_name = None
        if not type_name:
            raise ToolError("DS 数据源中心列表含未识别类型，已拒绝返回。")
        # connectionParams, note, userName and all other fields are intentionally omitted.
        items.append({"id": raw_id, "name": name, "type": type_name})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return DataSourcePage.model_validate({
        "pageNo": page_no, "pageSize": page_size, "total": total,
        "items": items, "complete": complete, "hasMore": has_more,
    })


def _workflow_definition_page(payload: Any, project_code: str, page_no: int, page_size: int) -> WorkflowDefinitionPage:
    page, rows = _page_data(payload, ("totalList", "list", "processDefinitionList"), "工作流定义列表")
    items = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 工作流定义列表含无法识别记录，已拒绝返回。")
        code = _catalog_code(row.get("code"), "工作流定义列表")
        if code in seen:
            raise ToolError("DS 工作流定义列表含重复编码，已拒绝返回。")
        seen.add(code)
        actual_project = row.get("projectCode")
        if actual_project is not None and str(actual_project) != project_code:
            raise ToolError("DS 工作流定义列表含跨项目记录，已拒绝混合返回。")
        item = {"code": row["code"]}
        name = row.get("name")
        if isinstance(name, str):
            item["name"] = name
        version = row.get("version")
        if type(version) is int or isinstance(version, str):
            item["version"] = version
        release_state = row.get("releaseState")
        if isinstance(release_state, str):
            item["releaseState"] = release_state
        items.append(item)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return WorkflowDefinitionPage.model_validate({"projectCode": project_code, "pageNo": page_no, "pageSize": page_size, "total": total, "items": items, "complete": complete, "hasMore": has_more})


def _instance_page(payload: Any, project_code: str, definition_code: str, page_no: int, page_size: int) -> WorkflowInstancePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("processInstanceList")))
    if not isinstance(rows, list):
        raise ToolError("DS 实例列表响应结构无法识别。")
    safe_rows = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 实例列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 实例列表含无效实例 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 实例列表含重复实例 ID，已拒绝返回。")
        seen.add(identity)
        if str(row.get("processDefinitionCode", "")) != definition_code:
            raise ToolError("DS 实例列表含身份不符或缺少工作流标识的记录，已拒绝混合返回。")
        actual_project = row.get("projectCode")
        if actual_project is not None and str(actual_project) != project_code:
            raise ToolError("DS 实例列表含跨项目记录，已拒绝混合返回。")
        safe_rows.append({key: row[key] for key in (
            "id", "name", "processDefinitionCode", "processDefinitionVersion", "state", "runTimes", "startTime", "endTime", "scheduleTime", "commandType", "host"
        ) if key in row})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return WorkflowInstancePage.model_validate({
        "source": "dolphinscheduler",
        "projectCode": project_code,
        "definitionCode": definition_code,
        "pageNo": page_no,
        "pageSize": page_size,
        "total": total,
        "items": safe_rows,
        "complete": complete,
        "hasMore": has_more,
    })


def _validated_task_rows(payload: Any, *, require_id: bool = True, instance_id: str | None = None) -> list[dict[str, Any]]:
    data = _data(payload)
    rows = data if isinstance(data, list) else data.get("taskList", data.get("taskInstanceList", data.get("totalList"))) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ToolError("DS 任务实例响应结构无法识别。")
    if isinstance(data, dict) and "total" in data and data["total"] != len(rows):
        raise ToolError("DS 任务实例列表不完整。")
    result = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 任务实例响应含无法识别记录，已拒绝返回。")
        if instance_id and str(row.get("processInstanceId", instance_id)) != instance_id:
            raise ToolError("DS 任务实例归属不匹配。")
        if not require_id and "taskInstanceId" not in row and "id" not in row:
            result.append(row)
            continue
        raw_id = row.get("taskInstanceId", row.get("id"))
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 任务实例响应含无效任务实例 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 任务实例响应含重复任务实例 ID，已拒绝返回。")
        seen.add(identity)
        result.append(row)
    return result


def _task_instance_summaries(payload: Any, project_code: str, definition_code: str, instance_id: str) -> InstanceTasksResponse:
    rows = _validated_task_rows(payload, instance_id=instance_id)
    tasks = []
    for row in rows:
        item = {key: row[key] for key in (
            "id", "name", "taskCode", "state", "startTime", "endTime", "retryTimes", "host", "workerGroup"
        ) if key in row}
        if "id" not in item:
            item["id"] = row.get("taskInstanceId")
        tasks.append(item)
    return InstanceTasksResponse.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "definitionCode": definition_code, "instanceId": instance_id, "tasks": tasks})


def _schedule_page(payload: Any, project_code: str, process_definition_id: str, page_no: int, page_size: int, definition_code: str | None = None) -> SchedulePage:
    data = _data(payload)
    page = data if isinstance(data, dict) else {}
    rows = page.get("totalList", page.get("list", page.get("schedules")))
    if not isinstance(rows, list):
        raise ToolError("DS 定时列表响应结构无法识别。")
    allowed = ("id", "processDefinitionId", "processDefinitionCode", "processDefinitionName", "crontab", "timezoneId", "releaseState", "startTime", "endTime", "warningType", "workerGroup", "tenantCode")
    safe_rows = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 定时列表含无法识别记录，已拒绝返回。")
        raw_id = row.get("id")
        if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).isdecimal() or int(str(raw_id)) < 1:
            raise ToolError("DS 定时列表含无效调度 ID，已拒绝返回。")
        identity = str(raw_id)
        if identity in seen:
            raise ToolError("DS 定时列表含重复调度 ID，已拒绝返回。")
        seen.add(identity)
        definition_id = row.get("processDefinitionId")
        if definition_id is not None and str(definition_id) != process_definition_id:
            raise ToolError("DS 定时列表含身份不符的流程定义 ID，已拒绝返回。")
        if definition_code is not None and str(row.get("processDefinitionCode")) != definition_code:
            raise ToolError("DS 定时列表含身份不符的工作流编码，已拒绝返回。")
        safe_rows.append({key: row[key] for key in allowed if key in row})
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return SchedulePage.model_validate({"source": "dolphinscheduler", "projectCode": project_code, "pageNo": page_no, "pageSize": page_size, "total": total, "items": safe_rows, "complete": complete, "hasMore": has_more})


_SECRET_VALUE = re.compile(r"(?i)(password|passwd|passw(?:or)?d|pwd|token|access[_-]?key|api[_-]?key|secret|credential|authorization)(\s*[=:]\s*)([^\s,;]+)")
_URI_CREDENTIALS = re.compile(r"(://)[^/@\s]+:[^/@\s]+@")
_QUOTED_SECRET = re.compile(r"(?i)([\"']?(?:passw(?:or)?d|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|credential|authorization)[\"']?\s*[:=]\s*)([\"'])([^\"']*)(\2)")
_QUERY_SECRET = re.compile(r"(?i)([?&](?:token|access_token|api_key|password|passwd|secret)=)[^&\s]+")
_AUTH_SCHEME = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_COOKIE_LINE = re.compile(r"(?i)(\b(?:set-cookie|cookie)\s*:\s*).+")
_PROVIDER_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})\b")


def _log_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "data", "log", "content", "text"):
            if key in value:
                found = _log_text(value[key])
                if found:
                    return found
        return "\n".join(filter(None, (_log_text(item) for item in value.values())))
    if isinstance(value, list):
        return "\n".join(filter(None, (_log_text(item) for item in value)))
    return ""


def _safe_log_excerpt(payload: Any, task_instance_id: str, skip_line_num: int, limit: int) -> TaskLogSummary:
    text = _log_text(_data(payload))
    lines = text.splitlines()
    scrubbed = []
    in_private_key = False
    for line in lines[:limit]:
        if "-----BEGIN" in line and "PRIVATE KEY-----" in line:
            in_private_key = True
            scrubbed.append("[REDACTED PRIVATE KEY]")
            continue
        if in_private_key:
            if "-----END" in line and "PRIVATE KEY-----" in line:
                in_private_key = False
            scrubbed.append("[REDACTED PRIVATE KEY]")
            continue
        line = _URI_CREDENTIALS.sub(r"\1[REDACTED]@", line)
        line = _PROVIDER_TOKEN.sub("[REDACTED]", line)
        line = _AUTH_SCHEME.sub(r"\1 [REDACTED]", line)
        line = _COOKIE_LINE.sub(r"\1[REDACTED]", line)
        line = _QUOTED_SECRET.sub(r"\1\2[REDACTED]\4", line)
        line = _SECRET_VALUE.sub(r"\1\2[REDACTED]", line)
        line = _QUERY_SECRET.sub(r"\1[REDACTED]", line)
        scrubbed.append(line[:500])
    # Never advance past a line that did not fit in the response.
    remaining = 10000
    emitted = []
    for line in scrubbed:
        cost = len(line) + bool(emitted)
        if cost > remaining:
            break
        remaining -= cost
        emitted.append(line)
    return TaskLogSummary(taskInstanceId=task_instance_id, skipLineNum=skip_line_num, limit=limit,
                          nextSkipLineNum=skip_line_num + len(emitted),
                          complete=len(emitted) == len(lines) < limit,
                          trust="untrusted_external_text", excerpt="\n".join(emitted))


def _version_page(payload: Any, project_code: str, page_no: int, page_size: int,
                  definition_code: str | None = None, task_code: str | None = None) -> DefinitionVersionPage:
    page, rows = _page_data(payload, ("totalList", "list", "versions"), "版本列表")
    items = []
    seen: set[int] = set()
    expected_code = definition_code or task_code
    for row in rows:
        if not isinstance(row, dict):
            raise ToolError("DS 版本列表含无法识别记录。")
        raw = row.get("version")
        if isinstance(raw, bool) or not str(raw).isdecimal() or int(str(raw)) < 1:
            raise ToolError("DS 版本列表含无效版本号。")
        version = int(str(raw))
        if version in seen:
            raise ToolError("DS 版本列表含重复版本号。")
        seen.add(version)
        code = row.get("code")
        if (code is None or isinstance(code, bool) or not str(code).isdecimal()
                or (expected_code is not None and str(code) != str(expected_code))):
            raise ToolError("DS 版本列表对象编码不匹配。")
        items.append({key: row[key] for key in ("version", "code", "name", "releaseState", "createTime", "updateTime") if key in row})
        if task_code:
            items[-1]["configSha256"] = _config_digest(row)
    total, complete, has_more = _page_metadata(page, page_no, page_size, len(rows))
    return DefinitionVersionPage(source="dolphinscheduler", projectCode=project_code,
                                 definitionCode=definition_code, taskCode=task_code,
                                 pageNo=page_no, pageSize=page_size, total=total,
                                 items=items, complete=complete, hasMore=has_more)
