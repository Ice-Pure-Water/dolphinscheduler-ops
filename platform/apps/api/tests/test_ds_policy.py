from app.ds.policy import PolicySettings
from app.mcp.ds_context import RequestDsConfig, reset_request_ds_config, set_request_ds_config


def test_resource_path_prefix_is_a_strict_child_path_boundary():
    settings = PolicySettings(allowed_resource_prefixes=frozenset({"/root/project"}))
    assert settings.allowed_resource_prefixes == frozenset({"/root/project"})
    assert not any("/root/project-old/a.sql".startswith(prefix.rstrip("/") + "/")
                   for prefix in settings.allowed_resource_prefixes)
    assert any("/root/project/a.sql".startswith(prefix.rstrip("/") + "/")
               for prefix in settings.allowed_resource_prefixes)


def test_resource_delete_requires_explicit_complete_reference_scan_confirmation():
    assert PolicySettings().resource_delete_global_scan_confirmed is False
    assert PolicySettings(resource_delete_global_scan_confirmed=True).resource_delete_global_scan_confirmed is True


def test_empty_request_prefix_overrides_environment_and_selects_ds_acl_global_scope(monkeypatch):
    monkeypatch.setenv("DS_ALLOWED_RESOURCE_PREFIXES", "/restricted/root")
    token = set_request_ds_config(RequestDsConfig(allowed_resource_prefixes=frozenset()))
    try:
        settings = PolicySettings.from_environment()
    finally:
        reset_request_ds_config(token)
    assert settings.allowed_resource_prefixes == frozenset()
