"""Versioned and fail-closed DolphinScheduler task-type contracts."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any, Literal, get_args


# Shared with the deployment models and dispatch checks. A verified patch
# contract does not imply support for creating a workflow step of that type.

CreateTaskType = Literal['DEPENDENT', 'SWITCH', 'SHELL', 'SQL', 'SUB_PROCESS', 'PYTHON', 'SPARK']
UpdateTaskType = Literal['DEPENDENT', 'PYTHON', 'SHELL', 'SQL', 'SUB_PROCESS', 'SPARK', 'SWITCH']
VERIFIED_DS_VERSION = '3.2.0'
PATCH_FIELDS = {
    'PYTHON': frozenset({'rawScript', 'localParams'}),
    'SWITCH': frozenset({'remapTargets', 'switchResult'}),
    'DEPENDENT': frozenset({'dependence'}),
    'SHELL': frozenset({'rawScript', 'localParams', 'resourceList'}),
    'SQL': frozenset({'type', 'datasource', 'sqlType', 'sql', 'localParams', 'preStatements',
                      'postStatements', 'resourceList', 'displayRows'}),
    'SUB_PROCESS': frozenset({'processDefinitionCode', 'processDefinitionVersion', 'localParams',
                              'resourceList', 'runMode', 'varPool'}),
    'SPARK': frozenset({'mainArgs', 'driverMemory', 'driverCores', 'executorMemory', 'executorCores', 'numExecutors'}),
}
SINGLE_PATCH_FIELDS = {
    **PATCH_FIELDS,
    'SUB_PROCESS': frozenset({'processDefinitionCode', 'processDefinitionVersion'}),
    'SHELL': PATCH_FIELDS['SHELL'] - {'resourceList'},
}
_LIMITATIONS = {
    'SHELL': ['创建时使用 command，原地单节点更新不支持 resourceList。'],
    'SQL': ['SQL 文本不能为空，datasource 必须为正整数。'],
    'SUB_PROCESS': ['仅引用同项目其他工作流。固定版本须为当前 ONLINE 版本并核实完整历史。',
                    '更换已绑定版本的目标时须显式指定新版本。'],
    'SPARK': ['仅创建 JAVA、SCALA、PYTHON 文件型任务。已有节点仅更新 mainArgs 和计算资源参数。'],
    'PYTHON': ['创建时通过 task_params.rawScript 提交脚本，任务更新仅支持 rawScript 和 localParams。'],
    'SWITCH': ['按步骤 ID 创建分支，原地更新须覆盖全部直接下游或单独修复一个失效编号。禁止替换编码。'],
    'DEPENDENT': ['仅支持已上线工作流和明确的任务或全流程依赖，原地更新须完整替换 dependence。'],
}


def task_capability_matrix(ds_version: str = VERIFIED_DS_VERSION,
                           observed_types: list[str] | None = None) -> list[dict[str, Any]]:
    """Describe MCP step creation and update contracts, independent of account ACL."""
    kinds = set(PATCH_FIELDS) | {'PYTHON', 'HTTP', 'DATAX', 'CONDITIONS', 'DEPENDENT'}
    kinds.update(t for t in observed_types or [] if isinstance(t, str) and t.strip())
    rows = []
    for kind in sorted(kinds):
        verified = kind in PATCH_FIELDS and ds_version == VERIFIED_DS_VERSION
        rows.append({
            'taskType': kind, 'read': True,
            'create': verified and kind in get_args(CreateTaskType),
            'update': verified,
            'updateFields': sorted(PATCH_FIELDS[kind]) if verified else [],
            'singleUpdateFields': sorted(SINGLE_PATCH_FIELDS[kind]) if verified else [],
            'recreateTaskCode': verified and kind not in ('SWITCH', 'DEPENDENT'),
            'verifiedVersion': VERIFIED_DS_VERSION if verified else None,
            'limitations': ['更新要求工作流 OFFLINE。', *_LIMITATIONS[kind]] if verified
                           else ['当前版本未验证该任务类型的写入契约，仅可读取摘要。'],
        })
    return rows


class TaskTypeError(ValueError):
    pass


@dataclass(frozen=True)
class TaskTypeContract:
    ds_version: str
    task_type: str
    schema: dict[str, Any]
    verification: str = "unverified"
    read_enabled: bool = True
    write_enabled: bool = False
    test_enabled: bool = False
    writable_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskTypeView:
    task_type: str
    registration: str
    verification: str
    read_enabled: bool
    write_enabled: bool
    raw_digest: str
    raw_definition: dict[str, Any] = field(repr=False)


class TaskTypeRegistry:
    """Register only contracts tied to the exact DS version and plugin manifest."""

    def __init__(self, ds_version: str, contracts: list[TaskTypeContract] | None = None):
        self.ds_version = ds_version
        self._contracts: dict[str, TaskTypeContract] = {}
        for contract in contracts or []:
            self.register(contract)

    def register(self, contract: TaskTypeContract) -> None:
        if contract.ds_version != self.ds_version:
            raise TaskTypeError("任务类型契约版本与当前 DS 版本不匹配")
        if not contract.task_type or contract.task_type in self._contracts:
            raise TaskTypeError("任务类型名为空或重复")
        if contract.verification not in {"unverified", "verified"}:
            raise TaskTypeError("verification 状态无效")
        if contract.write_enabled and (contract.verification != "verified" or not contract.writable_paths):
            raise TaskTypeError("未验证或未声明字段白名单的任务类型不得启用写入")
        self._contracts[contract.task_type] = contract

    def writable_task_types(self) -> list[str]:
        """Return task types explicitly enabled for verified writes on this DS version."""
        return sorted(
            task_type for task_type, contract in self._contracts.items()
            if contract.write_enabled and contract.verification == "verified"
        )

    def inspect(self, raw_definition: dict[str, Any]) -> TaskTypeView:
        raw = deepcopy(raw_definition)
        task_type = str(raw.get("taskType", "UNKNOWN"))
        contract = self._contracts.get(task_type)
        canonical = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return TaskTypeView(
            task_type=task_type,
            registration="registered" if contract else "unknown",
            verification=contract.verification if contract else "unverified",
            read_enabled=contract.read_enabled if contract else True,
            write_enabled=bool(contract and contract.write_enabled and contract.verification == "verified"),
            raw_digest=sha256(canonical.encode("utf-8")).hexdigest(),
            raw_definition=raw,
        )

    def validate_write(self, task_type: str, task_params: dict[str, Any]) -> None:
        contract = self._contracts.get(task_type)
        if contract is None:
            raise TaskTypeError("未知任务类型保持只读，拒绝修改")
        if not contract.write_enabled or contract.verification != "verified":
            raise TaskTypeError("该 DS 版本的任务类型尚未通过写入验证")
        _validate_schema(task_params, contract.schema)

    def apply_patch(self, raw_definition: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        """Apply a top-level patch only when every changed field is explicitly allowed."""
        task_type = str(raw_definition.get("taskType", "UNKNOWN"))
        contract = self._contracts.get(task_type)
        if contract is None:
            raise TaskTypeError("未知任务类型保持只读，拒绝修改")
        if not contract.write_enabled or contract.verification != "verified":
            raise TaskTypeError("该 DS 版本的任务类型尚未通过写入验证")
        if not set(patch).issubset(set(contract.writable_paths)):
            raise TaskTypeError("变更字段不在该任务类型的白名单中")
        updated = deepcopy(raw_definition)
        updated.update(deepcopy(patch))
        params = updated.get("taskParams")
        if isinstance(params, str):
            try:
                parsed = json.loads(params)
            except ValueError as exc:
                raise TaskTypeError("taskParams 不是有效 JSON，拒绝重建") from exc
            self.validate_write(task_type, parsed)
            # 未显式修改 taskParams 时，保留 DS 返回的原始字符串编码。
            if "taskParams" not in patch:
                updated["taskParams"] = params
        elif isinstance(params, dict):
            self.validate_write(task_type, params)
        return updated


def _validate_schema(value: Any, schema: dict[str, Any], path: str = "taskParams") -> None:
    expected_type = schema.get("type")
    checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
    }
    if expected_type in checks and not checks[expected_type](value):
        raise TaskTypeError(f"{path} 应为 {expected_type}")
    if "enum" in schema and value not in schema["enum"]:
        raise TaskTypeError(f"{path} 的值不在枚举范围内")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        missing = [key for key in required if key not in value]
        if missing:
            raise TaskTypeError(f"{path} 缺少必需字段")
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise TaskTypeError(f"{path} 含未声明字段")
        for key, item in value.items():
            if key in properties:
                _validate_schema(item, properties[key], f"{path}.{key}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            _validate_schema(item, schema["items"], f"{path}[{index}]")
