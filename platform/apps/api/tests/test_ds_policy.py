from app.ds.policy import PolicyService, PolicySettings


def _settings(**overrides):
    values = {
        "write_enabled": True,
        "allowed_projects": frozenset({"12"}),
        "allowed_workflows": frozenset({"44"}),
        "allowed_actions": frozenset({"workflow.start", "definition.update"}),
        "production_projects": frozenset(),
        "approval_required": True,
    }
    values.update(overrides)
    return PolicySettings(**values)


def _evaluate(service, **overrides):
    values = {
        "action": "workflow.start", "project_code": "12", "workflow_code": "44",
        "operation_id": "startProcessInstance", "operation_reviewed": True,
        "baseline_present": True, "no_active_instances": True,
        "idempotency_key": "0123456789abcdef", "approval_id": None,
        "approval_change_digest": None, "proposed_change_digest": "diff-a",
    }
    values.update(overrides)
    return service.evaluate(**values)


def test_policy_is_default_deny_and_checks_operation_scope_and_action():
    service = PolicyService(_settings(write_enabled=False))
    assert _evaluate(service).outcome == "denied"
    service = PolicyService(_settings())
    assert "operation" in _evaluate(service, operation_reviewed=False).reason
    assert "项目" in _evaluate(service, project_code="99").reason
    assert "工作流" in _evaluate(service, workflow_code="88").reason
    assert "allowlist" in _evaluate(service, action="resource.delete").reason
    assert "幂等键" in _evaluate(service, idempotency_key=None).reason


def test_policy_requires_exact_change_approval_and_blocks_disallowed_actions():
    service = PolicyService(_settings())
    decision = _evaluate(service)
    assert decision.outcome == "approval_required" and decision.requires_approval
    approved = _evaluate(service, approval_id="approval-1", approval_change_digest="diff-a")
    assert approved.outcome == "allowed" and approved.risk == "high"
    assert _evaluate(service, approval_id="approval-1", approval_change_digest="old-diff").outcome == "approval_required"
    assert _evaluate(service, action="task.force_success", approval_id="approval-1", approval_change_digest="diff-a").outcome == "denied"
    assert _evaluate(service, baseline_present=False).outcome == "denied"
    assert _evaluate(service, no_active_instances=False, action="definition.update").outcome == "denied"
    assert "额度" in _evaluate(service, recent_action_count=20).reason
    assert "冷却" in _evaluate(service, cooldown_elapsed=False).reason
    assert _evaluate(service, action="unclassified", approval_id="approval-1").outcome == "denied"


def test_project_create_is_default_deny_and_requires_allowlist_and_confirmation():
    service = PolicyService(_settings(
        allowed_actions=frozenset({'project.create'}),
        allowed_project_create_names=frozenset({'研发项目'}),
        project_create_contract_reviewed=True,
        approval_required=True,
    ))
    assert service.evaluate_project_create(name='研发项目', operation_id='createProject', confirmation='wrong').outcome == 'denied'
    assert service.evaluate_project_create(name='其他项目', operation_id='createProject', confirmation='CREATE PROJECT: 其他项目').outcome == 'denied'
    assert service.evaluate_project_create(name='研发项目', operation_id='unreviewed', confirmation='CREATE PROJECT: 研发项目').outcome == 'denied'
    decision = service.evaluate_project_create(
        name='研发项目', operation_id='createProject', confirmation='CREATE PROJECT: 研发项目',
    )
    assert decision.outcome == 'allowed' and decision.risk == 'high'


def test_resource_policy_requires_exact_prefix_action_and_bound_approval():
    service = PolicyService(_settings(
        allowed_actions=frozenset({"resource.write", "resource.delete"}),
        allowed_resource_prefixes=frozenset({"/root/project/"}),
        approval_required=True,
    ))
    kwargs = dict(action="resource.write", project_code="12", full_name="/root/project/a.sql",
                  operation_id="onlineCreateResource", baseline_present=True,
                  idempotency_key="0123456789abcdef")
    assert service.evaluate_resource(**kwargs).outcome == "approval_required"
    assert service.evaluate_resource(**kwargs, approval_id="a", proposed_change_digest="new",
                                     approval_change_digest="old").outcome == "approval_required"
    assert service.evaluate_resource(**kwargs, approval_id="a", proposed_change_digest="new",
                                     approval_change_digest="new").outcome == "allowed"
    assert service.evaluate_resource(**{**kwargs, "full_name": "/root/project-old/a.sql"}).outcome == "denied"
    assert service.evaluate_resource(**{**kwargs, "action": "raw_http"}).outcome == "denied"


def test_resource_policy_accepts_hdfs_uri_prefix_but_rejects_prefix_sibling():
    service = PolicyService(_settings(
        allowed_actions=frozenset({"resource.write"}),
        allowed_resource_prefixes=frozenset({"hdfs://zgg-prod/dolphinscheduler/root/resources/Legal/"}),
        approval_required=True,
    ))
    kwargs = dict(action="resource.write", project_code="12",
                  operation_id="onlineCreateResource", baseline_present=True,
                  idempotency_key="0123456789abcdef", approval_id="a",
                  proposed_change_digest="new", approval_change_digest="new")
    base = "hdfs://zgg-prod/dolphinscheduler/root/resources"
    assert service.evaluate_resource(**kwargs, full_name=base + "/Legal/a.sql").outcome == "allowed"
    assert service.evaluate_resource(**kwargs, full_name=base + "/Legaltask/a.sql").outcome == "denied"
    assert service.evaluate_resource(**kwargs, full_name="hdfs://zgg-prod/dolphinscheduler/root/resources/Legal").outcome == "denied"


def test_production_requires_approval_even_if_global_approval_disabled():
    service = PolicyService(_settings(approval_required=False, production_projects=frozenset({"12"})))
    decision = _evaluate(service)
    assert decision.outcome == "approval_required"
