"""Only temporary unit files and a recording systemd manager. No host commands."""

import json
import os
import shutil
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from test_auto_updates import manifest as manifest_fixture
from test_grants import Installation, Interrupted
from test_policy_decisions import AFTER, OTHER, issue
from test_policy_decisions import app as app_fixture
from test_policy_decisions import host as host_fixture
from test_policy_decisions import owner as owner_fixture

from runner.updates import bundle, decisions, engine, enroll, grants, supervisor, systemd, worker
from runner.updates.integrity import seal
from runner.updates.models import Enrollment, Manifest, Transaction, UpdateError, canonical, digest
from runner.updates.state import (
    blocked,
    current,
    save,
    schedule,
    switch,
    transaction,
)

app = app_fixture
owner = owner_fixture
host = host_fixture
manifest = manifest_fixture


@dataclass
class Manager:
    host: Installation
    loaded: Path
    directory: Path
    reloads: int = 0
    drift: str = ""

    @property
    def service(self) -> str:
        return f"hivemake-update-{self.host.owner.runner_id}.service"

    @property
    def dropin(self) -> Path:
        return self.directory / (self.service + ".d/90-hivemake-recovery.conf")

    async def run(self, argv: list[str], timeout: int) -> str:
        assert argv[:2] == ["systemctl", "--user"]
        if argv[2:] == ["daemon-reload"]:
            self.reloads += 1
            raise AssertionError("no user manager reload allowed")
        assert argv[2] == "show"
        unit = argv[-1]
        if unit == "*":
            dirty = "yes" if self.drift == "dirty" else "no"
            return f"Id={self.service}\nNeedDaemonReload=no\n\nId=dbus.service\nNeedDaemonReload={dirty}\n\nId=dbus.socket\nNeedDaemonReload={dirty}"
        assert unit in {self.service, self.service.replace(".service", ".timer")}
        common = f"Id={unit}\nFragmentPath={self.directory / unit}\nLoadState=loaded\n"
        if unit.endswith(".timer"):
            active = "inactive" if self.drift == "inactive" else "active"
            return (
                common
                + f"ActiveState={active}\nTriggers={self.service}\nUnitFileState=enabled\nDropInPaths=\nNeedDaemonReload=no"
            )
        dropin = str(self.dropin) if self.loaded == self.host.release else ""
        dirty = "yes" if not dropin and self.dropin.exists() else "no"
        pid = 0 if self.drift == "pid" else os.getpid()
        expected = systemd.tick_command(self.host.owner, self.loaded)
        line = f"{{ path={self.loaded}/.venv/bin/python ; argv[]={expected} ; ignore_errors=no ; pid={pid} ; }}"
        if self.drift == "duplicate":
            line += " ; " + line
        if self.drift == "argv":
            line = line.replace(" tick ", " launch ")
        if self.drift == "executable":
            line = line.replace(f"path={self.loaded}", "path=/wrong")
        return (
            common
            + f"Type=oneshot\nWorkingDirectory={self.loaded}\nExecStart={line}\nMainPID={pid}\nDropInPaths={dropin}\nNeedDaemonReload={dirty}"
        )


@pytest.fixture
def bare_manager(
    host: Installation,
    manifest: Manifest,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Manager:
    old = host.root / "releases" / getattr(request, "param", sorted(systemd.LEGACY)[0])
    old.mkdir()
    (host.root / "bootstrap.json").write_text(json.dumps({"release": old.name}))
    host.owner = replace(
        host.owner, keys={}, trust="github", feed="github://Really-Bad-Apps/hivemake-runner"
    )
    save(host.live, host.owner)
    release = host.release
    metadata = release / "generation.json"
    bundle = replace(manifest, sha256=release.name, platform="linux-x86_64")
    save(release / "manifest.json", bundle)
    state = schedule(host.root)
    state.source = host.owner.feed
    state.sequence = bundle.sequence
    state.sequence_digest = digest(canonical(asdict(bundle)))
    save(host.root / "schedule.json", state)
    metadata.write_text(
        json.dumps(
            json.loads(metadata.read_text())
            | {"authority": host.owner.authority_hash(), "seal_sha256": seal(release)}
        )
    )
    home = host.root.parent
    monkeypatch.setenv("HOME", str(home))
    directory = home / ".config/systemd/user"
    directory.mkdir(parents=True)
    enroll.units(host.owner, old)
    for file in (host.root / "units").glob("hivemake-*"):
        (directory / file.name).write_bytes(file.read_bytes())
        (directory / file.name).chmod(0o600)
    manager = Manager(host, old, directory)
    service = supervisor.Supervisor(host.owner)
    monkeypatch.setattr(host.service, "recovery_anchor", service.recovery_anchor)
    monkeypatch.setattr(host.service, "binding", service.binding)
    launcher = f"{old}/.venv/bin/python -B -E -m runner.updates.cli launch --enrollment {host.live}"
    monkeypatch.setattr(
        supervisor,
        "command",
        AsyncMock(
            return_value=f"WorkingDirectory={old}\nExecStart={{ path={old}/.venv/bin/python ; argv[]={launcher} ; ignore_errors=no ; }}"
        ),
    )
    monkeypatch.setattr(systemd, "command", manager.run)
    monkeypatch.setattr(decisions, "__file__", str(release / "runner/updates/decisions.py"))
    return manager


@pytest.fixture
def manager(bare_manager: Manager) -> Manager:
    """Simulate an already migrated Stable 8 service."""
    manager = bare_manager
    manager.dropin.parent.mkdir(mode=0o700)
    systemd.publish(manager.dropin, systemd.override(manager.host.owner, manager.host.release))
    manager.loaded = manager.host.release
    return manager


@pytest.mark.parametrize("bare_manager", sorted(systemd.LEGACY), indirect=True)
async def test_already_loaded_override(manager: Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    app = manager.host
    protected = [
        app.live,
        app.root / "bootstrap.json",
        app.root / "schedule.json",
        app.root / "current.json",
        *manager.directory.iterdir(),
    ]
    protected = [path for path in protected if path.is_file()]
    original = [path.read_bytes() for path in protected]
    await worker.tick(app.live)
    evidence = app.root / "policy-timer-status.json"
    assert not app.service.actions
    assert [path.read_bytes() for path in protected] == original
    decision = await issue(app)
    await worker.tick(app.live)
    assert transaction(app.root).id == decision.id
    assert json.loads(evidence.read_text())["reason"] == "recovery_verified"
    assert Enrollment.load(app.live).profiles["ticket-admin"].restrictions == AFTER + "\n" + OTHER
    await worker.tick(app.live)
    assert decisions.fetch.await_args.args[2]["activation"]
    assert manager.reloads == 0


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("dirty", [True, False])
async def test_pending_override_never_reloads(
    manager: Manager, recorded: bool, dirty: bool
) -> None:
    app = manager.host
    manager.loaded = (
        app.release.parent / json.loads((app.root / "bootstrap.json").read_text())["release"]
    )
    if recorded:
        systemd.remember(app.owner, app.release)
    manager.drift = "dirty" if dirty else ""
    inode = manager.dropin.stat().st_ino
    await worker.tick(app.live)
    await worker.tick(app.live)
    assert manager.dropin.stat().st_ino == inode and not manager.reloads
    assert (
        json.loads((app.root / "policy-timer-status.json").read_text())["reason"]
        == "policy_timer_override_pending"
    )
    decisions.fetch.assert_not_awaited()
    # An independent manager refresh may eventually load the exact pending override.
    manager.loaded = app.release
    await worker.tick(app.live)
    decisions.fetch.assert_awaited_once()
    assert not manager.reloads


@pytest.mark.parametrize(
    "drift",
    [
        "pid",
        "dirty",
        "duplicate",
        "argv",
        "inactive",
        "executable",
        "override",
        "symlink",
        "edit",
        "pin",
        "floor",
        "seal",
        "quarantine",
        "disabled",
        "held",
        "busy",
        "launcher",
        "launcher_cwd",
        "identity",
    ],
)
async def test_no_mutation_on_drift(
    bare_manager: Manager, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = bare_manager
    app = manager.host
    manager.drift = drift
    if drift == "override":
        manager.dropin.parent.mkdir(mode=0o700)
        (manager.dropin.parent / "owner.conf").write_text("[Service]\n")
    if drift == "symlink":
        manager.dropin.parent.symlink_to(app.root)
    if drift == "edit":
        (manager.directory / manager.service).write_text("# owner unit")
    if drift == "pin":
        save(app.live, replace(app.owner, pin=app.release.name))
    if drift == "disabled":
        save(app.live, replace(app.owner, enabled=False))
    if drift == "held":
        (app.root / "retry-status.json").write_text('{"blocked":"held"}')
    if drift in {"floor", "quarantine"}:
        state = schedule(app.root)
        if drift == "floor":
            state.sequence += 1
        else:
            state.quarantined.append(app.release.name)
        save(app.root / "schedule.json", state)
    if drift == "seal":
        (app.release / "runner/updates/cli.py").write_text("# changed")
    if drift == "busy":
        status = await app.service.status()
        monkeypatch.setattr(
            app.service, "status", AsyncMock(side_effect=[status, status | {"idle": False}])
        )
    if drift == "launcher":
        supervisor.command.return_value = "another launcher"
    if drift == "launcher_cwd":
        supervisor.command.return_value = supervisor.command.return_value.replace(
            "WorkingDirectory=", "WorkingDirectory=/unrelated"
        )
    if drift == "identity":
        monkeypatch.setattr(app.service, "pid", AsyncMock(return_value="50"))
    await worker.tick(app.live)
    assert not manager.dropin.exists() and not manager.reloads
    decisions.fetch.assert_not_awaited()
    assert not app.service.actions


async def test_recovery_after_migration(manager: Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    app = manager.host
    await worker.tick(app.live)
    await issue(app)
    original = grants.GrantChange.write

    def interrupt(change: grants.GrantChange, path: Path, content: str) -> None:
        original(change, path, content)
        if path.name == "generation-seal.json":
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(grants.GrantChange, "write", interrupt)
        with pytest.raises(Interrupted):
            await worker.tick(app.live)
    assert blocked(app.root)
    with monkeypatch.context() as patch:
        patch.setattr(os, "execv", Mock(side_effect=AssertionError("active journal delegated")))
        enroll.delegate_worker(app.live)
        await worker.tick(app.live)
    app.unchanged()
    assert manager.reloads == 0 and current(app.root) == manager.loaded.name


async def test_disk_drift_after_migration(manager: Manager) -> None:
    await worker.tick(manager.host.live)
    decisions.fetch.reset_mock()
    manager.dropin.write_text("# edited")
    await worker.tick(manager.host.live)
    decisions.fetch.assert_not_awaited()
    assert manager.dropin.read_text() == "# edited"


async def test_removing_managed_override_does_not_reinstall(manager: Manager) -> None:
    previous = (
        manager.host.release.parent
        / json.loads((manager.host.root / "bootstrap.json").read_text())["release"]
    )
    await worker.tick(manager.host.live)
    decisions.fetch.reset_mock()
    manager.dropin.unlink()
    manager.loaded = previous
    await worker.tick(manager.host.live)
    assert manager.reloads == 0 and not manager.dropin.exists()
    decisions.fetch.assert_not_awaited()


async def test_later_release_and_rollback_keep_recovery_generation(manager: Manager) -> None:
    app = manager.host
    await worker.tick(app.live)
    retained = manager.dropin.read_bytes()
    later = app.release.parent / ("c" * 64)
    shutil.copytree(app.release, later, symlinks=True)
    metadata = later / "generation.json"
    metadata.write_text(json.dumps(json.loads(metadata.read_text()) | {"release": later.name}))
    runtime = engine.Engine(app.owner, app.service)
    await runtime.apply(later.name)
    assert current(app.root) == later.name
    await worker.tick(app.live)
    assert decisions.fetch.await_args.args[2]["release"] == later.name
    await runtime.apply(app.release.name)
    assert current(app.root) == app.release.name
    assert manager.reloads == 0 and manager.dropin.read_bytes() == retained
    assert (await app.service.recovery_anchor()) == app.release


async def test_interrupted_ordinary_switch_precedes_migration(manager: Manager) -> None:
    app = manager.host
    intent = Transaction(str(uuid4()), app.release.name, "b" * 64, app.owner.authority_hash())
    save(app.root / "transaction.json", intent)
    await worker.tick(app.live)
    assert transaction(app.root).phase == "deferred"
    assert not manager.reloads
    decisions.fetch.assert_not_awaited()
    await worker.tick(app.live)
    assert manager.reloads == 0


async def test_missing_retained_metadata_is_not_pruned(
    manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = manager.host
    await worker.tick(app.live)
    manifest = Manifest.parse(json.loads((app.release / "manifest.json").read_text()))
    switch(app.root, "b" * 64)
    (app.release / "generation.json").unlink()
    monkeypatch.setattr(bundle, "prerequisites", AsyncMock())
    with pytest.raises(UpdateError, match="retained_generation_incomplete"):
        await bundle.stage(app.root / "archive", manifest, app.owner)
    assert (app.release / "runner/updates/worker.py").is_file()


async def test_recovery_interpreter_drift_blocks_sync(manager: Manager) -> None:
    await worker.tick(manager.host.live)
    decisions.fetch.reset_mock()
    (manager.host.release / ".venv/bin/python").unlink()
    await worker.tick(manager.host.live)
    decisions.fetch.assert_not_awaited()
    assert (
        json.loads((manager.host.root / "policy-timer-status.json").read_text())["reason"]
        == "policy_timer_recovery_missing"
    )


@pytest.mark.parametrize("drift", ["pid", "quarantine", "interpreter_parent", "added_source"])
async def test_revalidate_loaded_recovery(manager: Manager, drift: str) -> None:
    app = manager.host
    await worker.tick(app.live)
    assert manager.reloads == 0
    decisions.fetch.reset_mock()
    if drift == "pid":
        manager.drift = "pid"
    elif drift == "quarantine":
        state = schedule(app.root)
        state.quarantined.append(app.release.name)
        save(app.root / "schedule.json", state)
    elif drift == "interpreter_parent":
        venv = app.release / ".venv"
        venv.rename(app.root / "other-venv")
        venv.symlink_to(app.root / "other-venv")
    else:
        (app.release / "runner/__init__.py").write_text("# unsealed")
    await worker.tick(app.live)
    decisions.fetch.assert_not_awaited()
    assert not blocked(app.root) and not app.service.actions


def test_existing_owner_file_cannot_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "timer-recovery.json"
    path.write_text("owner")
    with pytest.raises(FileExistsError):
        systemd.publish(path, "replacement")
    assert path.read_text() == "owner"
