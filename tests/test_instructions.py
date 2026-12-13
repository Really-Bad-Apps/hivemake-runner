import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from tests_helpers import wait_finished

from runner.config import Config
from runner.instructions import MAX_INSTRUCTION_BYTES, UNATTENDED_TURN_INSTRUCTIONS
from runner.manager import Manager, RunnerError


def configure(manager, config, tmp_path, harness="codex"):
    path = tmp_path / "shared.md"
    path.write_text("Answer questions only. Do not change files.\n")
    manager.config = replace(config, instruction_profiles={"read-only": path})
    (config.roots[0] / "agent.yaml").write_text(
        f"version: 1\nid: demo\nharness: {harness}\n"
        "runner:\n  instruction_profile: read-only\n"
    )
    manager.refresh()
    return path


@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("profile_name", ["read-only", "ticket-workspace-agent", "ticket-admin"])
async def test_profile_crosses_real_acp_transport_and_preserves_project_files(
    manager, config, tmp_path, harness, profile_name
):
    path = configure(manager, config, tmp_path, harness)
    if profile_name != "read-only":
        template = Path(__file__).parents[1] / f"examples/instructions/{profile_name}.md"
        path.write_bytes(template.read_bytes())
        manager.config = replace(config, instruction_profiles={profile_name: path})
        (config.roots[0] / "agent.yaml").write_text(
            f"version: 1\nid: demo\nharness: {harness}\n"
            f"runner:\n  instruction_profile: {profile_name}\n"
        )
        manager.refresh()
    project_files = [config.roots[0] / name for name in ("CLAUDE.md", "AGENTS.md", "agent.yaml")]
    for file in project_files[:2]:
        file.write_text("Existing project rules.\n")
    before = {p: p.read_bytes() for p in project_files}
    original = path.read_text()
    session = manager.new_session("demo")
    assert session["instructions"]["profile"] == profile_name
    expected_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    assert session["instructions"]["sha256"] == expected_hash
    # Even lazy-started sessions retain the snapshot from their creation.
    path.write_text("A different revision.\n")
    run = manager.submit(session["id"], "inspect_profile")
    await wait_finished(manager, run["id"])
    result = manager.get_run(run["id"])
    assert result["status"] == "completed"
    seen = json.loads(result["response"].split(": ", 1)[1])
    if harness == "codex":
        assert len(seen["blocks"]) == 2
        assert original in seen["blocks"][0]
        assert "systemPrompt" not in seen["options"]
    else:
        assert seen["options"]["systemPrompt"] == {
            "type": "preset", "preset": "claude_code", "append": original,
        }
        assert seen["blocks"] == ["inspect_profile"]
    assert result["instructions"] == session["instructions"]
    assert result["prompt"] == "inspect_profile"
    # Follow-ups use the same conversation, without injecting duplicate context.
    followup = manager.submit(session["id"], "inspect_profile")
    await wait_finished(manager, followup["id"])
    next_result = manager.get_run(followup["id"])
    seen = json.loads(next_result["response"].split(": ", 1)[1])
    assert seen["blocks"] == ["inspect_profile"]
    newer = manager.new_session("demo")
    assert newer["instructions"]["sha256"] != expected_hash
    assert {p: p.read_bytes() for p in project_files} == before
    await manager.close_session(session["id"])
    assert manager.get_run(run["id"])["instructions"]["sha256"] == expected_hash


@pytest.mark.parametrize("failure", ["unknown", "missing", "directory", "empty", "binary", "large"])
async def test_invalid_profile_prevents_session(manager, config, tmp_path, failure):
    path = configure(manager, config, tmp_path)
    if failure == "unknown":
        manager.config = replace(manager.config, instruction_profiles={})
    elif failure == "missing":
        path.unlink()
    elif failure == "directory":
        path.unlink()
        path.mkdir()
    elif failure == "empty":
        path.write_text(" \n")
    elif failure == "binary":
        path.write_bytes(b"\xff")
    else:
        path.write_bytes(b"a" * (MAX_INSTRUCTION_BYTES + 1))
    manager.refresh()
    assert manager.list_agents()["agents"][0]["ready"] is False
    with pytest.raises(RunnerError, match="instruction_profile"):
        manager.new_session("demo")
    assert manager.sessions == {}


def test_config_profile_paths(tmp_path):
    config = tmp_path / "runner.yaml"
    data = {"roots": ["/tmp/projects"], "socket": "/tmp/s", "state_dir": "/tmp/d",
            "instruction_profiles": {"shared": {"file": str(tmp_path / "shared.md")}}}
    config.write_text(yaml.safe_dump(data))
    assert Config.load(config).instruction_profiles["shared"] == tmp_path / "shared.md"
    for profiles in (["bad"], {"shared": "inline text"}, {"shared": {"file": "relative"}},
                     {"../bad": {"file": "/tmp/shared.md"}}):
        data["instruction_profiles"] = profiles
        config.write_text(yaml.safe_dump(data))
        with pytest.raises(ValueError):
            Config.load(config)


@pytest.mark.parametrize("runner", [None, "shared", {"instruction_profile": None},
                                   {"instruction_profile": "../bad"}, {"instructions": "inline"}])
async def test_invalid_project_profile_reference(manager, config, runner):
    (config.roots[0] / "agent.yaml").write_text(yaml.safe_dump(
        {"version": 1, "id": "demo", "harness": "codex", "runner": runner}
    ))
    manager.refresh()
    assert "demo" not in manager.agents


async def test_missing_file_after_discovery_still_prevents_session(manager, config, tmp_path):
    path = configure(manager, config, tmp_path)
    assert manager.list_agents()["agents"][0]["ready"]
    path.unlink()
    with pytest.raises(RunnerError, match="instruction_profile_unreadable"):
        manager.new_session("demo")


@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("profile_name", [
    None, "ticket-admin", "ticket-read-only", "ticket-workspace-agent",
])
@pytest.mark.parametrize("inherited_background", [None, "0"])
async def test_dispatch_lifecycle_guard_without_changing_interactive_sessions(
    manager: Manager,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    profile_name: str | None,
    inherited_background: str | None,
) -> None:
    if inherited_background is None:
        monkeypatch.delenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", inherited_background)
    profile_text = None
    if profile_name:
        path = configure(manager, config, tmp_path, harness)
        template = Path(__file__).parents[1] / f"examples/instructions/{profile_name}.md"
        path.write_bytes(template.read_bytes())
        profile_text = path.read_text()
    else:
        (config.roots[0] / "agent.yaml").write_text(
            f"version: 1\nid: demo\nharness: {harness}\n"
        )
        manager.refresh()
    execution_id = str(uuid4())
    dispatched = await manager.dispatch(execution_id, "demo", "inspect_profile")
    await wait_finished(manager, execution_id)
    result = manager.get_run(execution_id)
    assert result["status"] == "completed"
    seen = json.loads(result["response"].split(": ", 1)[1])
    lifecycle = seen["blocks"][0]
    assert lifecycle.startswith(UNATTENDED_TURN_INSTRUCTIONS)
    assert "`outcome: reject`, naming the exact gap" in lifecycle
    assert "rule takes precedence over later missing-facts" in lifecycle
    assert "Valid evidenced bounded drain requests" in lifecycle
    assert "never claim the request was untouched" in lifecycle
    assert f"Configured runner run_timeout: {config.run_timeout:g} seconds." in lifecycle
    assert "This limits the session, not an authorized detached job." in lifecycle
    assert seen["blocks"][-1] == "inspect_profile"
    assert seen["unattended"] == "1"
    assert seen["background_disabled"] == (
        "1" if harness == "claude" else inherited_background
    )
    if profile_name and harness == "claude":
        assert seen["options"]["systemPrompt"] == {
            "type": "preset", "preset": "claude_code", "append": profile_text,
        }
    else:
        assert "systemPrompt" not in seen["options"]
    if profile_name and harness == "codex":
        assert len(seen["blocks"]) == 3
        assert profile_text in seen["blocks"][1]
    else:
        assert len(seen["blocks"]) == 2
    assert result["prompt"] == "inspect_profile"
    assert dispatched["session_id"] not in manager.sessions
    assert not manager.busy
    # Recovering the same execution returns its durable result, never replays it.
    recovered = await manager.dispatch(execution_id, "demo", "inspect_profile")
    assert recovered == result
    assert not manager.tasks
    assert not manager.sessions

    interactive = manager.new_session("demo")
    run = manager.submit(interactive["id"], "inspect_profile")
    await wait_finished(manager, run["id"])
    seen = json.loads(manager.get_run(run["id"])["response"].split(": ", 1)[1])
    assert all(not block.startswith(UNATTENDED_TURN_INSTRUCTIONS) for block in seen["blocks"])
    assert all("Configured runner run_timeout:" not in block for block in seen["blocks"])
    assert seen["background_disabled"] == inherited_background
    assert interactive["id"] in manager.sessions


@pytest.mark.parametrize("harness", ["codex", "claude"])
async def test_ff_handoff_policy_delivered_with_staging_none(
    manager: Manager, config: Config, tmp_path: Path, harness: str,
) -> None:
    """Exercise shipped policy through ACP; no transfer or model-compliance claim."""
    path = configure(manager, config, tmp_path, harness)
    template = Path(__file__).parents[1] / "examples/instructions/ticket-admin.md"
    text = template.read_text()
    # Render every installation placeholder with a conservative fixture value.
    rendered = re.sub(r"\{\{[^{}]+\}\}", "NONE", text)
    path.write_text(rendered)
    assert "Directories eligible for new non-secret staging files/directories: NONE" in rendered
    execution_id = str(uuid4())
    await manager.dispatch(execution_id, "demo", "inspect_profile")
    await wait_finished(manager, execution_id)
    result = manager.get_run(execution_id)
    assert result["status"] == "completed"
    seen = json.loads(result["response"].split(": ", 1)[1])
    if harness == "claude":
        delivered = seen["options"]["systemPrompt"]["append"]
    else:
        delivered = seen["blocks"][1]
    assert rendered in delivered
    assert "staging NONE, empty or omitted does not disable this FF allowance" in delivered
    assert "not its inert-template root list or template-only content restriction" in delivered
    assert "access-controlled private ticket/task" in delivered
    assert "without an FF token or separate password" in delivered
    assert "SHA-256, byte size and expiry" in delivered
    assert "do not mutate the current ticket" in delivered
    assert "explicitly permits outbound coordination only for" in delivered
    assert "requested FF handoff" in delivered
    assert "all other ticket mutations remain forbidden" in delivered
    assert "recover interrupted" in delivered
    assert "No public issues, broad chat, logs, commits or unrelated" in delivered
    assert "Never include FF_TOKEN or provider credentials" in delivered
    assert "subject" in delivered and "stricter actual host destination restrictions" in delivered
    assert "Receipt is not permission to execute scripts" in delivered
    assert "protected-path and no-overwrite safeguards relative to THIS artifact root" in delivered
    assert "Use the established private reference channel" not in delivered
    assert "Do not expose contents, credentials or capability URLs" not in delivered
