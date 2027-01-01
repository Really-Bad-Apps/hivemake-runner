"""Projects are recognized by key fingerprints. Synthetic keys only."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from runner import policy_setup, project_keys
from runner.discovery import discover
from runner.instructions import PolicyText
from runner.updates import control

ONE = "hm_first-project_" + "a" * 32
TWO = "hm_second_" + "b" * 32
COMMANDS = {"codex": ("true",), "claude": ("true",)}
PROFILES = {"ticket-read-only": PolicyText("Inspect only.")}


def marker(key: str) -> str:
    return "key-" + hashlib.sha256(key.encode()).hexdigest()[:48]


def project(path: Path, key: str, *, codex: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    value = {"mcpServers": {"hive": {"headers": {"Authorization": "Bearer " + key}}}}
    (path / ".mcp.json").write_text(json.dumps(value))
    if codex:
        (path / ".codex").mkdir()
        (path / ".codex/config.toml").write_text(f'Authorization = "Bearer {key}"\n')
    return path


def scan(root: Path, **options: Any) -> dict[str, dict]:
    _, inventory = discover((root,), COMMANDS, PROFILES, **options)
    assert ONE not in json.dumps(inventory) and TWO not in json.dumps(inventory)
    return {row["id"]: row for row in inventory["agents"]}


def test_recognizes_projects_without_files(tmp_path: Path) -> None:
    project(tmp_path / "one", ONE)
    project(tmp_path / "two", TWO, codex=True)
    rows = scan(tmp_path)
    assert {k: (r["name"], r["harness"], r["ready"]) for k, r in rows.items()} == {
        marker(ONE): ("one", "claude", True),
        marker(TWO): ("two", "codex", True),
    }
    assert rows[marker(ONE)]["instruction_profile"] == "ticket-read-only"
    assert len(marker(ONE)) <= 64
    assert sorted(p.name for p in (tmp_path / "one").iterdir()) == [".mcp.json"]


def test_host_without_read_only_profile_is_unchanged(tmp_path: Path) -> None:
    project(tmp_path / "one", ONE)
    for profiles in ({}, {"ticket-admin": PolicyText("Admin.")}):
        assert discover((tmp_path,), COMMANDS, profiles) == ({}, {"agents": [], "errors": []})


def test_declared_project_and_its_copies_win(tmp_path: Path) -> None:
    folder = project(tmp_path / "one", ONE)
    (folder / "agent.yaml").write_text("version: 1\nid: declared\nharness: claude\n")
    project(tmp_path / "copy", ONE)
    assert set(scan(tmp_path)) == {"declared"}
    (folder / "agent.yaml").write_text("broken: [")
    assert set(scan(tmp_path)) == set()


@pytest.mark.parametrize("copy", ["one/work/copy", "other/work/copy"])
def test_working_copies_are_ignored(tmp_path: Path, copy: str) -> None:
    project(tmp_path / "one", ONE)
    project(tmp_path / "other", TWO)
    project(tmp_path / copy, ONE)
    rows = scan(tmp_path)
    assert rows[marker(ONE)]["workspace"] == str(tmp_path / "one") and rows[marker(ONE)]["ready"]


def test_separate_folders_are_never_guessed(tmp_path: Path) -> None:
    project(tmp_path / "one", ONE)
    second = project(tmp_path / "second", ONE)
    row = scan(tmp_path)[marker(ONE)]
    assert not row["ready"] and row["unavailable_reason"] == "duplicate_project_key"
    agents, _ = discover((tmp_path,), COMMANDS, PROFILES)
    assert agents == {}
    # The folder that is already connected keeps its agent.
    connected = {marker(ONE): project_keys.digest(second)}
    row = scan(tmp_path, connected=connected)[marker(ONE)]
    assert row["ready"] and row["workspace"] == str(second)


@pytest.mark.parametrize("nested", [True, False])
def test_connected_nested_folder_keeps_its_agent(tmp_path: Path, nested: bool) -> None:
    project(tmp_path / "outer", ONE if nested else TWO)
    folder = project(tmp_path / "outer/inner", ONE)
    if not nested:
        project(tmp_path / "copy", ONE)
    rows = scan(tmp_path, connected={marker(ONE): project_keys.digest(folder)})
    assert rows[marker(ONE)]["workspace"] == str(folder) and rows[marker(ONE)]["ready"]


def test_declared_id_is_never_replaced(tmp_path: Path) -> None:
    project(tmp_path / "keyed", ONE)
    (tmp_path / "own").mkdir()
    (tmp_path / "own/agent.yaml").write_text(f"version: 1\nid: {marker(ONE)}\nharness: codex\n")
    assert scan(tmp_path)[marker(ONE)]["workspace"] == str(tmp_path / "own")


def test_two_keys_in_one_project(tmp_path: Path) -> None:
    folder = project(tmp_path / "one", ONE)
    (folder / ".codex").mkdir()
    (folder / ".codex/config.toml").write_text(f"token = '{TWO}'\n")
    assert all(not row["ready"] for row in scan(tmp_path).values())
    (folder / ".codex/config.toml").write_text(f"# token = '{TWO}'\n")
    assert [(k, r["ready"]) for k, r in scan(tmp_path).items()] == [(marker(ONE), True)]


@pytest.mark.parametrize("key", ["hm_owner_" + "a" * 43, "hm_policy_." + "a" * 43, "hm_short"])
def test_other_credentials_are_ignored(tmp_path: Path, key: str) -> None:
    project(tmp_path / "one", key)
    assert scan(tmp_path) == {}


def test_links_large_files_and_account_settings(tmp_path: Path) -> None:
    real = project(tmp_path / "outside/real", ONE, codex=True)
    for name in ("file", "folder", "large"):
        (tmp_path / "root" / name).mkdir(parents=True)
    (tmp_path / "root/file/.mcp.json").symlink_to(real / ".mcp.json")
    (tmp_path / "root/folder/.codex").symlink_to(real / ".codex")
    (tmp_path / "root/large/.mcp.json").write_text(ONE + " " * project_keys.LIMIT)
    assert scan(tmp_path / "root") == {}
    with patch.object(Path, "home", return_value=real):
        assert scan(tmp_path / "outside") == {}


async def test_one_seal_check_for_every_project(monkeypatch: Any) -> None:
    names = {f"agent-{n}": "ticket-read-only" for n in range(71)}
    names["work"] = "ticket-workspace-agent"
    manager = SimpleNamespace(
        agents={k: SimpleNamespace(instruction_profile=v) for k, v in names.items()}, lease=None
    )
    agents = [{"id": k, "busy": False, "ready": True} for k in names]
    calls = []

    def evidence(_: Any, name: str) -> dict:
        calls.append(name)
        return {"profile": names[name], "sha256": "a" * 64}

    monkeypatch.setattr(policy_setup, "evidence", evidence)
    state = {"phase": "ready", "known": []}
    result = await policy_setup.collect_profiles(manager, agents, state)
    assert calls == ["agent-0", "work"] and set(result) == set(names)
    assert result["agent-70"]["profile"] == "ticket-read-only"

    def refuse(_: Any, name: str) -> dict:
        calls.append(name)
        raise ValueError("profile_changed")

    calls.clear()
    monkeypatch.setattr(policy_setup, "evidence", refuse)
    assert await policy_setup.collect_profiles(manager, agents, state) == {}
    assert len(calls) == 2
    assert (
        await policy_setup.collect_profiles(manager, agents, dict(state, phase="prepare")) is None
    )


def test_update_checks_see_declared_projects_only(tmp_path: Path) -> None:
    """An older updater requires the same fully ready list after the change."""
    (tmp_path / "own").mkdir()
    (tmp_path / "own/agent.yaml").write_text("version: 1\nid: own\nharness: codex\n")
    manager = SimpleNamespace(
        config=SimpleNamespace(auto_update=None),
        discovery_task=None,
        tasks={},
        pending_results={},
        cancel_tasks={},
        runner_id="r",
        boot_id="b",
        registered=True,
    )
    _, manager.discovery = discover((tmp_path,), COMMANDS, PROFILES)
    before = control.snapshot(manager)["agents"]
    project(tmp_path / "one", ONE)
    for name in ("two", "two-copy"):
        project(tmp_path / name, TWO)
    _, manager.discovery = discover((tmp_path,), COMMANDS, PROFILES)
    assert len(manager.discovery["agents"]) == 3
    assert control.snapshot(manager)["agents"] == before
