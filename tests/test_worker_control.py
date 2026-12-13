"""Real local socket, adapter, and shell child. No remote services."""

import asyncio
import errno
import json
import os
import socket
import struct
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from aiohttp import web

from runner import upgrade_control, worker_control
from runner.daemon import create_control_app
from runner.manager import Manager, RunnerError
from runner.upgrade_state import UpgradePolicy
from runner.worker_control import peer_adapter


@pytest.fixture
async def control(manager: Manager, tmp_path: Path) -> AsyncIterator[Path]:
    if sys.platform != "linux":
        pytest.skip("Linux Unix peer credentials required")
    left, right = socket.socketpair()
    with left, right:
        try:
            os.close(left.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERPIDFD", 77)))
        except OSError as exc:
            if exc.errno == errno.ENOPROTOOPT:
                pytest.skip("kernel lacks SO_PEERPIDFD")
            raise
    root = manager.config.roots[0]
    profile = tmp_path / "admin.md"
    profile.write_text("Fixture admin")
    with (root / "agent.yaml").open("a") as file:
        file.write("runner:\n  instruction_profile: ticket-admin\n")
    manager.config = replace(
        manager.config,
        instruction_profiles={"ticket-admin": profile},
        auto_update=tmp_path / "updates",
        socket=tmp_path / "control.sock",
    )
    manager.runner_id = str(uuid4())
    manager.refresh()
    server = web.AppRunner(create_control_app(manager))
    await server.setup()
    try:
        await web.UnixSite(server, str(manager.config.socket)).start()
        (root / "probe.json").write_text(
            json.dumps(
                {
                    "socket": str(manager.config.socket),
                    "path": "/deployment/reserve",
                    "body": None,
                }
            )
        )
        yield root
    finally:
        await server.cleanup()


async def result(root: Path, step: int = 0) -> list:
    path = root / f"result-{step}"
    async with asyncio.timeout(5):
        while not path.exists():
            await asyncio.sleep(0.02)
    return json.loads(path.read_text())


async def test_auto_update_reservation(manager: Manager, control: Path) -> None:
    idle = manager.new_session("demo")
    run = await manager.dispatch(str(uuid4()), "demo", "maintenance_probe")
    status, proof = await result(control)
    assert status == 200
    assert proof == {
        "run_id": run["id"],
        "agent_id": "demo",
        "runner_id": manager.runner_id,
        "session_id": run["session_id"],
        "boot_id": manager.boot_id,
        "created_at": run["created_at"],
    }
    assert not manager.list_agents()["agents"][0]["ready"]
    with pytest.raises(RunnerError, match="runner_stopping"):
        await manager.dispatch(str(uuid4()), "demo", "another")
    with pytest.raises(RunnerError, match="runner_stopping"):
        manager.submit(idle["id"], "another")
    assert (await manager.dispatch(run["id"], "demo", "maintenance_probe"))["id"] == run["id"]
    transport = httpx.AsyncHTTPTransport(uds=str(manager.config.socket))
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        assert (await client.post("/deployment/reserve")).status_code == 403
        forged = await client.post("/deployment/reserve", json={"run_id": run["id"]})
        assert forged.status_code == 400
    (control / "continue-0").touch()
    assert await result(control, 1) == [status, proof]
    (control / "continue-1").touch()
    await manager.tasks[run["id"]]
    assert manager.deployment_run is None
    assert manager.list_agents()["agents"][0]["ready"]


async def test_interactive_session_denied(manager: Manager, control: Path) -> None:
    manager.submit(manager.new_session("demo")["id"], "maintenance_probe")
    assert (await result(control))[0] == 403
    assert manager.deployment_run is None
    (control / "continue-0").touch()
    (control / "continue-1").touch()
    await asyncio.gather(*manager.tasks.values())


async def test_conflicting_run_and_cancel(manager: Manager, control: Path) -> None:
    other = replace(manager.agents["demo"], id="other")
    manager.agents["other"] = other
    competing = await manager.dispatch(str(uuid4()), "other", "hang")
    run = await manager.dispatch(str(uuid4()), "demo", "maintenance_probe")
    assert (await result(control))[0] == 409
    assert manager.deployment_run is None
    manager.cancel(competing["id"])
    await manager.tasks[competing["id"]]
    await asyncio.gather(*manager.cancel_tasks.values())
    (control / "continue-0").touch()
    assert (await result(control, 1))[0] == 200
    (control / "continue-1").touch()
    manager.cancel(run["id"])
    await manager.tasks[run["id"]]
    assert manager.deployment_run is None


async def test_upgrade_from_worker(
    manager: Manager,
    control: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = control / "stage"
    for name in (".venv/bin/python", "runner/upgrade_control.py"):
        path = release / name
        path.parent.mkdir(parents=True)
        path.touch()
    manager.config_path = control / "runner.yaml"
    policy = UpgradePolicy("runner.service", control, control / "env", ("demo",))
    manager.config = replace(manager.config, auto_update=None, self_upgrade=policy)
    body = {"revision": "a" * 40, "release": str(release), "stage_logging": False}
    (control / "probe.json").write_text(
        json.dumps(
            {
                "socket": str(manager.config.socket),
                "path": "/maintenance",
                "body": body,
            }
        )
    )
    command = AsyncMock(
        side_effect=[
            body["revision"],
            "",
            "https://github.com/Really-Bad-Apps/hivemake-runner.git",
            str(os.getpid()),
        ]
    )
    monkeypatch.setattr(upgrade_control, "command", command)
    monkeypatch.setenv("HIVEMAKE_RUN_ID", "stale")
    monkeypatch.setenv("HIVEMAKE_RUNNER_SOCKET", "stale")
    inspect = await manager.dispatch(str(uuid4()), "demo", "inspect_profile")
    await manager.tasks[inspect["id"]]
    profile = json.loads(manager.get_run(inspect["id"])["response"].split(": ", 1)[1])
    assert profile["run_id"] is profile["runner_socket"] is None
    run = await manager.dispatch(str(uuid4()), "demo", "maintenance_probe")
    status, plan = await result(control)
    assert status == 202
    assert plan["run_id"] == run["id"]
    command.side_effect = [
        body["revision"],
        "",
        "https://github.com/Really-Bad-Apps/hivemake-runner.git",
        str(os.getpid()),
    ]
    (control / "continue-0").touch()
    assert await result(control, 1) == [status, plan]
    (control / "continue-1").touch()
    await manager.tasks[run["id"]]


def test_network_peer_denied() -> None:
    with socket.socket() as sock, pytest.raises(RunnerError, match="local_worker_required"):
        peer_adapter(sock)


def test_non_linux_denies_before_linux_socket_options(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = Mock(family=socket.AF_UNIX)
    monkeypatch.setattr(worker_control.sys, "platform", "darwin")
    with pytest.raises(RunnerError, match="local_worker_required"):
        peer_adapter(sock)
    sock.getsockopt.assert_not_called()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux credentials")
def test_missing_pidfd_denied() -> None:
    sock = Mock(family=socket.AF_UNIX)
    sock.getsockopt.side_effect = [
        struct.pack("iII", os.getpid(), os.geteuid(), 0),
        OSError(errno.ENOPROTOOPT, "unsupported"),
    ]
    with pytest.raises(RunnerError, match="worker_identity_unavailable"):
        peer_adapter(sock)


@pytest.mark.parametrize("record", [b"22 (other) S 1", b"11 (dead) Z 1", b"11 bad S 1"])
def test_invalid_process_record_denied(record: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_bytes", Mock(return_value=record))
    with pytest.raises(RunnerError):
        worker_control.parent(11)


def test_reparented_process_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = Mock(side_effect=[100002, os.getpid(), os.getpid(), 1])
    monkeypatch.setattr(worker_control, "parent", parent)
    with pytest.raises(RunnerError, match="ancestry"):
        worker_control.adapter_ancestor(100001)


async def test_updater_conflict_and_profile_guard(manager: Manager, control: Path) -> None:
    root = manager.config.auto_update
    root.mkdir()
    run = await manager.dispatch(str(uuid4()), "demo", "maintenance_probe")
    transaction = root / "transaction.json"
    transaction.write_text("unreadable")
    assert (await result(control))[0] == 409
    transaction.unlink()
    session = manager.sessions[run["session_id"]]
    session["agent"] = manager.agents["demo"] = replace(session["agent"], instruction_profile=None)
    (control / "continue-0").touch()
    assert (await result(control, 1))[0] == 403
    assert manager.deployment_run is None
    (control / "continue-1").touch()
    await manager.tasks[run["id"]]


async def test_stale_store_and_mismatched_session(manager: Manager, control: Path) -> None:
    run = await manager.dispatch(str(uuid4()), "demo", "maintenance_probe")
    manager.store.save({**run, "session_id": str(uuid4())})
    assert (await result(control))[0] == 409
    manager.store.save(run)
    session = manager.sessions[run["session_id"]]
    session["active_run"] = str(uuid4())
    (control / "continue-0").touch()
    assert (await result(control, 1))[0] == 403
    assert manager.deployment_run is None
    session["active_run"] = run["id"]
    (control / "continue-1").touch()
    await manager.tasks[run["id"]]
