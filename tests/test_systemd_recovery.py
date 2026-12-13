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
    directory_lock,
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
    failure: str = ""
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
            assert blocked(self.host.root)
            self.reloads += 1
            assert self.dropin.read_text() == systemd.override(self.host.owner, self.host.release)
            if self.failure == "killed":
                raise Interrupted
            if self.failure == "timeout":
                raise TimeoutError
            if self.failure != "stale":
                self.loaded = self.host.release
            if self.failure == "after":
                raise Interrupted
            return ""
        assert argv[2] == "show"
        unit = argv[-1]
        if unit == "*":
            dirty = "yes" if self.drift == "dirty" else "no"
            return f"Id={self.service}\nNeedDaemonReload=no\n\nId=sibling.service\nNeedDaemonReload={dirty}"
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
def manager(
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


@pytest.mark.parametrize("manager", sorted(systemd.LEGACY), indirect=True)
async def test_upgrade_from_delegated_worker(
    manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = manager.host
    protected = [
        app.live,
        app.root / "bootstrap.json",
        app.root / "schedule.json",
        app.root / "current.json",
        *manager.directory.iterdir(),
    ]
    original = [path.read_bytes() for path in protected]
    with monkeypatch.context() as patch:
        jump = Mock(side_effect=Interrupted)
        patch.setattr(os, "execv", jump)
        patch.setattr(os, "chdir", Mock())
        with pytest.raises(Interrupted):
            enroll.delegate_worker(app.live)
        assert jump.call_args.args[0] == str(app.release / ".venv/bin/python")
    await worker.tick(app.live)
    decisions.fetch.assert_not_awaited()
    assert manager.loaded == app.release and manager.reloads == 1
    evidence = app.root / "policy-timer-status.json"
    assert json.loads(evidence.read_text())["reason"] == "awaiting_next_tick"
    assert not app.service.actions
    assert [path.read_bytes() for path in protected] == original
    decision = await issue(app)
    await worker.tick(app.live)
    assert transaction(app.root).id == decision.id
    assert json.loads(evidence.read_text())["reason"] == "recovery_verified"
    assert Enrollment.load(app.live).profiles["ticket-admin"].restrictions == AFTER + "\n" + OTHER
    await worker.tick(app.live)
    assert decisions.fetch.await_args.args[2]["activation"]
    assert manager.reloads == 1


@pytest.mark.parametrize("failure", ["killed", "timeout", "stale", "after"])
async def test_retry(manager: Manager, failure: str) -> None:
    manager.failure = failure
    if failure in {"killed", "after"}:
        with pytest.raises(Interrupted):
            await worker.tick(manager.host.live)
    else:
        await worker.tick(manager.host.live)
    decisions.fetch.assert_not_awaited()
    inode = manager.dropin.stat().st_ino
    manager.failure = ""
    await worker.tick(manager.host.live)
    await worker.tick(manager.host.live)
    assert manager.dropin.stat().st_ino == inode
    assert manager.reloads == (1 if failure == "after" else 2)
    assert decisions.fetch.await_count >= 1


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
    manager: Manager, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    assert manager.reloads == 1 and current(app.root) == manager.loaded.name


async def test_disk_drift_after_migration(manager: Manager) -> None:
    await worker.tick(manager.host.live)
    manager.dropin.write_text("# edited")
    await worker.tick(manager.host.live)
    decisions.fetch.assert_not_awaited()
    assert manager.dropin.read_text() == "# edited"


async def test_removing_managed_override_does_not_reinstall(manager: Manager) -> None:
    previous = manager.loaded
    await worker.tick(manager.host.live)
    manager.dropin.unlink()
    manager.loaded = previous
    await worker.tick(manager.host.live)
    assert manager.reloads == 1 and not manager.dropin.exists()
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
    assert manager.reloads == 1 and manager.dropin.read_bytes() == retained
    assert (await app.service.recovery_anchor()) == app.release


async def test_interrupted_ordinary_switch_precedes_migration(manager: Manager) -> None:
    app = manager.host
    intent = Transaction(str(uuid4()), app.release.name, "b" * 64, app.owner.authority_hash())
    save(app.root / "transaction.json", intent)
    await worker.tick(app.live)
    assert transaction(app.root).phase == "deferred"
    assert not manager.dropin.exists()
    decisions.fetch.assert_not_awaited()
    await worker.tick(app.live)
    assert manager.reloads == 1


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


async def test_old_runtime_first_switches_without_touching_timer(manager: Manager) -> None:
    app = manager.host
    old = manager.loaded
    metadata = json.loads((app.release / "generation.json").read_text())
    metadata.update(release=old.name, seal_sha256=seal(old))
    (old / "generation.json").write_text(json.dumps(metadata))
    switch(app.root, old.name)
    await engine.Engine(app.owner, app.service).apply(app.release.name)
    assert transaction(app.root).phase == "committed"
    assert manager.loaded == old and not manager.reloads
    journal = (app.root / "transaction.json").read_bytes()
    await worker.tick(app.live)
    assert manager.loaded == app.release and manager.reloads == 1
    assert (app.root / "transaction.json").read_bytes() == journal
    assert app.service.actions == ["stop", "start"]


async def test_recovery_interpreter_drift_blocks_sync(manager: Manager) -> None:
    await worker.tick(manager.host.live)
    (manager.host.release / ".venv/bin/python").unlink()
    await worker.tick(manager.host.live)
    decisions.fetch.assert_not_awaited()
    assert (
        json.loads((manager.host.root / "policy-timer-status.json").read_text())["reason"]
        == "policy_timer_recovery_missing"
    )


async def test_quarantined_pending_dropin_never_reloads(manager: Manager) -> None:
    manager.failure = "timeout"
    app = manager.host
    await worker.tick(app.live)
    assert manager.reloads == 1
    state = schedule(app.root)
    state.quarantined.append(app.release.name)
    save(app.root / "schedule.json", state)
    manager.failure = ""
    await worker.tick(app.live)
    assert manager.reloads == 1
    decisions.fetch.assert_not_awaited()


@pytest.mark.parametrize("drift", ["pid", "quarantine", "interpreter_parent", "added_source"])
async def test_revalidate_loaded_recovery(manager: Manager, drift: str) -> None:
    app = manager.host
    await worker.tick(app.live)
    assert manager.reloads == 1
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


async def test_busy_user_manager_defers_without_changing_units(manager: Manager) -> None:
    with directory_lock(manager.directory):
        await worker.tick(manager.host.live)
    assert not blocked(manager.host.root)
    assert not manager.dropin.exists()
    await worker.tick(manager.host.live)
    assert manager.reloads == 1


@pytest.mark.parametrize("change", ["owner_pin", "dirty", "ambiguous"])
async def test_late_changes_prevent_reload(
    manager: Manager, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = manager.host

    async def during_scan(argv: list[str], timeout: int) -> str:
        if argv[-1] == "*" and manager.dropin.exists():
            if change == "owner_pin":
                save(app.live, replace(app.owner, pin=app.release.name))
            elif change == "dirty":
                manager.drift = "dirty"
            else:
                return f"Id={manager.service}\nNeedDaemonReload=yes\nNeedDaemonReload=no"
        return await manager.run(argv, timeout)

    monkeypatch.setattr(systemd, "command", during_scan)
    await worker.tick(app.live)
    assert manager.dropin.exists() and not manager.reloads
    assert not blocked(app.root) and transaction(app.root) is None
    decisions.fetch.assert_not_awaited()


async def test_interrupted_after_link(manager: Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    app = manager.host
    with monkeypatch.context() as patch:
        patch.setattr(systemd, "remember", Mock(side_effect=Interrupted))
        with pytest.raises(Interrupted):
            await worker.tick(app.live)
    assert not blocked(app.root) and not manager.reloads
    inode = manager.dropin.stat().st_ino
    await worker.tick(app.live)
    assert manager.reloads == 1 and manager.dropin.stat().st_ino == inode


def test_existing_owner_file_cannot_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "timer-recovery.json"
    path.write_text("owner")
    with pytest.raises(FileExistsError):
        systemd.publish(path, "replacement")
    assert path.read_text() == "owner"
