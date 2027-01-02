"""TEMPORARY with runner.updates.retire_override. Private files and a fake user manager only."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import test_systemd_recovery as fixtures
from test_grants import Interrupted
from test_systemd_recovery import BOOTSTRAPS, Manager, extract, finish_generation

from runner.updates import decisions, retire_override, worker
from runner.updates.models import Transaction
from runner.updates.state import current, save, schedule, transaction

app = fixtures.app
host = fixtures.host
manifest = fixtures.manifest
owner = fixtures.owner
manager = fixtures.manager
service_manager = fixtures.service_manager

STABLE_8 = "efafb78e7313177d9c75d629922a5a39cbe2f8ce7a65cbb1921e7802e5599e9a"
STABLE_22 = "0ace94d"


@pytest.fixture
def overridden(manager: Manager) -> Manager:
    """Mimir, Apollo and the Vulcan coding runner as Stable 8 left them."""
    release = manager.base.parent / STABLE_8
    extract(release, "c4fc469")
    finish_generation(release, manager.host.owner)
    manager.dropin.parent.mkdir(mode=0o700)
    manager.dropin.write_text(retire_override.override(manager.host.owner, release))
    manager.dropin.chmod(0o600)
    keep_record(manager, STABLE_8)
    manager.reload()
    manager.reloads = 0
    assert manager.loaded == release
    return manager


def keep_record(manager: Manager, release: str) -> None:
    content = {"runner_id": manager.host.owner.runner_id, "release": release}
    (manager.host.root / "timer-recovery.json").write_text(json.dumps(content))


def reason(manager: Manager) -> str:
    return json.loads((manager.host.root / "policy-timer-status.json").read_text())["reason"]


def unified(manager: Manager) -> bool:
    return (
        manager.loaded == manager.base
        and not manager.loaded_dropins
        and not manager.dropin.parent.exists()
        and not (manager.host.root / "timer-recovery.json").exists()
        and reason(manager) == "delegated_recovery_verified"
    )


def working(manager: Manager) -> None:
    """The command the timer would start now must actually run."""
    subprocess.run(
        [manager.loaded / ".venv/bin/python", "-B", "-E", "-m", "runner.updates.cli", "--help"],
        cwd=manager.loaded,
        check=True,
        capture_output=True,
        timeout=30,
    )


@pytest.mark.parametrize("manager", sorted(BOOTSTRAPS), indirect=True)
async def test_override_is_removed_and_policy_sync_continues(overridden: Manager) -> None:
    app = overridden.host
    protected = [app.live, app.root / "bootstrap.json", app.root / "current.json"]
    protected += [path for path in overridden.directory.iterdir() if path.is_file()]
    original = [path.read_bytes() for path in protected]
    await worker.tick(app.live)
    assert unified(overridden) and overridden.reloads == 1
    decisions.fetch.assert_awaited_once()
    assert [path.read_bytes() for path in protected] == original and not app.service.actions
    assert (overridden.base.parent / STABLE_8).is_dir()
    await worker.tick(app.live)
    assert unified(overridden) and overridden.reloads == 1
    working(overridden)


async def test_record_without_override_is_removed(manager: Manager) -> None:
    """Bragi: re-enrolled, so only the record remains."""
    keep_record(manager, manager.base.name)
    manager.dropin.parent.mkdir()
    await worker.tick(manager.host.live)
    assert unified(manager) and not manager.reloads


async def test_other_pending_units_are_never_activated(overridden: Manager) -> None:
    overridden.pending = ["dbus.service"]
    await worker.tick(overridden.host.live)
    await worker.tick(overridden.host.live)
    assert not overridden.reloads and reason(overridden) == "policy_timer_manager_dirty"
    decisions.fetch.assert_not_awaited()
    # The whole old setup stays, so a rollback still works.
    assert overridden.dropin.exists() and overridden.dirty() == "no"
    assert (overridden.host.root / "timer-recovery.json").exists()
    overridden.pending = []
    await worker.tick(overridden.host.live)
    assert unified(overridden) and overridden.reloads == 1


async def test_unit_changed_during_removal_is_not_activated(
    overridden: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    remove = retire_override.remove

    async def late(*arguments: object) -> None:
        await remove(*arguments)
        overridden.pending = ["dbus.service"]

    monkeypatch.setattr(retire_override, "remove", late)
    await worker.tick(overridden.host.live)
    assert not overridden.reloads and not overridden.dropin.exists()
    working(overridden)
    overridden.pending = []
    await worker.tick(overridden.host.live)
    assert unified(overridden) and overridden.reloads == 1


async def test_outcome_of_the_grant_journal_is_still_reported(overridden: Manager) -> None:
    app = overridden.host
    activation = {"release": app.release.name, "hashes": {"ticket-admin": "a" * 64}}
    attempt = decisions.Attempt(str(uuid4()), str(uuid4()), activation=activation)
    save(app.root / "policy-attempt.json", attempt)
    await worker.tick(app.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == attempt.id and report["activation"] == activation


@pytest.mark.parametrize("step", ["unlink", "before_reload", "after_reload", "record"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_interruption_keeps_a_working_updater(
    overridden: Manager, step: str, recorded: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = overridden.host.live
    if not recorded:
        (overridden.host.root / "timer-recovery.json").unlink()
    remove, run, unlink = Path.unlink, overridden.run, {"unlink": overridden.dropin}
    unlink["record"] = overridden.host.root / "timer-recovery.json"

    def interrupted_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == unlink.get(step):
            raise Interrupted
        remove(path, missing_ok)

    async def interrupted_run(argv: list[str], timeout: int, *, cwd: Path | None = None) -> str:
        if argv[-1] == "daemon-reload":
            if step == "before_reload":
                raise Interrupted
            await run(argv, timeout)
            if step == "after_reload":
                raise Interrupted
            return ""
        return await run(argv, timeout, cwd=cwd)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupted_unlink)
        patch.setattr(retire_override, "command", interrupted_run)
        with pytest.raises(Interrupted):
            await worker.tick(live)
    working(overridden)
    await worker.tick(live)
    assert unified(overridden) and overridden.reloads == 1


@pytest.mark.parametrize(
    "problem", ["edited", "owner_file", "bootstrap", "interpreter", "unit", "busy", "disabled"]
)
async def test_unproven_state_changes_nothing(
    overridden: Manager, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = overridden.host
    if problem == "edited":
        overridden.dropin.write_text(overridden.dropin.read_text() + "Nice=5\n")
    if problem == "owner_file":
        (overridden.dropin.parent / "owner.conf").write_text("[Service]\n")
    if problem == "bootstrap":
        (overridden.base / "runner/updates/cli.py").write_text("# edited")
    if problem == "interpreter":
        (overridden.base / ".venv/bin/python").unlink()
    if problem == "unit":
        (overridden.directory / overridden.service).write_text("# owner unit")
    if problem == "busy":
        status = await app.service.status()
        monkeypatch.setattr(app.service, "status", AsyncMock(return_value=status | {"idle": False}))
    if problem == "disabled":
        save(app.live, replace(app.owner, enabled=False))
    content = overridden.dropin.read_bytes()
    await worker.tick(app.live)
    assert overridden.dropin.read_bytes() == content and not overridden.reloads
    assert (app.root / "timer-recovery.json").exists()
    decisions.fetch.assert_not_awaited()
    working(overridden)


async def test_broken_bootstrap_command_keeps_the_override(overridden: Manager) -> None:
    """A sealed first release whose environment no longer imports must not take over."""
    (overridden.base / ".venv/lib").unlink()
    await worker.tick(overridden.host.live)
    assert overridden.dropin.exists() and not overridden.reloads
    working(overridden)


async def test_blocked_transition_does_not_stop_updates(
    overridden: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = overridden.host
    overridden.pending = ["dbus.service"]
    state = schedule(app.root)
    state.next_check = 0
    save(app.root / "schedule.json", state)
    discover = AsyncMock(return_value=None)
    monkeypatch.setattr(worker.GitHub, "discover", discover)
    await worker.tick(app.live)
    discover.assert_awaited_once()


async def test_interrupted_release_switch_recovers_first(overridden: Manager) -> None:
    app = overridden.host
    intent = Transaction(str(uuid4()), app.release.name, "b" * 64, app.owner.authority_hash())
    save(app.root / "transaction.json", intent)
    await worker.tick(app.live)
    assert transaction(app.root).phase == "deferred"
    assert overridden.dropin.exists() and not overridden.reloads
    await worker.tick(app.live)
    assert unified(overridden)


@pytest.mark.parametrize("manager", sorted(BOOTSTRAPS), indirect=True)
async def test_rollback_to_stable_22(overridden: Manager) -> None:
    """Shipped Stable 22 accepts the new timer layout without an override or record."""
    app = overridden.host
    await worker.tick(app.live)
    assert unified(overridden)
    old = app.release.parent / ("2" * 64)
    extract(old, STABLE_22)
    source = """
import asyncio, json, os, sys
from pathlib import Path
from runner.updates import systemd
from runner.updates.integrity import supports_recovery
from runner.updates.models import Enrollment
owner = Enrollment.load(Path(sys.argv[1]))
outputs = json.loads(sys.argv[2])
async def show(argv: list[str], timeout: int) -> str:
    return outputs[argv[-1]].replace('MainPID=' + sys.argv[3], f'MainPID={os.getpid()}')
systemd.command = show
timer = asyncio.run(systemd.Timer.inspect(owner))
assert timer.release.name == sys.argv[4]
assert timer.stock() if timer.release.name in systemd.LEGACY else supports_recovery(timer.release)
"""
    fields = "Id,LoadState,FragmentPath,DropInPaths,NeedDaemonReload"
    outputs = {}
    for unit, names in {
        overridden.service.replace(".service", ".timer"): ",ActiveState,UnitFileState,Triggers",
        overridden.service: ",Type,WorkingDirectory,ExecStart,MainPID",
    }.items():
        show = ["systemctl", "--user", "show", "--all", "-p", fields + names, unit]
        outputs[unit] = await overridden.run(show, 10)
    pid = overridden.worker()["MainPID"]
    arguments = [str(app.live), json.dumps(outputs), pid, overridden.base.name]
    subprocess.run(
        [sys.executable, "-B", "-E", "-c", source, *arguments], cwd=old, check=True, timeout=30
    )
    assert current(app.root) == app.release.name
