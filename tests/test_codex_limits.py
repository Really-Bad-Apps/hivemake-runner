"""The limits of unattended Codex runs, checked without a real adapter or sandbox."""

import asyncio
import json
import os
import time
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
from test_codex_binary import reports, write_codex
from test_runner import finished

from runner import codex_limits
from runner.codex_failure import CodexFailure
from runner.config import Config
from runner.manager import Manager

CONTAINED = {"command": "no", "ticket_tool": "yes"}
OPEN = {"command": "yes", "ticket_tool": "yes"}


async def dispatch(manager: Manager, prompt: str = "codex_env") -> dict:
    run = await manager.dispatch(str(uuid4()), "demo", prompt)
    return await finished(manager, run["id"])


def seen_by_adapter(run: dict) -> dict:
    assert run["status"] == "completed", run
    return json.loads(run["response"].split(": ", 1)[1])


async def refused_run(manager: Manager, code: str) -> str:
    """The run ends before its prompt reaches the adapter, which would answer it."""
    run = await dispatch(manager)
    assert (run["status"], run["error"], run["response"]) == ("failed", code, ""), run
    return run["error_detail"]


async def test_unattended_codex_refuses_everything_but_tool_calls(
    manager: Manager, config: Config
) -> None:
    seen = seen_by_adapter(await dispatch(manager))
    assert {name: seen[name] for name in CONTAINED} == CONTAINED
    assert seen["CODEX_PATH"] == str(config.state_dir / "codex-launcher")
    assert seen["INITIAL_AGENT_MODE"].startswith("permission-profile:hivemake-")
    assert seen["title"] == "HiveMake run for demo"
    settings = json.loads(seen["CODEX_CONFIG"])
    assert settings["approval_policy"] == codex_limits.APPROVAL_POLICY
    assert settings["approvals_reviewer"] == "auto_review"
    again = seen_by_adapter(await dispatch(manager))
    assert again["INITIAL_AGENT_MODE"] != seen["INITIAL_AGENT_MODE"]


async def test_interactive_codex_is_unchanged(manager: Manager) -> None:
    session = manager.new_session("demo")
    run = manager.submit(session["id"], "codex_env")
    seen = seen_by_adapter(await finished(manager, run["id"]))
    assert {name: seen[name] for name in OPEN} == OPEN
    assert seen["INITIAL_AGENT_MODE"] == "agent"
    assert seen["title"] is None and seen["HIVEMAKE_CODEX_PROFILE"] is None


async def test_unattended_claude_is_unchanged(manager: Manager, config: Config) -> None:
    (config.roots[0] / "agent.yaml").write_text("version: 1\nid: demo\nharness: claude\n")
    manager.refresh()
    seen = seen_by_adapter(await dispatch(manager))
    assert {name: seen[name] for name in OPEN} == OPEN
    assert seen["INITIAL_AGENT_MODE"] is None and seen["title"] is None
    assert not (config.state_dir / "codex-launcher").exists()


async def test_adapter_that_ignores_the_profile_gets_no_prompt(
    manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_AGENT_MODE", "agent")
    detail = await refused_run(manager, "codex_sandbox_unavailable")
    assert "did not apply" in detail


async def test_adapter_that_cannot_name_the_session_gets_no_prompt(
    manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_AGENT_NO_TITLE", "1")
    detail = await refused_run(manager, "codex_sandbox_unavailable")
    assert "could not be named" in detail


@pytest.mark.parametrize("version", ["0.178.9", "0.179.0-alpha.3"])
async def test_older_codex_is_refused_with_its_version(
    manager: Manager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    old = write_codex(tmp_path / "old/codex", reports(version))
    monkeypatch.setenv("CODEX_PATH", str(old))
    detail = await refused_run(manager, "codex_version_unsupported")
    assert version in detail and str(codex_limits.MINIMUM_VERSION) in detail


@pytest.mark.parametrize("path", ["", "/missing/codex"])
async def test_unidentified_codex_is_refused(
    manager: Manager, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("CODEX_PATH", path)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/nonexistent")
    monkeypatch.setattr("runner.codex_binary.SYSTEM_FOLDERS", ())
    detail = await refused_run(manager, "codex_sandbox_unavailable")
    assert "which Codex" in detail


async def test_hanging_sandbox_check_ends_the_run(
    manager: Manager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = tmp_path / "pid"
    body = f'[ "$1" = --version ] && {{ echo "codex-cli 0.180.0"; exit; }}\necho $$ > {pid}\nsleep 60'
    monkeypatch.setenv("CODEX_PATH", str(write_codex(tmp_path / "slow/codex", body)))
    monkeypatch.setattr(codex_limits, "PROBE_TIMEOUT", 0.5)
    started = time.monotonic()
    detail = await refused_run(manager, "codex_sandbox_unavailable")
    assert "did not finish" in detail and time.monotonic() - started < 5
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


@pytest.mark.parametrize("text", ["not json", "[]"])
async def test_unreadable_owner_settings_are_refused(
    manager: Manager, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setenv("CODEX_CONFIG", text)
    assert "CODEX_CONFIG" in await refused_run(manager, "codex_sandbox_unavailable")


def test_owner_settings_keep_only_what_does_not_decide_access(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = {
        "model": "m", "approval_policy": "never", "sandbox_mode": "danger-full-access",
        "sandbox_workspace_write.network_access": True, "permissions": {"open": {}},
        "default_permissions": "open", "approvals_reviewer": "user",
    }
    monkeypatch.setenv("CODEX_CONFIG", json.dumps(owner))
    assert codex_limits.owner_settings() == {"model": "m"}


def test_unsafe_state_directory_is_a_named_failure(tmp_path: Path) -> None:
    with pytest.raises(CodexFailure) as caught:
        codex_limits.write_launcher(tmp_path / "missing")
    assert "launcher" in caught.value.provider_message


def test_command_line_settings_are_valid_toml() -> None:
    awkward = Path('/tmp/a "quoted" \\ path\x7f/\u00e9\U0001f600')
    limits = codex_limits.CodexLimits(
        Path("/codex"), Path("/launcher"), "hivemake-1", ":workspace", (awkward,)
    )
    profile = tomllib.loads(limits.profile_setting())["permissions"]["hivemake-1"]
    assert profile == {
        "extends": ":workspace",
        "filesystem": {str(awkward): "deny"},
        "network": {"enabled": False},
    }
    assert tomllib.loads(codex_limits.approval_setting()) == {
        "approval_policy": codex_limits.APPROVAL_POLICY
    }
