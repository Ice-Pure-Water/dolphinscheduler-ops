import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import agent_chat


def test_pi_rpc_adapter_uses_fixed_arguments_isolated_workspace_and_allowlisted_environment(tmp_path, monkeypatch):
    provider = "pi"
    output = '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Pi reply"}]}}\n{"type":"agent_settled","aborted":false}\n'
    capture = tmp_path / "capture.json"
    executable = tmp_path / provider
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "record = {'args': sys.argv[1:], 'cwd': os.getcwd(), 'prompt': sys.stdin.readline(), "
        "'allowed': os.getenv('OPENAI_API_KEY'), 'blocked': os.getenv('SHOULD_NOT_PASS')}\n"
        f"with open({str(capture)!r}, 'w') as f: json.dump(record, f)\n"
        f"sys.stdout.write({output!r})\n"
    )
    executable.chmod(0o755)
    base_workspace = tmp_path / "workspace"
    monkeypatch.setenv("AGENT_CHAT_WORKSPACE", str(base_workspace))
    monkeypatch.setenv("AGENT_CLI_ENV_ALLOWLIST", "OPENAI_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-key")
    monkeypatch.setenv("SHOULD_NOT_PASS", "must-not-be-inherited")
    monkeypatch.setattr(agent_chat.shutil, "which", lambda _name: str(executable))
    messages = [agent_chat.ChatMessage(role="user", content="hello; do not run shell syntax")]

    result = asyncio.run(agent_chat.run_provider(provider, messages))

    assert result == "Pi reply"
    recorded = json.loads(capture.read_text())
    request = json.loads(recorded["prompt"])
    assert request["type"] == "prompt"
    assert request["message"].endswith("USER: hello; do not run shell syntax\nASSISTANT:")
    assert "hello; do not run shell syntax" not in " ".join(recorded["args"])
    assert recorded["allowed"] == "test-only-key"
    assert recorded["blocked"] is None
    assert str(recorded["cwd"]).startswith(str(base_workspace))
    assert not Path(recorded["cwd"]).exists()
    args = recorded["args"]
    assert {"--no-tools", "--no-mcp", "--no-skills", "--no-context-files", "--no-extensions", "--no-prompt-templates", "--no-themes", "--no-approve"}.issubset(args)


def test_unimplemented_cli_adapters_fail_closed():
    with pytest.raises(agent_chat.ProviderFailure) as error:
        asyncio.run(agent_chat.run_provider("codex", [agent_chat.ChatMessage(role="user", content="hello")]))
    assert error.value.code == "provider_unsupported"


def test_chat_endpoint_rejects_non_loopback_and_unapproved_origins(monkeypatch):
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"), headers={"origin": "http://127.0.0.1:5173"})
    with pytest.raises(HTTPException) as error:
        agent_chat._origin_allowed(request)
    assert error.value.status_code == 403

    request.client.host = "127.0.0.1"
    request.headers["origin"] = "https://untrusted.example"
    with pytest.raises(HTTPException) as error:
        agent_chat._origin_allowed(request)
    assert error.value.detail["code"] == "origin_rejected"


def test_chat_payload_is_bounded_and_requires_a_final_user_message():
    with pytest.raises(ValidationError):
        agent_chat.ChatRequest(provider_id="pi", messages=[{"role": "assistant", "content": "answer"}])
    with pytest.raises(ValidationError):
        agent_chat.ChatRequest(provider_id="pi", messages=[{"role": "user", "content": "x" * 12_001}])
