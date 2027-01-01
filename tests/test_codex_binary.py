"""Codex selection: the newer usable copy wins and nothing untrusted runs."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from test_runner import finished

from runner import codex_binary
from runner.codex_binary import CodexVersion, choose_codex, pinned_config
from runner.manager import Manager

BUNDLED = "0.179.0"


def write_codex(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def reports(version: str) -> str:
    return f"echo 'codex-cli {version}'"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """An account home and adapter tree isolated from this machine's own Codex."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for name in ("CODEX_PATH", "CODEX_HOME", "CODEX_CONFIG", "INITIAL_AGENT_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(codex_binary, "SYSTEM_FOLDERS", ())
    modules = tmp_path / "adapters/node_modules"
    script = modules / "@agentclientprotocol/codex-acp/dist/index.js"
    write_codex(script, "exit 1")
    (modules / ".bin").mkdir()
    (modules / ".bin/codex-acp").symlink_to(script)
    package = modules / "@openai/codex/package.json"
    package.parent.mkdir(parents=True)
    package.write_text(json.dumps({"version": BUNDLED}))
    (tmp_path / "work").mkdir()
    return tmp_path


async def choose(host: Path) -> codex_binary.CodexChoice:
    command = (str(host / "adapters/node_modules/.bin/codex-acp"),)
    return await choose_codex(command, host / "work")


def test_versions_compare_numerically_with_prereleases_first():
    ordered = [
        "0.99.0", "0.180.0-alpha.2", "0.180.0-alpha.10", "0.180.0-beta", "0.180.0", "1.0.0"
    ]
    versions = [CodexVersion.parse(f"codex-cli {text}\n") for text in ordered]
    for older, newer in zip(versions, versions[1:]):
        assert newer.newer_than(older) and not older.newer_than(newer)
    assert CodexVersion.parse("codex-cli latest") is None
    assert CodexVersion.parse("other 1.2.3") is None


async def test_newer_installed_codex_is_used_without_service_path(host):
    installed = write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    choice = await choose(host)
    assert (choice.source, str(choice.version), choice.path) == ("installed", "0.180.0", installed)


@pytest.mark.parametrize("version", ["0.99.0", BUNDLED, "0.179.0-alpha.1"])
async def test_bundled_codex_is_used_when_installed_is_not_newer(host, version):
    write_codex(host / "home/.local/bin/codex", reports(version))
    choice = await choose(host)
    assert (choice.source, str(choice.version), choice.path) == ("bundled", BUNDLED, None)


async def test_bundled_codex_is_used_when_none_is_installed(host):
    assert (await choose(host)).source == "bundled"


async def test_newest_of_several_installs_is_used(host, monkeypatch):
    write_codex(host / "system/codex", reports("0.181.0"))
    write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    monkeypatch.setenv("PATH", f"/usr/bin:/bin:{host / 'system'}")
    assert str((await choose(host)).version) == "0.181.0"


@pytest.mark.parametrize(
    "body", ["exit 3", "echo unexpected", "yes codex-cli", "echo 'codex-cli 9.0.0'; exit 1"]
)
async def test_broken_installed_codex_falls_back(host, body):
    write_codex(host / "home/.local/bin/codex", body)
    async with asyncio.timeout(3):
        assert (await choose(host)).source == "bundled"


async def test_noisy_version_drains_paused_pipe(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_codex(host / "home/.local/bin/codex", "exec yes codex-cli")
    read = asyncio.StreamReader.read
    paused = False

    async def delayed_read(reader: asyncio.StreamReader, n: int = -1) -> bytes:
        nonlocal paused
        # Let the real subprocess fill stdout before the probe consumes any of it.
        if not paused:
            while not reader._paused:
                await asyncio.sleep(0.001)
            paused = True
        return await read(reader, n)

    monkeypatch.setattr(asyncio.StreamReader, "read", delayed_read)
    async with asyncio.timeout(3):
        choice = await choose(host)
    assert paused and choice.source == "bundled"


async def test_hanging_installed_codex_is_stopped_with_its_children(host, monkeypatch):
    monkeypatch.setattr(codex_binary, "VERSION_TIMEOUT", 0.3)
    pidfile = host / "child.pid"
    write_codex(host / "home/.local/bin/codex", f"sleep 60 & echo $! > {pidfile}; wait")
    started = time.monotonic()
    assert (await choose(host)).source == "bundled"
    assert time.monotonic() - started < 5
    proc = Path(f"/proc/{pidfile.read_text().strip()}/stat")
    if Path("/proc").exists():
        try:
            state = proc.read_text().split()[2]
        except (FileNotFoundError, ProcessLookupError):
            state = "gone"
        assert state in ("Z", "gone")


async def test_version_check_gets_no_service_credentials(host, monkeypatch):
    monkeypatch.setenv("HIVEMAKE_OWNER_API_KEY", "private")
    seen = host / "seen"
    write_codex(host / "home/.local/bin/codex", f"env > {seen}; {reports('0.180.0')}")
    assert (await choose(host)).source == "installed"
    assert "private" not in seen.read_text()


async def test_owner_codex_path_wins(host, monkeypatch):
    write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    monkeypatch.setenv("CODEX_PATH", "/owner/codex")
    choice = await choose(host)
    assert choice.source == "owner"
    assert "CODEX_PATH" not in codex_binary.adapter_environment(choice)


async def test_unknown_adapter_decides_for_itself(host):
    write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    choice = await choose_codex((sys.executable, "adapter.py"), host / "work")
    assert (choice.source, choice.path) == ("adapter", None)


@pytest.mark.parametrize("target", ["file", "folder"])
async def test_path_others_can_write_is_never_run(host, target):
    installed = write_codex(host / "home/.local/bin/codex", f"touch {host}/ran; {reports('9.0.0')}")
    (installed if target == "file" else installed.parent).chmod(0o777)
    assert (await choose(host)).source == "bundled"
    assert not (host / "ran").exists()


async def test_group_write_needs_a_private_group(host, monkeypatch):
    installed = write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    installed.parent.chmod(0o775)
    monkeypatch.setattr(codex_binary, "private_group", shared_group)
    assert (await choose(host)).source == "bundled"
    monkeypatch.setattr(codex_binary, "private_group", own_group)
    assert (await choose(host)).source == "installed"


def shared_group(gid: int) -> bool:
    return False


def own_group(gid: int) -> bool:
    return True


@pytest.mark.parametrize("linked", [False, True])
async def test_workspace_binary_is_never_run(host, monkeypatch, linked):
    planted = write_codex(host / "work/bin/codex", f"touch {host}/ran; {reports('9.0.0')}")
    if linked:
        (host / "home/.local/bin").mkdir(parents=True)
        (host / "home/.local/bin/codex").symlink_to(planted)
    else:
        monkeypatch.setenv("PATH", f"{planted.parent}:/usr/bin:/bin")
    assert (await choose(host)).source == "bundled"
    assert not (host / "ran").exists()


def test_workspace_is_recognized_under_another_name(host, monkeypatch):
    """A case-insensitive disk or a mount can name the workspace differently."""
    planted = write_codex(host / "work/bin/codex", reports("9.0.0"))
    alias = host / "WORK"
    real_lstat = Path.lstat

    def lstat(path: Path) -> os.stat_result:
        return real_lstat(host / "work" if path == alias else path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(codex_binary.UnsafePath, match="inside_workspace"):
        codex_binary.trusted_executable(alias / "bin/codex", planted.parents[1])


async def test_relative_path_entries_and_link_loops_are_ignored(host, monkeypatch):
    monkeypatch.setenv("PATH", "bin:/usr/bin:/bin")
    (host / "home/.local/bin").mkdir(parents=True)
    (host / "home/.local/bin/codex").symlink_to("codex")
    assert (await choose(host)).source == "bundled"


async def test_update_applies_to_the_next_session_without_restart(host, config):
    """Vulcan's layout: ~/.local/bin/codex -> standalone/current/bin/codex -> a release."""
    standalone = host / "home/.codex/packages/standalone"
    for version in ("0.180.0", "0.181.0"):
        write_codex(standalone / f"releases/{version}/bin/codex", reports(version))
    current = standalone / "current"
    current.symlink_to("releases/0.180.0")
    (host / "home/.local/bin").mkdir(parents=True)
    (host / "home/.local/bin/codex").symlink_to(current / "bin/codex")
    first = await choose(host)
    current.unlink()
    current.symlink_to(standalone / "releases/0.181.0")
    second = await choose(host)
    assert first.path == standalone / "releases/0.180.0/bin/codex"
    assert second.path == standalone / "releases/0.181.0/bin/codex"


def test_workspace_access_is_pinned_unless_the_owner_sets_it():
    pinned = json.loads(pinned_config('{"model":"m"}'))
    assert pinned["model"] == "m"
    assert pinned["sandbox_workspace_write"]["network_access"] is False
    assert pinned["sandbox_workspace_write"]["writable_roots"] == []
    for owner in ('{"sandbox_workspace_write.network_access":true}', "not json", "[]"):
        assert pinned_config(owner) == owner


async def adapter_seen(manager: Manager) -> dict:
    session = manager.new_session("demo")
    run = manager.submit(session["id"], "codex_env")
    response = (await finished(manager, run["id"]))["response"]
    return json.loads(response.split(": ", 1)[1])


async def test_adapter_process_receives_the_choice(manager, host, monkeypatch):
    installed = write_codex(host / "home/.local/bin/codex", reports("0.180.0"))
    monkeypatch.setattr(codex_binary, "bundled_version", old_bundled)
    seen = await adapter_seen(manager)
    assert seen["CODEX_PATH"] == os.fspath(installed)
    assert seen["INITIAL_AGENT_MODE"] == "agent"
    assert "sandbox_workspace_write" in json.loads(seen["CODEX_CONFIG"])


async def test_selection_failure_does_not_fail_the_session(manager, host, monkeypatch):
    monkeypatch.setattr(codex_binary, "bundled_version", broken_bundled)
    seen = await adapter_seen(manager)
    assert seen["CODEX_PATH"] is None
    assert seen["INITIAL_AGENT_MODE"] == "agent"


def old_bundled(command: tuple[str, ...]) -> CodexVersion:
    return CodexVersion((0, 159, 3))


def broken_bundled(command: tuple[str, ...]) -> CodexVersion:
    raise RuntimeError("unreadable")
