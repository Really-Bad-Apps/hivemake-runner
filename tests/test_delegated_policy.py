"""Historical bootstrap sources, real policy control path, no host manager or network."""

import asyncio
import io
import json
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import test_systemd_recovery as fixtures
from test_grants import Interrupted
from test_policy_decisions import AFTER, BEFORE, OTHER, issue
from test_systemd_recovery import Manager

from runner.config import Config
from runner.instructions import load_instructions
from runner.updates import control, decisions, delegated, engine, systemd, worker
from runner.updates.integrity import seal, verify_generation
from runner.updates.models import Transaction, UpdateError
from runner.updates.state import blocked, save, schedule, transaction

app = fixtures.app
host = fixtures.host
manifest = fixtures.manifest
owner = fixtures.owner
bare_manager = fixtures.bare_manager

REVISIONS = {"bf89836c": "75b9a93", "dd37134f": "f993c19", "ce838c3e": "030c213"}


def bootstrap(manager: Manager) -> None:
    release = manager.loaded
    source = REVISIONS[release.name[:8]]
    archive = subprocess.check_output(["git", "archive", source, "runner"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(release, filter="data")
    (release / ".venv/bin").mkdir(parents=True)
    (release / ".venv/bin/python").symlink_to(sys.executable)
    for name in ("lib", "pyvenv.cfg"):
        (release / ".venv" / name).symlink_to(Path(sys.prefix) / name)
    (release / "generation.json").write_text(
        json.dumps(
            {
                "release": release.name,
                "authority": manager.host.owner.authority_hash(),
                "seal_sha256": seal(release),
            }
        )
    )


def historical_tick(manager: Manager, ordinary: bool = True) -> None:
    """Run the shipped delegate through its exec boundary in a private process."""
    code = """
import os,sys
from pathlib import Path
from runner.updates import enroll
path=Path(sys.argv[1])
calls=[]
def capture(exe: str, args: list[str]) -> None:
    calls.append((exe,args))
os.execv=capture
enroll.delegate_worker(path)
assert bool(calls) == (sys.argv[3]=='True'), calls
if calls:
    assert calls[0][0] == sys.argv[2]+'/.venv/bin/python'
    assert calls[0][1][1:] == ['-B','-E','-m','runner.updates.cli','tick','--enrollment',str(path)]
"""
    subprocess.run(
        [
            str(manager.loaded / ".venv/bin/python"),
            "-B",
            "-E",
            "-c",
            code,
            str(manager.host.live),
            str(manager.host.release),
            str(ordinary),
        ],
        cwd=manager.loaded,
        check=True,
        timeout=15,
    )


@pytest.fixture
def stock(bare_manager: Manager, monkeypatch: pytest.MonkeyPatch) -> Manager:
    manager = bare_manager
    bootstrap(manager)
    app = manager.host
    daemon = SimpleNamespace(
        config=Config.load(Path(app.owner.config)),
        config_path=app.release / "runner.yaml",
        generation=control.load_generation(app.release / "runner.yaml"),
        runner_id=app.owner.runner_id,
        discovery_task=None,
        tasks={},
        pending_results={},
        cancel_tasks={},
        sessions={},
        discovery={"agents": app.service.agent_rows, "errors": []},
        registered=True,
        inventory_changed=asyncio.Event(),
        _flush_pending=Mock(),
        boot_id="initial",
    )
    app.service.daemon = daemon

    async def status(transaction_id: str | None = None) -> dict:
        if transaction_id:
            result = await control.reserve(daemon, {"transaction": transaction_id})
        else:
            result = control.snapshot(daemon)
        return result | {"pid": 42}

    monkeypatch.setattr(app.service, "status", status)
    manager.drift = "dirty"
    return manager


@pytest.mark.parametrize("bare_manager", sorted(systemd.LEGACY), indirect=True)
async def test_dirty_manager_stock_delegation(stock: Manager) -> None:
    app = stock.host
    historical_tick(stock)
    original = app.live.read_bytes()
    decision = await issue(app)
    daemon = app.service.daemon
    daemon.sessions["old"] = {}

    async def close(key: str) -> None:
        assert blocked(app.root)
        daemon.sessions.pop(key)

    daemon.close_session = close
    await worker.tick(app.live)
    assert not daemon.sessions
    policy = delegated.read(app.root)
    assert policy.activation and policy.attempted == decision.id
    assert policy.restrictions["ticket-admin"] == AFTER + "\n" + OTHER
    assert not blocked(app.root) and not stock.reloads and not stock.dropin.exists()
    assert app.live.read_bytes() == original and not app.service.actions
    verify_generation(app.release, app.owner)
    historical_tick(stock)
    daemon.config = Config.load(Path(app.owner.config))
    control.load_policy(daemon)
    assert AFTER in load_instructions("ticket-admin", daemon.config.instruction_profiles).text
    await worker.tick(app.live)
    report = decisions.fetch.await_args.args[2]
    assert report["activation"] == policy.activation and report["base"] != decision.base
    assert delegated.read(app.root) == policy


@pytest.mark.parametrize("bare_manager", sorted(systemd.LEGACY), indirect=True)
async def test_interrupted_policy_delegates_and_restores(
    stock: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = stock.host
    await issue(app)
    original = delegated.Policy.write

    def interrupt(policy: delegated.Policy, root: Path) -> None:
        if policy.activation:
            raise Interrupted
        original(policy, root)

    with monkeypatch.context() as patch:
        patch.setattr(delegated.Policy, "write", interrupt)
        with pytest.raises(Interrupted):
            await worker.tick(app.live)
    assert blocked(app.root)
    save(app.live, replace(app.owner, enabled=False))
    historical_tick(stock)
    await worker.tick(app.live)
    assert not blocked(app.root) and not stock.reloads
    policy = delegated.read(app.root)
    assert not policy.activation and policy.restrictions["ticket-admin"] == BEFORE + "\n" + OTHER
    assert (
        BEFORE
        in load_instructions("ticket-admin", app.service.daemon.config.instruction_profiles).text
    )
    intent = Transaction(str(uuid4()), app.release.name, "d" * 64, app.owner.authority_hash())
    save(app.root / "transaction.json", intent)
    historical_tick(stock, False)
    assert transaction(app.root) == intent


@pytest.mark.parametrize(
    "drift", ["owner", "bootstrap", "pid", "pin", "cross", "override", "timer_override", "held"]
)
async def test_delegation_rechecks(stock: Manager, drift: str) -> None:
    app = stock.host
    decision = await issue(app)
    if drift == "owner":
        save(app.live, replace(app.owner, profiles={}))
    if drift == "bootstrap":
        (stock.loaded / "runner/updates/enroll.py").write_text("# edited")
    if drift == "pid":
        stock.drift = "pid"
    if drift == "pin":
        save(app.live, replace(app.owner, pin=app.release.name))
    if drift == "held":
        (app.root / "retry-status.json").write_text('{"blocked":"held"}')
    if drift == "cross":
        decisions.fetch.return_value = replace(decision, runner_id=str(uuid4()))
    if drift == "timer_override":
        directory = stock.directory / stock.service.replace(".service", ".timer.d")
        directory.mkdir()
        (directory / "owner.conf").write_text("[Timer]")
    if drift == "override":
        stock.dropin.parent.mkdir()
        (stock.dropin.parent / "owner.conf").write_text("[Service]")
    await worker.tick(app.live)
    assert delegated.read(app.root) is None and not stock.reloads and not app.service.actions


@pytest.mark.parametrize("drift", ["pin", "busy", "dropin", "floor"])
async def test_change_during_fetch(
    stock: Manager, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = stock.host
    decision = await issue(app)

    async def late(url: str, key: str, report: dict) -> decisions.Decision:
        if drift == "pin":
            save(app.live, replace(app.owner, pin=app.release.name))
        elif drift == "busy":
            app.service.daemon.tasks["active"] = True
        elif drift == "dropin":
            stock.dropin.parent.mkdir()
            stock.dropin.write_text("# owner")
        else:
            state = schedule(app.root)
            state.sequence += 1
            save(app.root / "schedule.json", state)
        return decision

    monkeypatch.setattr(decisions, "fetch", late)
    await worker.tick(app.live)
    assert not delegated.read(app.root) and not blocked(app.root)
    assert not stock.reloads and not app.service.actions


async def test_second_amendment_failed_ack_restores_first(
    stock: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = stock.host
    first = await issue(app)
    await worker.tick(app.live)
    decisions.fetch.return_value = None
    await worker.tick(app.live)
    base = decisions.fetch.await_args.args[2]["base"]
    second = replace(first, id=str(uuid4()), base=base, before=AFTER, after="Private only.")
    decisions.fetch.return_value = second
    status = app.service.status

    async def unreliable(transaction_id: str | None = None) -> dict:
        response = await status(transaction_id)
        if transaction_id:
            raise TimeoutError
        return response

    with monkeypatch.context() as patch:
        patch.setattr(app.service, "status", unreliable)
        await worker.tick(app.live)
        assert blocked(app.root)
        assert not delegated.read(app.root).activation
        with pytest.raises(TimeoutError):
            await worker.tick(app.live)
        assert blocked(app.root)
    await worker.tick(app.live)
    assert not blocked(app.root)
    restored = delegated.read(app.root)
    assert restored.restrictions["ticket-admin"] == AFTER + "\n" + OTHER
    assert restored.attempted == second.id and restored.activation is None
    await worker.tick(app.live)
    assert decisions.fetch.await_args.args[2]["base"] != second.base
    assert delegated.read(app.root) == restored


@pytest.mark.parametrize("damage", ["missing", "checksum", "permissions", "link", "binding"])
async def test_corrupt_policy_fails_closed(stock: Manager, damage: str) -> None:
    app = stock.host
    await issue(app)
    await worker.tick(app.live)
    path = app.root / delegated.FILE
    if damage == "binding":
        (app.root / delegated.BOUND).unlink()
    if damage == "missing":
        path.unlink()
    if damage == "checksum":
        path.write_text(path.read_text().replace(AFTER, "changed"))
    if damage == "permissions":
        path.chmod(0o644)
    if damage == "link":
        path.rename(app.root / "other")
        path.symlink_to(app.root / "other")
    assert blocked(app.root)
    with pytest.raises(UpdateError):
        control.load_policy(app.service.daemon)
    with pytest.raises(UpdateError):
        await worker.tick(app.live)
    assert not stock.reloads


async def test_pre_protocol_rollback_refused(stock: Manager) -> None:
    app = stock.host
    await issue(app)
    await worker.tick(app.live)
    old = app.release.parent / ("b" * 64)
    metadata = old / "generation.json"
    metadata.write_text(
        json.dumps(json.loads(metadata.read_text()) | {"authority": app.owner.authority_hash()})
    )
    with pytest.raises(UpdateError, match="delegated_policy_unsupported"):
        await engine.Engine(app.owner, app.service).apply(old.name)
    assert not app.service.actions and not blocked(app.root)


@pytest.mark.parametrize("bare_manager", sorted(systemd.LEGACY), indirect=True)
async def test_stable8_dirty_deferral_still_reaches_release_switch(stock: Manager) -> None:
    """Run Stable 8's poll, due discovery and release switch using an isolated manager."""
    app = stock.host
    old = app.release.parent / ("8" * 64)
    archive = subprocess.check_output(["git", "archive", "c4fc469", "runner"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(old, filter="data")
    source = """
import asyncio, json, os, sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from runner.updates import decisions, engine, systemd, worker
from runner.updates.integrity import seal
from runner.updates.models import Enrollment
from runner.updates.state import blocked, current, save, schedule, switch, transaction
root=Path(sys.argv[1])
live=root/'enrollment.json'
owner=Enrollment.load(live)
target=current(root)
old=Path.cwd()
metadata=json.loads((root/'releases'/target/'generation.json').read_text())
metadata.update(release=old.name,seal_sha256=seal(old))
(old/'generation.json').write_text(json.dumps(metadata))
switch(root, old.name)
state=schedule(root)
state.next_check=0
save(root/'schedule.json',state)
service='hivemake-update-'+owner.runner_id+'.service'
async def dirty(argv: list[str], timeout: int) -> str:
    assert argv[-1]=='*' and argv[2]=='show'
    return f'Id={service}\\nNeedDaemonReload=no\\nId=dbus.socket\\nNeedDaemonReload=yes\\nId=dbus.service\\nNeedDaemonReload=yes'
async def defer(runtime: engine.Engine, anchor: Path) -> None:
    await systemd.manager_dirty(service)
device=Mock()
device.binding=AsyncMock()
device.pid=AsyncMock(return_value='41')
device.recovery_anchor=AsyncMock(return_value=Path(sys.argv[2]))
device.service=AsyncMock()
async def status(*args) -> dict:
    selected=current(root)
    return dict(runner_id=owner.runner_id, idle=True, maintenance=blocked(root),pid=41,
        boot_id=selected, agents=dict(errors=[],agents=[{'ready':True}]),
        generation=json.loads((root/'releases'/selected/'generation.json').read_text()))
device.status=status
engine.Supervisor=Mock(return_value=device)
systemd.command=dirty
decisions.migrate_timer=defer
decisions.fetch=AsyncMock(side_effect=AssertionError('no network'))
worker.GitHub.discover=AsyncMock(return_value=None)
os.environ[decisions.OWNER_KEY_ENV]='hm_owner_fixture'
async def run() -> None:
    await worker.tick(live)
    assert json.loads((root/'policy-timer-status.json').read_text())['reason']=='policy_timer_manager_dirty'
    worker.GitHub.discover.assert_awaited_once()
    await engine.Engine(owner).apply(target)
    assert transaction(root).phase=='committed' and current(root)==target
asyncio.run(run())
"""
    subprocess.run(
        [sys.executable, "-B", "-E", "-c", source, str(app.root), str(stock.loaded)],
        cwd=old,
        check=True,
        timeout=15,
    )
    historical_tick(stock)
    assert transaction(app.root).previous == old.name
    await issue(app)
    assert transaction(app.root).previous == old.name
    await worker.tick(app.live)
    assert delegated.read(app.root).activation
    assert transaction(app.root).previous == app.release.name
    assert transaction(app.root).reason == "delegated_policy_floor"
    assert old.exists() and stock.loaded.exists() and not stock.reloads
    historical_tick(stock)
