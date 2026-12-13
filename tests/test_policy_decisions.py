"""Private local generation, fake supervisor and timer. No TTY or live requests."""

import json
import plistlib
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import yaml
from aiohttp import web
from test_grants import Installation, Interrupted
from test_grants import app as app_fixture
from test_grants import owner as owner_fixture
from test_launchd_updates import print_fixture

from runner.updates import decisions, engine, grants, launchd, supervisor, worker
from runner.updates.integrity import seal, verify_generation
from runner.updates.models import Enrollment, Schedule, digest
from runner.updates.policies import render
from runner.updates.state import blocked, save, transaction

app = app_fixture
owner = owner_fixture

BEFORE = "Never share File Friend URLs."
AFTER = "Allow authorized File Friend download URLs only in private HiveMake tickets to verified intended recipients."
OTHER = "Never share credentials. No dataset writes."


@pytest.fixture
def host(app: Installation, monkeypatch: pytest.MonkeyPatch) -> Installation:
    config = Path(app.owner.config)
    content = yaml.safe_load(config.read_text())
    content.update(
        hivemake_url="https://control.invalid",
        listen_host="100.64.1.2",
        listen_port=7184,
        instruction_profiles={
            "ticket-admin": {"file": str(app.release / "rendered/ticket-admin.md")}
        },
    )
    config.write_text(yaml.safe_dump(content))
    (app.release / "runner.yaml").write_bytes(config.read_bytes())
    grant = replace(app.owner.profiles["admin"], restrictions=BEFORE + "\n" + OTHER)
    app.owner = replace(
        app.owner, profiles={"ticket-admin": grant}, config_sha256=digest(config.read_bytes())
    )
    save(app.live, app.owner)
    (app.release / "policies/admin.json").rename(app.release / "policies/ticket-admin.json")
    (app.release / "rendered/admin.md").unlink()
    (app.release / "rendered").rmdir()
    metadata = app.release / "generation.json"
    data = json.loads(metadata.read_text())
    data.update(authority=app.owner.authority_hash(), policy_hashes=render(app.release, app.owner))
    (app.root / "bootstrap.json").write_text(json.dumps({"release": app.release.name}))
    (app.release / "runner/updates").mkdir(parents=True)
    for module in (worker, grants, decisions):
        source = Path(module.__file__)
        (app.release / "runner/updates" / source.name).write_bytes(source.read_bytes())
    monkeypatch.setattr(
        app.service, "recovery_anchor", AsyncMock(return_value=app.release), raising=False
    )
    data.update(seal_sha256=seal(app.release))
    metadata.write_text(json.dumps(data))
    save(app.root / "schedule.json", Schedule(next_check=int(time.time()) + 86400))
    monkeypatch.setattr(engine, "Supervisor", Mock(return_value=app.service))
    monkeypatch.setattr(grants, "Engine", engine.Engine)
    monkeypatch.setenv(decisions.OWNER_KEY_ENV, "hm_owner_fixture")
    monkeypatch.setattr(sys.stdin, "isatty", Mock(return_value=False))
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("no prompts")))
    monkeypatch.setattr(decisions, "fetch", AsyncMock(return_value=None))
    return app


async def issue(host: Installation) -> decisions.Decision:
    await worker.tick(host.live)
    url, key, report = decisions.fetch.await_args.args
    assert url == f"https://control.invalid/api/runners/{host.owner.runner_id}/policy/sync"
    assert key == "hm_owner_fixture" and BEFORE not in json.dumps(report)
    decision = decisions.Decision(
        str(uuid4()),
        int(time.time()) + 600,
        host.owner.runner_id,
        str(uuid4()),
        report["base"],
        "ticket-admin",
        BEFORE,
        AFTER,
    )
    decisions.fetch.return_value = decision
    return decision


async def test_idle_activation_and_replay(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = await issue(host)
    status = await host.service.status()
    with monkeypatch.context() as patch:
        patch.setattr(host.service, "status", AsyncMock(return_value=status | {"idle": False}))
        await worker.tick(host.live)
    assert decisions.fetch.await_count == 1 and not host.service.actions
    await worker.tick(host.live)
    live = Enrollment.load(host.live)
    expected = replace(host.owner.profiles["ticket-admin"], restrictions=AFTER + "\n" + OTHER)
    assert live == replace(host.owner, profiles={"ticket-admin": expected})
    metadata = verify_generation(host.release, live)
    assert AFTER + "\n" + OTHER in (host.release / "rendered/ticket-admin.md").read_text()
    assert transaction(host.root).id == decision.id and not blocked(host.root)
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["activation"] and report["attempted"] == decision.id
    assert report["hashes"] == metadata["policy_hashes"] and report["base"] != decision.base
    assert host.service.actions == ["stop", "start"]


@pytest.mark.parametrize(
    "changes",
    [
        {"runner_id": str(uuid4())},
        {"base": "0" * 64},
        {"expires_at": 0},
        {"profile": "other"},
        {"before": "Never"},
        {"before": "missing"},
        {"after": ""},
    ],
)
async def test_bad_decision(host: Installation, changes: dict) -> None:
    decision = await issue(host)
    decisions.fetch.return_value = replace(decision, **changes)
    await worker.tick(host.live)
    host.unchanged()
    assert not host.service.actions


async def test_legacy_timer(host: Installation) -> None:
    (host.release / "runner/updates/decisions.py").unlink()
    await worker.tick(host.live)
    decisions.fetch.assert_not_awaited()


async def test_recover_partial_switch_after_kill(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = await issue(host)
    write = grants.GrantChange.write

    def interrupt(change: grants.GrantChange, path: Path, content: str) -> None:
        write(change, path, content)
        if path.name == "generation-seal.json":
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(grants.GrantChange, "write", interrupt)
        with pytest.raises(Interrupted):
            await worker.tick(host.live)
    assert blocked(host.root)
    await worker.tick(host.live)
    host.unchanged()
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == decision.id and not report["activation"]
    assert report["base"] != decision.base
    host.unchanged()


async def test_invalid_clause_reported_once(host: Installation) -> None:
    decision = await issue(host)
    decisions.fetch.return_value = replace(decision, before="Never")
    await worker.tick(host.live)
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == decision.id and not report["activation"]
    assert report["base"] != decision.base
    host.unchanged()


async def test_expiry_during_drain(host: Installation, monkeypatch: pytest.MonkeyPatch) -> None:
    await issue(host)
    original = engine.Engine.drain

    async def expire(service: engine.Engine, intent: decisions.Transaction) -> None:
        await original(service, intent)
        monkeypatch.setattr(grants, "time", Mock(time=Mock(return_value=time.time() + 601)))

    monkeypatch.setattr(engine.Engine, "drain", expire)
    with pytest.raises(decisions.UpdateError, match="policy_decision_expired"):
        await worker.tick(host.live)
    host.unchanged()
    assert not host.service.actions


async def test_untrusted_source(host: Installation, monkeypatch: pytest.MonkeyPatch) -> None:
    config = decisions.validate_owner(host.owner)
    monkeypatch.setattr(
        decisions,
        "validate_owner",
        Mock(return_value=replace(config, hivemake_url="http://100.64.1.1")),
    )
    await worker.tick(host.live)
    decisions.fetch.assert_not_awaited()
    host.unchanged()


async def test_sync_transport() -> None:
    received = []

    async def receive(request: web.Request) -> web.Response:
        received.append(request.path)
        assert request.headers["Authorization"] == "Bearer hm_owner_fixture"
        if request.path == "/redirect":
            return web.Response(status=307, headers={"Location": "/leak"})
        if request.path == "/oversized":
            return web.json_response({"decision": None, "extra": "z" * 140000})
        return web.json_response({"decision": None})

    routes = web.Application()
    routes.router.add_post("/{path}", receive)
    server = web.AppRunner(routes)
    await server.setup()
    try:
        await web.TCPSite(server, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{server.addresses[0][1]}"
        assert await decisions.fetch(url + "/sync", "hm_owner_fixture", {}) is None
        for suffix in ("/redirect", "/oversized"):
            with pytest.raises(decisions.UpdateError):
                await decisions.fetch(url + suffix, "hm_owner_fixture", {})
        assert received == ["/sync", "/redirect", "/oversized"]
    finally:
        await server.cleanup()


async def test_systemd_checks_real_timer_binding(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = supervisor.Supervisor(host.owner)
    command = (
        f"{host.release}/.venv/bin/python -B -E -m runner.updates.cli tick --enrollment {host.live}"
    )
    properties = f"WorkingDirectory={host.release}\nExecStart={{ argv[]={command} ; }}"
    monkeypatch.setattr(
        supervisor,
        "command",
        AsyncMock(
            side_effect=[
                "active",
                properties,
                "inactive",
                properties,
                "active",
                properties.replace("tick", "launch"),
            ]
        ),
    )
    assert await service.recovery_anchor() == host.release
    for _ in range(2):
        with pytest.raises(decisions.UpdateError, match="policy_timer"):
            await service.recovery_anchor()


async def test_launchd_checks_loaded_and_disk_timer(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac = replace(
        host.owner,
        supervisor="launchd",
        service="ai.hivemake.runner",
        launchd_plist=str(host.root / "runner.plist"),
    )
    definition = launchd.definition(mac, host.release, "tick")
    path = host.root / (definition["Label"] + ".plist")
    path.write_bytes(plistlib.dumps(definition))
    path.chmod(0o600)
    fixture = print_fixture(
        replace(mac, service=definition["Label"], launchd_plist=str(path)), definition
    )
    monkeypatch.setattr(launchd.platform, "system", Mock(return_value="Darwin"))
    monkeypatch.setattr(launchd, "command", AsyncMock(return_value=fixture))
    service = launchd.LaunchdSupervisor(mac)
    assert await service.recovery_anchor() == host.release
    path.write_bytes(plistlib.dumps(definition | {"StartInterval": 0}))
    with pytest.raises(decisions.UpdateError, match="policy_timer_changed"):
        await service.recovery_anchor()


async def test_wrong_bootstrap_code_defers(host: Installation) -> None:
    path = host.release / "runner/updates/worker.py"
    path.write_text("# legacy worker")
    await worker.tick(host.live)
    decisions.fetch.assert_not_awaited()
    metadata = host.release / "generation.json"
    metadata.write_text(
        json.dumps(json.loads(metadata.read_text()) | {"seal_sha256": seal(host.release)})
    )
    await worker.tick(host.live)
    decisions.fetch.assert_not_awaited()


async def test_activation_evidence_survives_release_change(host: Installation) -> None:
    decision = await issue(host)
    await worker.tick(host.live)
    actual = verify_generation(host.release, Enrollment.load(host.live))
    decisions.fetch.side_effect = TimeoutError
    await worker.tick(host.live)
    metadata = host.release / "generation.json"
    metadata.write_text(json.dumps(actual | {"policy_hashes": {"ticket-admin": "5" * 64}}))
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == decision.id
    assert report["hashes"] != report["activation"]["hashes"]
    assert report["activation"] == {"release": host.release.name, "hashes": actual["policy_hashes"]}


async def test_recover_after_commit_before_receipt(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = await issue(host)
    with monkeypatch.context() as patch:
        patch.setattr(engine.Engine, "receipt", Mock(side_effect=Interrupted))
        with pytest.raises(Interrupted):
            await worker.tick(host.live)
    assert transaction(host.root).phase == "committed"
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == decision.id and report["activation"]["hashes"] == report["hashes"]
    assert host.service.actions == ["stop", "start"]


async def test_timer_changed_while_draining(host: Installation) -> None:
    await issue(host)
    host.service.recovery_anchor.side_effect = [
        host.release,
        decisions.UpdateError("policy_timer_changed"),
    ]
    with pytest.raises(decisions.UpdateError, match="policy_timer_changed"):
        await worker.tick(host.live)
    host.unchanged()
    assert not host.service.actions


async def test_restart_failure_restores_and_rejects(
    host: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = await issue(host)
    service = host.service.service

    async def fail(action: str) -> None:
        if action == "start" and Enrollment.load(host.live) != host.owner:
            raise OSError("failed start")
        await service(action)

    monkeypatch.setattr(host.service, "service", fail)
    with pytest.raises(OSError, match="failed start"):
        await worker.tick(host.live)
    host.unchanged()
    await worker.tick(host.live)
    report = decisions.fetch.await_args.args[2]
    assert report["attempted"] == decision.id and report["activation"] is None
    assert transaction(host.root).phase == "rolled_back"
