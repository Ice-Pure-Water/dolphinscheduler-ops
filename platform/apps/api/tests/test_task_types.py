import pytest

from app.ds.task_types import TaskTypeContract, TaskTypeError, TaskTypeRegistry


def test_unknown_task_type_keeps_private_original_payload_and_refuses_write():
    registry = TaskTypeRegistry("3.2.0")
    original = {"taskType": "CUSTOM_PLUGIN", "taskParams": "{\"password\":\"sentinel\"}", "pluginExtra": {"raw": [1, 2]}}
    view = registry.inspect(original)
    assert view.registration == "unknown" and view.write_enabled is False
    assert view.raw_definition == original
    assert view.raw_digest and "sentinel" not in repr(view)
    original["pluginExtra"]["raw"].append(3)
    assert view.raw_definition["pluginExtra"]["raw"] == [1, 2]
    with pytest.raises(TaskTypeError, match="只读"):
        registry.apply_patch(view.raw_definition, {"name": "changed"})


def test_contract_version_and_unverified_write_fail_closed():
    with pytest.raises(TaskTypeError, match="版本"):
        TaskTypeRegistry("3.2.0", [TaskTypeContract("3.3.0", "SHELL", {})])
    registry = TaskTypeRegistry("3.2.0", [TaskTypeContract("3.2.0", "SHELL", {"type": "object"})])
    with pytest.raises(TaskTypeError, match="尚未通过写入验证"):
        registry.validate_write("SHELL", {})
    with pytest.raises(TaskTypeError, match="不得启用写入"):
        TaskTypeRegistry("3.2.0", [TaskTypeContract("3.2.0", "SQL", {}, write_enabled=True)])


def test_writable_task_types_only_lists_enabled_verified_contracts():
    registry = TaskTypeRegistry("3.2.0", [
        TaskTypeContract("3.2.0", "SHELL", {"type": "object"}, verification="verified", write_enabled=True, writable_paths=("taskParams",)),
        TaskTypeContract("3.2.0", "SQL", {"type": "object"}),
        TaskTypeContract("3.2.0", "READONLY", {"type": "object"}, verification="verified", writable_paths=("taskParams",)),
    ])
    assert registry.writable_task_types() == ["SHELL"]


def test_verified_adapter_validates_schema_and_preserves_untouched_task_params():
    contract = TaskTypeContract(
        ds_version="3.2.0",
        task_type="EXAMPLE",
        schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False},
        verification="verified",
        write_enabled=True,
        writable_paths=("description",),
    )
    registry = TaskTypeRegistry("3.2.0", [contract])
    raw = {"taskType": "EXAMPLE", "taskParams": "{ \"query\": \"select 1\" }", "description": "before", "unknownField": {"kept": True}}
    changed = registry.apply_patch(raw, {"description": "after"})
    assert changed["taskParams"] == raw["taskParams"]
    assert changed["unknownField"] == raw["unknownField"]
    with pytest.raises(TaskTypeError, match="白名单"):
        registry.apply_patch(raw, {"taskParams": "{}"})
    with pytest.raises(TaskTypeError, match="缺少必需字段"):
        registry.validate_write("EXAMPLE", {})


def test_task_matrix_tracks_real_step_and_patch_contracts():
    from app.ds.deployment import Step, TaskParamsUpdate
    from app.ds.task_types import task_capability_matrix

    rows = {r['taskType']: r for r in task_capability_matrix(observed_types=['CUSTOM_PLUGIN', 'SQL'])}
    assert {k for k, row in rows.items() if row['create']} == set(Step.model_json_schema()['properties']['task_type']['enum'])
    assert {k for k, row in rows.items() if row['update']} == set(TaskParamsUpdate.model_json_schema()['properties']['task_type']['enum'])
    assert set(rows['SPARK']['updateFields']) == {'mainArgs', 'driverCores', 'driverMemory', 'executorCores', 'executorMemory', 'numExecutors'} and rows['SPARK']['create']
    assert rows['SWITCH']['updateFields'] == ['remapTargets', 'switchResult'] and not rows['SWITCH']['recreateTaskCode']
    assert rows['SQL']['verifiedVersion'] == '3.2.0' and 'sql' in rows['SQL']['updateFields']
    assert rows['SUB_PROCESS']['singleUpdateFields'] == ['processDefinitionCode', 'processDefinitionVersion']
    assert 'resourceList' in rows['SHELL']['updateFields'] and 'resourceList' not in rows['SHELL']['singleUpdateFields']
    assert all(row['limitations'] and row['read'] for row in rows.values())
    for row in [rows['CUSTOM_PLUGIN'], rows['HTTP'], *task_capability_matrix('3.3.0')]:
        assert not row['create'] and not row['update'] and not row['recreateTaskCode']
        assert not row['updateFields'] and not row['singleUpdateFields'] and row['verifiedVersion'] is None
