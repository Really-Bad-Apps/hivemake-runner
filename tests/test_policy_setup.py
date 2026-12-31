"""No real hosts. Exercise the setup journal across updater and daemon boundaries."""

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_auto_updates import NEW, OLD, FakeSupervisor
from test_auto_updates import owner as owner
from test_launchd_updates import mac as mac

from runner import policy_setup
from runner.build_info import RunningBuild
from runner.store import Store
from runner.updates import engine
from runner.updates.state import current, save, transaction


def offer(manager: Any) -> dict:
    manager.runner_id = str(uuid4())
    manager.running_build = RunningBuild("a" * 40, "b" * 64, 17, "linux", "stable")
    manager.config.state_dir.chmod(0o700)
    return dict(
        id=str(uuid4()),
        owner=str(uuid4()),
        runner=manager.runner_id,
        key=str(uuid4()),
        expires=int(time.time()) + 90,
    )


def staged(challenge: dict) -> dict:
    return dict(
        id=challenge["runner"],
        setup_state="setting_up",
        dispatch_lease=dict(
            protocol=1,
            runner=challenge["runner"],
            owner=challenge["owner"],
            enrollment=challenge["id"],
            machine="machine",
            targets={},
            secret="a" * 64,
            expires=int(time.time()) + 75,
        ),
    )


async def test_only_idle_and_matching_abort_can_restore_local(manager: Any) -> None:
    challenge = offer(manager)
    manager.busy["demo"] = "busy"
    policy_setup.begin(manager, challenge)
    assert not policy_setup.read(manager.store.db)
    manager.busy.clear()
    policy_setup.begin(manager, challenge)
    policy_setup.accept(manager, {}, staged(challenge))
    assert manager.store.require_dispatch_auth(False)
    with pytest.raises(KeyError):
        policy_setup.accept(manager, {}, dict(id=manager.runner_id, aborted=str(uuid4())))
    assert manager.authenticated_dispatch
    policy_setup.accept(manager, {}, dict(id=manager.runner_id, aborted=challenge["id"]))
    assert not policy_setup.read(manager.store.db)
    assert not manager.authenticated_dispatch and not manager.store.require_dispatch_auth(False)


async def test_failed_local_transaction_cannot_latch(manager: Any) -> None:
    challenge = offer(manager)
    policy_setup.begin(manager, challenge)
    db = manager.store.db
    db.execute("""CREATE TRIGGER fail_latch BEFORE INSERT ON policy_setup
                  BEGIN SELECT RAISE(ABORT,'injected'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        policy_setup.accept(manager, {}, staged(challenge))
    assert policy_setup.read(db)["phase"] == "prepare"
    assert not manager.authenticated_dispatch and not manager.store.require_dispatch_auth(False)


@pytest.mark.parametrize("platform", ["owner", "mac"])
@pytest.mark.parametrize("rollback", [True, False])
async def test_update_preserves_setup(
    platform: str, rollback: bool, request: Any, monkeypatch: Any
) -> None:
    installation = request.getfixturevalue(platform)
    if platform == "mac":
        save(Path(installation.root) / "enrollment.json", installation)
        # The launchd fixture changes the owner identity after the base fixture
        # creates its synthetic Linux generations. Seal both for this supervisor.
    for sequence, name in enumerate((OLD, NEW), start=17):
        manifest = Path(installation.root) / "releases" / name / "generation.json"
        metadata = json.loads(manifest.read_text())
        metadata["sequence"] = sequence
        metadata["authority"] = installation.authority_hash()
        manifest.write_text(json.dumps(metadata))
    path = Path(installation.state) / "runs.sqlite3"
    store = Store(path)
    record = dict(id=str(uuid4()), phase="ready", counter=3, private="local-synthetic")
    with store.db:
        policy_setup.save(store.db, record)
    store.require_dispatch_auth(True)
    store.close()
    identity = (path.parent / "identity.json").read_bytes()
    config = Path(installation.config).read_bytes()
    service = FakeSupervisor(installation)
    service.fail_candidate = rollback
    monkeypatch.setattr(engine, "STARTUP_SECONDS", 0.03)
    await engine.Engine(installation, service).apply(NEW)
    assert current(Path(installation.root)) == (OLD if rollback else NEW)
    assert transaction(Path(installation.root)).phase == (
        "rolled_back" if rollback else "committed"
    )
    assert (await service.status())["generation"]["sequence"] == (17 if rollback else 18)
    assert (path.parent / "identity.json").read_bytes() == identity
    assert Path(installation.config).read_bytes() == config
    reopened = Store(path)
    assert policy_setup.read(reopened.db) == record and reopened.require_dispatch_auth(False)
    reopened.close()
