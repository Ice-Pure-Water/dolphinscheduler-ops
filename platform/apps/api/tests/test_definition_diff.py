import pytest

from app.ds.definition_diff import preview_definition_change
from app.ds.definition_diff import validate_definition_structure


def test_definition_preview_tracks_full_shape_without_exposing_task_parameters_or_secrets():
    current = {"projectCode": "12", "code": "44", "name": "workflow", "taskDefinitionList": [{
        "code": "101", "taskType": "SQL", "taskParams": "select password from accounts", "password": "SECRET_SENTINEL",
    }], "unknownField": {"kept": True}}
    proposed = {**current, "taskDefinitionList": [{**current["taskDefinitionList"][0], "taskParams": "select 1", "password": "other-secret"}], "unknownField": {"kept": False}}
    preview = preview_definition_change(current, proposed)
    assert preview.source == "dolphinscheduler" and preview.complete is True
    assert preview.baseline_digest != preview.proposed_digest
    assert len(preview.changes) == 3
    serialized = str(preview)
    assert "select password" not in serialized and "SECRET_SENTINEL" not in serialized and "other-secret" not in serialized
    assert any(change.path.endswith("/taskParams") and change.before["characters"] > 0 for change in preview.changes)
    assert any(change.path.endswith("/password") and change.before == {"redacted": True} for change in preview.changes)


def test_definition_preview_rejects_identity_change():
    with pytest.raises(ValueError, match="不一致"):
        preview_definition_change({"projectCode": "12", "code": "44"}, {"projectCode": "12", "code": "45"})


def test_definition_precheck_detects_cycle_and_preserves_unknown_task_types():
    definition = {
        "taskDefinitionList": [{"code": 1, "taskType": "CUSTOM"}, {"code": 2, "taskType": "SQL"}],
        "processTaskRelationList": [{"preTaskCode": 1, "postTaskCode": 2}, {"preTaskCode": 2, "postTaskCode": 1}],
    }
    assert "relation_cycle" in validate_definition_structure(definition)
    assert "CUSTOM" in {task["taskType"] for task in definition["taskDefinitionList"]}
