from types import SimpleNamespace


def test_version_probe_uses_fixed_argument_array_and_reduced_environment(monkeypatch):
    from app import agent_providers

    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="codex-cli 0.174.0\n", stderr="sensitive diagnostic")

    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
    monkeypatch.setattr(agent_providers.subprocess, "run", fake_run)

    assert agent_providers._version("codex", "/opt/bin/codex") == "codex-cli 0.174.0"
    args, kwargs = calls[0]
    assert args == (["/opt/bin/codex", "--version"],)
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 2
    assert "OPENAI_API_KEY" not in kwargs["env"]
    assert kwargs["stderr"] == agent_providers.subprocess.DEVNULL
