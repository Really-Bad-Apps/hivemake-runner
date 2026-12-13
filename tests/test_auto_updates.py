"""Local-only signed-update contracts; no provider, production or real systemd calls."""

import asyncio
import base64
import io
import json
import os
import platform
import socket
import sys
import tarfile
import time
from collections import namedtuple
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import yaml
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from runner.daemon import create_control_app
from runner.manager import RunnerError
from runner.store import Store
from runner.updates import (
    bundle,
    cli,
    control,
    engine,
    enroll,
    payload,
    policies,
    retry,
    supervisor,
    worker,
)
from runner.updates.collector import Source, collect
from runner.updates.engine import Engine
from runner.updates.enroll import units
from runner.updates.integrity import seal, verify_generation
from runner.updates.manifest import accept, sign, trusted_keys, verify
from runner.updates.models import (
    Enrollment,
    FileEntry,
    Manifest,
    ProfileGrant,
    Receipt,
    Schedule,
    Transaction,
    UpdateError,
    canonical,
    digest,
)
from runner.updates.payload import check_source_pins
from runner.updates.policies import render_profile
from runner.updates.reports import aggregate, publish_local
from runner.updates.state import (
    blocked,
    current,
    installation_lock,
    public_status,
    receipt_snapshot,
    save,
    schedule,
    switch,
    transaction,
)

OLD = "a" * 64
NEW = "b" * 64


@pytest.fixture
def owner(tmp_path, config):
    config.state_dir.mkdir(exist_ok=True)
    root = tmp_path / "updates"
    root.mkdir()
    identity = str(uuid4())
    (config.state_dir / "identity.json").write_text(json.dumps({"id": identity}))
    path = tmp_path / "owner.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "roots": [str(p) for p in config.roots],
                "socket": str(config.socket),
                "state_dir": str(config.state_dir),
                "commands": {key: list(value) for key, value in config.commands.items()},
                "auto_update": str(root),
            }
        )
    )
    result = Enrollment(
        identity,
        str(root),
        str(path),
        digest(path.read_bytes()),
        str(config.state_dir),
        str(config.socket),
        "test-runner.service",
        os.getuid(),
        "https://releases.example/stable.json",
        "stable",
        {"test": "unused"},
        {},
        str(Path(sys.executable).resolve()),
        "/usr/bin/uv",
        "/usr/bin/node",
        enabled=True,
        same_account_trust_acknowledged=True,
    )
    # Test executable can be a symlink; Enrollment requires canonical paths.
    result = replace(result, python=str(Path(sys.executable).resolve()))
    for release in (OLD, NEW):
        directory = root / "releases" / release
        directory.mkdir(parents=True)
        (directory / "generation.json").write_text(
            json.dumps(
                {
                    "release": release,
                    "revision": release[:40],
                    "authority": result.authority_hash(),
                    "policy_hashes": {},
                    "policy_version": "1",
                    "state_format": 1,
                    "seal_sha256": seal(directory),
                }
            )
        )
    switch(root, OLD)
    save(root / "enrollment.json", result)
    save(root / "schedule.json", Schedule())
    return result


@pytest.fixture
def manifest():
    return Manifest(
        1,
        int(time.time()) + 86400,
        "stable",
        "a" * 40,
        f"{platform.system().lower()}-{platform.machine()}",
        "3.12",
        22,
        "https://releases.example/bundle.tar.gz",
        NEW,
        1,
        {"sample": FileEntry(digest(b"x"), 1)},
        "1",
        state_read=[1],
    )


@pytest.fixture
def signing_key():
    # Ephemeral test key, never published or provisioned to a host.
    return Ed25519PrivateKey.generate()


def key_map(key):
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return {"test": base64.b64encode(public).decode()}


def test_signature_tamper_unknown_key_and_replay(owner, manifest, signing_key):
    signed = sign(manifest, signing_key, "test")
    assert verify(signed, key_map(signing_key)) == manifest
    with pytest.raises(UpdateError, match="untrusted"):
        verify(signed, {})
    raw = json.loads(signed)
    raw["payload"] = base64.b64encode(canonical(asdict(replace(manifest, sequence=2)))).decode()
    with pytest.raises(UpdateError, match="untrusted"):
        verify(canonical(raw), key_map(signing_key))
    state = Schedule()
    accept(manifest, owner, state)
    accept(manifest, owner, state)
    with pytest.raises(UpdateError, match="replay"):
        accept(replace(manifest, policy_version="different"), owner, state)
    accept(replace(manifest, sequence=2), owner, state)
    with pytest.raises(UpdateError, match="replay"):
        accept(manifest, owner, state)


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("expires_at", 1, "expired"),
        ("channel", "beta", "channel"),
        ("platform", "unsupported", "platform"),
    ],
)
def test_manifest_compatibility(owner, manifest, field, value, reason):
    with pytest.raises(UpdateError, match=reason):
        accept(replace(manifest, **{field: value}), owner, Schedule())


@pytest.mark.parametrize(
    "data", [{"protocol": 2}, {"policy_schema": 2}, {"state_write": 2}, {"state_read": [2]}]
)
def test_incompatible_state_or_schema_never_installed(manifest, data):
    with pytest.raises(UpdateError, match="incompatible"):
        Manifest.parse({**asdict(manifest), **data})


def test_signed_key_rotation(owner, manifest, signing_key):
    replacement = Ed25519PrivateKey.generate()
    public = key_map(replacement)["test"]
    owner = replace(owner, keys=key_map(signing_key))
    rotation = replace(manifest, next_keys={"next": public})
    state = Schedule()
    accept(verify(sign(rotation, signing_key, "test"), owner.keys), owner, state)
    assert (
        verify(sign(replace(manifest, sequence=2), replacement, "next"), state.keys).sequence == 2
    )
    with pytest.raises(UpdateError, match="key_id_reuse"):
        accept(replace(manifest, sequence=3, next_keys={"test": public}), owner, state)


def test_policy_wording_updates_and_optional_capabilities():
    grant = ProfileGrant(
        ["inspect"], {"HOST": "local"}, "No production testing without specific consent."
    )
    document = {
        "schema": 1,
        "required": ["inspect"],
        "sections": [
            {"requires": ["inspect"], "text": "Inspect {{HOST}}; report evidence."},
            {"requires": ["deploy"], "text": "Deploy new services."},
        ],
    }
    first = render_profile(document, grant)
    assert "local" in first and "Deploy" not in first and grant.restrictions in first
    document["sections"][0]["text"] += " Include useful context."
    assert render_profile(document, grant) != first
    document["required"].append("deploy")
    with pytest.raises(UpdateError) as error:
        render_profile(document, grant)
    assert error.value.capabilities == ["deploy"]


def test_missing_policy_value_fails_closed():
    with pytest.raises(UpdateError, match="owner_value"):
        render_profile(
            {"schema": 1, "required": [], "sections": [{"requires": [], "text": "{{UNKNOWN}}"}]},
            ProfileGrant([], {}, "Restrictions"),
        )


def make_archive(tmp_path, manifest, name="sample", kind="file", target=""):
    path = tmp_path / "bundle.tar.gz"
    data = b"payload"
    member = tarfile.TarInfo(name)
    member.size = len(data)
    entry = FileEntry(digest(data), len(data))
    if kind == "link":
        member.type, member.linkname, member.size = tarfile.SYMTYPE, target, 0
        entry = FileEntry(digest(target.encode()), 0, link=target)
    with tarfile.open(path, "w:gz") as archive:
        archive.addfile(member, io.BytesIO(data) if kind == "file" else None)
    result = replace(
        manifest, sha256=bundle.file_hash(path), size=path.stat().st_size, files={name: entry}
    )
    return path, result


def test_archive_integrity_and_content(tmp_path, manifest):
    path, manifest = make_archive(tmp_path, manifest)
    destination = tmp_path / "release"
    destination.mkdir()
    bundle.extract(path, destination, manifest)
    assert (destination / "sample").read_bytes() == b"payload"
    with pytest.raises(UpdateError, match="checksum"):
        bundle.extract(path, destination, replace(manifest, sha256=OLD))


@pytest.mark.parametrize(
    "name,kind,target",
    [
        ("../escape", "file", ""),
        ("/absolute", "file", ""),
        ("sample", "link", "../../escape"),
        ("sample", "link", "/tmp/escape"),
    ],
)
def test_archive_path_escape(tmp_path, manifest, name, kind, target):
    path, manifest = make_archive(tmp_path, manifest, name, kind, target)
    destination = tmp_path / "release"
    destination.mkdir()
    with pytest.raises(UpdateError):
        bundle.extract(path, destination, manifest)
    assert not (tmp_path / "escape").exists()


def test_installation_lock_excludes_manual_and_auto_workers(owner):
    with installation_lock(owner):
        with pytest.raises(BlockingIOError):
            with installation_lock(owner):
                pytest.fail("second worker acquired lock")
    with installation_lock(owner):
        pass


def test_different_installations_have_independent_locks(owner, tmp_path):
    other_state = tmp_path / "other-state"
    other_state.mkdir()
    other = replace(owner, state=str(other_state), runner_id=str(uuid4()))
    with installation_lock(owner), installation_lock(other):
        pass


class FakeSupervisor:
    def __init__(self, owner):
        self.owner = owner
        self.boot = "initial"
        self.fail_candidate = False
        self.fail_all = False
        self.actions = []
        self.agent_rows = [{"id": "demo", "ready": True}]

    async def binding(self):
        pass

    async def pid(self):
        return "42"

    async def service(self, action):
        self.actions.append(action)
        if action == "start":
            self.boot = str(uuid4())

    async def status(self, transaction_id=None):
        root = Path(self.owner.root)
        generation = current(root)
        if self.fail_all or self.fail_candidate and generation == NEW:
            raise OSError("fixture startup failed")
        return {
            "runner_id": self.owner.runner_id,
            "boot_id": self.boot,
            "pid": 42,
            "generation": json.loads(
                (root / "releases" / generation / "generation.json").read_text()
            ),
            "maintenance": blocked(root),
            "idle": True,
            "agents": {"agents": self.agent_rows, "errors": []},
            "registered": False,
        }


async def test_atomic_update_keeps_sqlite_identity_and_owner_config(owner):
    root = Path(owner.root)
    db = Store(Path(owner.state) / "runs.sqlite3")
    record = {"id": str(uuid4()), "status": "completed", "prompt": "keep", "response": "result"}
    db.save(record)
    before = Path(owner.config).read_bytes()
    supervisor = FakeSupervisor(owner)
    await Engine(owner, supervisor).apply(NEW)
    assert current(root) == NEW and transaction(root).phase == "committed"
    assert not blocked(root) and supervisor.actions == ["stop", "start"]
    assert db.get(record["id"]) == record and Path(owner.config).read_bytes() == before
    assert json.loads((Path(owner.state) / "identity.json").read_text())["id"] == owner.runner_id
    db.close()


async def test_failed_start_rolls_back_without_rewinding_state(owner, monkeypatch):
    monkeypatch.setattr(engine, "STARTUP_SECONDS", 0.02)
    supervisor = FakeSupervisor(owner)
    supervisor.fail_candidate = True
    await Engine(owner, supervisor).apply(NEW)
    root = Path(owner.root)
    assert current(root) == OLD
    assert transaction(root).phase == "rolled_back"
    assert NEW in schedule(root).quarantined
    assert not blocked(root)


@pytest.mark.parametrize("phase", ["stopping", "switched", "verifying", "restoring"])
async def test_recovery_repeats_incomplete_switch_idempotently(owner, phase):
    root = Path(owner.root)
    intent = Transaction(
        str(uuid4()),
        OLD,
        NEW,
        owner.authority_hash(),
        phase,
        "initial",
        [{"id": "demo", "ready": True}],
    )
    save(root / "transaction.json", intent)
    switch(root, NEW)
    supervisor = FakeSupervisor(owner)
    job = Engine(owner, supervisor)
    await job.recover()
    assert current(root) == OLD and transaction(root).phase == "rolled_back"
    actions = list(supervisor.actions)
    await job.recover()
    assert supervisor.actions == actions


async def test_recovery_before_stop_releases_reservation_without_restart(owner):
    root = Path(owner.root)
    save(root / "transaction.json", Transaction(str(uuid4()), OLD, NEW, owner.authority_hash()))
    supervisor = FakeSupervisor(owner)
    await Engine(owner, supervisor).recover()
    assert transaction(root).phase == "deferred" and not supervisor.actions


async def test_rollback_failure_stays_closed_and_does_not_loop(owner, monkeypatch):
    monkeypatch.setattr(engine, "STARTUP_SECONDS", 0.02)
    root = Path(owner.root)
    intent = Transaction(str(uuid4()), OLD, NEW, owner.authority_hash(), "switched", "initial", [])
    save(root / "transaction.json", intent)
    supervisor = FakeSupervisor(owner)
    supervisor.fail_all = True
    job = Engine(owner, supervisor)
    await job.recover()
    assert transaction(root).phase == "needs_attention" and blocked(root)
    actions = list(supervisor.actions)
    await job.recover()
    assert supervisor.actions == actions


async def test_identity_mismatch_never_stops_service(owner):
    supervisor = FakeSupervisor(replace(owner, runner_id=str(uuid4())))
    await Engine(owner, supervisor).apply(NEW)
    assert not supervisor.actions
    assert transaction(Path(owner.root)).reason == "service_identity_mismatch"


async def test_owner_configuration_change_never_stops_service(owner):
    Path(owner.config).write_text("changed")
    supervisor = FakeSupervisor(owner)
    with pytest.raises(UpdateError, match="configuration_changed"):
        await Engine(owner, supervisor).apply(NEW)
    assert not supervisor.actions


async def test_automatic_reservation_blocks_every_new_admission(manager, config, tmp_path):
    root = tmp_path / "updates"
    root.mkdir()
    manager.config = replace(config, auto_update=root)
    existing = manager.new_session("demo")
    intent = Transaction(str(uuid4()), OLD, NEW, "a" * 64)
    save(root / "transaction.json", intent)
    with pytest.raises(RunnerError, match="runner_stopping"):
        manager.new_session("demo")
    with pytest.raises(RunnerError, match="runner_stopping"):
        manager.submit(existing["id"], "work")
    with pytest.raises(RunnerError, match="runner_stopping"):
        await manager.dispatch(str(uuid4()), "demo", "work")
    with pytest.raises(RunnerError, match="runner_stopping"):
        await manager.refresh_async()
    manager.runner_id = "fixture"
    status = await control.reserve(manager, {"transaction": intent.id})
    assert status["idle"] and not manager.sessions
    assert not manager.list_agents()["agents"][0]["ready"]


async def test_daily_schedule_offline_backoff_and_disabled_recovery(owner, monkeypatch):
    root = Path(owner.root)
    supervisor = FakeSupervisor(owner)

    def supervisor_factory(ignored):
        return supervisor

    monkeypatch.setattr(engine, "Supervisor", supervisor_factory)
    download = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(worker, "download", download)
    await worker.tick(root / "enrollment.json")
    assert download.await_count == 1
    assert 290 <= schedule(root).next_check - int(time.time()) <= 360
    assert public_status(root)["phase"] == "deferred"
    await worker.tick(root / "enrollment.json")
    assert download.await_count == 1
    save(root / "enrollment.json", replace(owner, enabled=False))
    save(root / "transaction.json", Transaction(str(uuid4()), OLD, NEW, owner.authority_hash()))
    await worker.tick(root / "enrollment.json")
    assert transaction(root).phase == "deferred" and download.await_count == 1


def test_dozens_of_hosts_produce_one_report_and_no_repeat_notifications(tmp_path):
    receipts = [
        Receipt(
            str(uuid4()),
            NEW,
            "blocked",
            "permission_expansion",
            1,
            required_capabilities=["deploy"],
        )
        for _ in range(40)
    ]
    reports = aggregate(receipts)
    assert len(reports) == 1 and len(reports[0].groups) == 1
    assert len(reports[0].groups[0].installations) == 40
    assert reports[0].groups[0].required_capabilities == ["deploy"]
    output = tmp_path / "report.json"
    assert len(publish_local(receipts, output)) == 1
    for receipt in receipts:
        receipt.updated_at += 10
    assert publish_local(receipts, output) == []
    receipts.append(Receipt(str(uuid4()), NEW, "committed", "", 20))
    assert publish_local(receipts, output) == []
    assert (
        len(
            publish_local(
                [replace(r, phase="needs_attention", reason="rollback_failed") for r in receipts],
                output,
            )
        )
        == 1
    )


def test_busy_offline_and_success_are_not_actionable():
    receipts = [
        Receipt(str(uuid4()), NEW, phase, "", 1) for phase in ("deferred", "committed", "enrolled")
    ]
    assert not aggregate(receipts)[0].actionable


async def test_bounded_drain_defers_without_cancelling_work(owner, monkeypatch):
    monkeypatch.setattr(engine, "DRAIN_SECONDS", 0.02)
    supervisor = FakeSupervisor(owner)
    original = supervisor.status

    async def busy_status(transaction_id=None):
        return {**await original(transaction_id), "idle": False}

    supervisor.status = busy_status
    await Engine(owner, supervisor).apply(NEW)
    assert not supervisor.actions
    assert transaction(Path(owner.root)).phase == "deferred"


async def test_disable_during_drain_prevents_stop(owner):
    root = Path(owner.root)
    supervisor = FakeSupervisor(owner)
    original = supervisor.status

    async def disabling_status(transaction_id=None):
        if transaction_id:
            save(root / "enrollment.json", replace(owner, enabled=False))
        return await original(transaction_id)

    supervisor.status = disabling_status
    await Engine(owner, supervisor).apply(NEW)
    assert not supervisor.actions
    assert transaction(root).reason == "owner_changed"


async def test_receipt_failure_after_commit_does_not_rollback(owner, monkeypatch):
    supervisor = FakeSupervisor(owner)
    job = Engine(owner, supervisor)

    def fail_receipt(intent):
        raise OSError("fixture storage unavailable")

    monkeypatch.setattr(job, "receipt", fail_receipt)
    with pytest.raises(OSError):
        await job.apply(NEW)
    assert current(Path(owner.root)) == NEW
    assert transaction(Path(owner.root)).phase == "committed"
    assert supervisor.actions == ["stop", "start"]


def test_corrupt_journal_closes_admission(owner):
    root = Path(owner.root)
    (root / "transaction.json").write_text("{broken")
    assert blocked(root)


def test_policy_resource_expansion_requires_explicit_owner_scope():
    grant = ProfileGrant(
        ["edit"], {}, "Stay within owner scope.", {"edit": ["/owned/service.conf"]}
    )
    document = {
        "schema": 1,
        "required": ["edit"],
        "resources": {"edit": ["/owned/service.conf"]},
        "sections": [{"requires": ["edit"], "text": "Edit the approved configuration."}],
    }
    assert "approved" in render_profile(document, grant)
    document["resources"]["edit"].append("/another/service.conf")
    with pytest.raises(UpdateError, match="permission_expansion"):
        render_profile(document, grant)


async def test_busy_check_does_not_fetch_release(owner, monkeypatch):
    supervisor = FakeSupervisor(owner)
    original = supervisor.status

    async def busy(transaction_id=None):
        return {**await original(transaction_id), "idle": False}

    supervisor.status = busy

    def factory(ignored):
        return supervisor

    monkeypatch.setattr(engine, "Supervisor", factory)
    download = AsyncMock()
    monkeypatch.setattr(worker, "download", download)
    await worker.tick(Path(owner.root) / "enrollment.json")
    download.assert_not_called()
    assert public_status(Path(owner.root))["reason"] == "busy"


async def test_pin_prevents_bundle_download(owner, manifest, signing_key, monkeypatch):
    owner = replace(owner, keys=key_map(signing_key), pin=OLD)
    root = Path(owner.root)
    save(root / "enrollment.json", owner)
    supervisor = FakeSupervisor(owner)

    def factory(ignored):
        return supervisor

    async def download(url, path, limit):
        assert url == owner.feed
        path.write_bytes(sign(manifest, signing_key, "test"))

    monkeypatch.setattr(engine, "Supervisor", factory)
    monkeypatch.setattr(worker, "download", download)
    await worker.tick(root / "enrollment.json")
    assert public_status(root)["reason"] == "owner_pin"
    assert current(root) == OLD and not supervisor.actions


def test_backoff_is_bounded_with_jitter():
    for failures in range(20):
        assert 86400 <= worker.next_delay(failures) <= 7 * 86400


async def test_stage_rejects_low_disk_before_creating_release(
    owner, manifest, tmp_path, monkeypatch
):
    root = Path(owner.root)
    candidate = "c" * 64
    monkeypatch.setattr(bundle, "prerequisites", AsyncMock())
    Disk = namedtuple("Disk", "total used free")

    def no_space(path):
        return Disk(10, 10, 0)

    monkeypatch.setattr(bundle.shutil, "disk_usage", no_space)
    with pytest.raises(UpdateError, match="disk_space"):
        await bundle.stage(tmp_path / "unused.tar.gz", replace(manifest, sha256=candidate), owner)
    assert not (root / "releases" / candidate).exists()


async def test_update_maintenance_is_unix_only(manager):
    app = create_control_app(manager)
    route = next(
        route
        for route in app.router.routes()
        if route.resource.canonical == "/update-maintenance" and route.method == "POST"
    )
    transport = Mock()
    transport.get_extra_info.return_value = SimpleNamespace(family=socket.AF_INET)
    request = SimpleNamespace(transport=transport, method="POST")
    with pytest.raises(RunnerError, match="local_socket_required"):
        await route.handler(request)


async def test_collector_reads_real_local_http_receipts_and_deduplicates(tmp_path):
    identity = str(uuid4())
    receipt = Receipt(
        identity, NEW, "blocked", "permission_expansion", 1, required_capabilities=["edit"]
    )

    async def receipts(request):
        return web.json_response(
            {"receipts": [{**asdict(receipt), "release": []}, asdict(receipt)]}
        )

    app = web.Application()
    app.router.add_get("/updates", receipts)
    server = web.AppRunner(app)
    await server.setup()
    site = web.TCPSite(server, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        source = Source(identity, f"http://127.0.0.1:{port}")
        output = tmp_path / "report.json"
        assert len(await collect([source], output)) == 1
        assert await collect([source], output) == []
        # Wrong runner at the URL cannot overwrite the expected installation's evidence.
        receipt.runner_id = str(uuid4())
        assert await collect([source], output) == []
    finally:
        await server.cleanup()


def test_key_rotation_can_revoke_old_key(owner, manifest, signing_key):
    replacement = Ed25519PrivateKey.generate()
    owner = replace(owner, keys=key_map(signing_key))
    rotation = replace(
        manifest, next_keys={"next": key_map(replacement)["test"]}, revoked_keys=["test"]
    )
    state = Schedule()
    accept(rotation, owner, state)
    assert set(trusted_keys(owner, state)) == {"next"}
    with pytest.raises(UpdateError, match="untrusted"):
        verify(sign(manifest, signing_key, "test"), trusted_keys(owner, state))
    with pytest.raises(UpdateError, match="removes_all"):
        accept(replace(manifest, sequence=2, revoked_keys=["next"]), owner, state)


async def test_corrupt_journal_is_reported_without_clearing_or_restart(owner, monkeypatch):
    root = Path(owner.root)
    (root / "transaction.json").write_text("broken")
    restart = AsyncMock()
    monkeypatch.setattr(engine.Supervisor, "service", restart)
    await worker.tick(root / "enrollment.json")
    assert (root / "transaction.json").read_text() == "broken"
    assert public_status(root)["reason"] == "journal_unreadable"
    assert blocked(root)
    restart.assert_not_called()


def test_prepared_units_are_independent_and_installation_scoped(owner):
    root = Path(owner.root)
    units(owner, root / "releases" / OLD)
    service = (root / "units" / ("hivemake-update-" + owner.runner_id + ".service")).read_text()
    assert "PartOf=" not in service and "BindsTo=" not in service
    assert "tick --enrollment " + str(root / "enrollment.json") in service
    timer = (root / "units" / ("hivemake-update-" + owner.runner_id + ".timer")).read_text()
    assert "OnStartupSec=15" in timer and "OnUnitInactiveSec=60" in timer
    override = (root / "units/90-hivemake-generation.conf").read_text()
    assert "launch --enrollment" in override


async def test_completed_generation_is_never_deleted_to_change_authority(
    owner, manifest, tmp_path, monkeypatch
):
    monkeypatch.setattr(bundle, "prerequisites", AsyncMock())
    root = Path(owner.root)
    previous = root / "releases" / NEW
    original = (previous / "generation.json").read_bytes()
    different = replace(owner, profiles={"new": ProfileGrant(["inspect"], {}, "Restrictions")})
    with pytest.raises(UpdateError, match="authority"):
        await bundle.stage(tmp_path / "unused", manifest, different)
    assert (previous / "generation.json").read_bytes() == original


def test_payload_source_pins_reject_missing_or_mismatched_wheels(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "public==1.2.3\nprivate @ git+https://example/repo.git@" + "a" * 40 + "\n"
    )
    wheels = {
        "public": "public==1.2.3 --hash=sha256:test",
        "private": "private==1 --hash=sha256:test",
    }
    provenance = {"private": "git+https://example/repo.git@" + "a" * 40}
    check_source_pins(tmp_path, wheels, provenance)
    with pytest.raises(UpdateError, match="provenance"):
        check_source_pins(tmp_path, wheels, {})
    with pytest.raises(UpdateError, match="version"):
        check_source_pins(
            tmp_path, {**wheels, "public": "public==2 --hash=sha256:test"}, provenance
        )


def test_bootstrap_delegates_normal_checks_but_owns_recovery(owner, monkeypatch):
    root = Path(owner.root)
    calls = []

    def execute(path, arguments):
        calls.append((path, arguments))

    monkeypatch.setattr(enroll.os, "execv", execute)
    monkeypatch.setattr(enroll.os, "chdir", Mock())
    enroll.delegate_worker(root / "enrollment.json", force=True)
    assert calls[0][0] == str(root / "releases" / OLD / ".venv/bin/python")
    assert calls[0][1][-1] == "--now"
    save(
        root / "transaction.json",
        Transaction(str(uuid4()), OLD, NEW, owner.authority_hash(), "switched"),
    )
    enroll.delegate_worker(root / "enrollment.json")
    assert len(calls) == 1


def test_admin_vendor_policy_preserves_explicit_owner_options():
    document = json.loads((Path(__file__).parents[1] / "policies/ticket-admin.json").read_text())
    markers = set(policies.MARKER.findall(document["sections"][0]["text"]))
    values = {name: "NONE" for name in markers}
    values.update(
        STAGING_PATHS="/owned/inert",
        CONTROL_PLANE_EXCEPTION="DISABLED",
        GIT_COMMIT_PERMISSION="NOT ALLOWED",
        GIT_PUSH_PERMISSION="NOT ALLOWED",
    )
    grant = ProfileGrant(["ticket-admin"], values, "Production tests require express consent.")
    result = render_profile(document, grant)
    assert (
        "Directories eligible for new non-secret staging files/directories: /owned/inert" in result
    )
    assert "Git commit permission: NOT ALLOWED" in result
    assert "HiveMake control-plane deployment exception: DISABLED" in result
    assert "{{" not in result


def test_unknown_journal_phase_cannot_reopen_admission(owner):
    root = Path(owner.root)
    intent = asdict(Transaction(str(uuid4()), OLD, NEW, owner.authority_hash()))
    intent["phase"] = "unexpected"
    (root / "transaction.json").write_text(json.dumps(intent))
    assert blocked(root)


def test_invalid_sequence_floor_is_not_reset():
    with pytest.raises(UpdateError, match="sequence_floor"):
        Schedule(sequence=10, sequence_digest="broken")


def test_corrected_release_supersedes_old_blocker_once(tmp_path):
    identity = str(uuid4())
    receipts = [Receipt(identity, OLD, "blocked", "permission_expansion", 1)]
    output = tmp_path / "report.json"
    assert len(publish_local(receipts, output)) == 1
    receipts.append(Receipt(identity, NEW, "committed", "", 2))
    changes = publish_local(receipts, output)
    assert len(changes) == 1 and changes[0].release == OLD and not changes[0].actionable
    assert changes[0].groups[0].phase == "superseded"
    assert publish_local(receipts, output) == []


def test_payload_excludes_ignored_source_and_adapter_credentials(tmp_path, monkeypatch):
    source = tmp_path / "source"
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "provenance.json").write_text("{}")
    for directory in ("runner", "policies", "adapters/node_modules"):
        (source / directory).mkdir(parents=True, exist_ok=True)
    (source / "runner/daemon.py").write_text("# reviewed source\n")
    (source / "runner/.env").write_text("SECRET=not-for-release")
    (source / "policies/read.json").write_text("{}")
    (source / "requirements.txt").write_text("")
    (source / "git-overrides.txt").write_text("")
    (source / "adapters/.npmrc").write_text("SECRET=not-for-release")
    for name in ("package.json", "package-lock.json", "node_modules/.package-lock.json"):
        (source / "adapters" / name).write_text("{}")

    def git_reply(argv, **kwargs):
        if "rev-parse" in argv:
            return SimpleNamespace(stdout="a" * 40)
        if "ls-files" in argv:
            return SimpleNamespace(stdout="runner/daemon.py\0policies/read.json\0")
        return SimpleNamespace(stdout="")

    def wheel_fixture(directory):
        return {}

    monkeypatch.setattr(payload.subprocess, "run", git_reply)
    monkeypatch.setattr(payload, "wheel_requirements", wheel_fixture)
    output = tmp_path / "payload"
    payload.assemble(source, wheels, output)
    assert (output / "runner/daemon.py").is_file()
    assert not (output / "runner/.env").exists()
    assert not (output / "adapters/.npmrc").exists()


def test_failed_rotation_does_not_mutate_trust_or_replay_floor(owner, manifest):
    state = Schedule()
    before = asdict(state)
    with pytest.raises(UpdateError, match="rotation_removes_all_keys"):
        accept(replace(manifest, revoked_keys=["test"]), owner, state)
    assert asdict(state) == before


def test_noncanonical_signed_json_rejected(manifest, signing_key):
    raw = json.dumps(asdict(manifest), indent=2).encode()
    envelope = canonical(
        {
            "key_id": "test",
            "payload": base64.b64encode(raw).decode(),
            "signature": base64.b64encode(signing_key.sign(raw)).decode(),
        }
    )
    with pytest.raises(UpdateError, match="noncanonical"):
        verify(envelope, key_map(signing_key))


@pytest.mark.parametrize(
    "name",
    ["generation.json", "generation-seal.json", "runner.yaml", "rendered/x", "node-bin/node"],
)
def test_receiver_rejects_reserved_bundle_paths(tmp_path, manifest, name):
    archive, contract = make_archive(tmp_path, manifest, name)
    target = tmp_path / "release"
    target.mkdir()
    with pytest.raises(UpdateError, match="unsafe_archive_path"):
        bundle.extract(archive, target, contract)


async def test_missing_schedule_never_resets_trust(owner, monkeypatch):
    root = Path(owner.root)
    (root / "schedule.json").unlink()
    download = AsyncMock()
    monkeypatch.setattr(worker, "download", download)
    await worker.tick(root / "enrollment.json")
    assert public_status(root)["reason"] == "schedule_unreadable"
    assert not (root / "schedule.json").exists()
    download.assert_not_called()


async def test_recovery_restores_service_even_when_schedule_is_corrupt(owner, monkeypatch):
    root = Path(owner.root)
    save(
        root / "transaction.json",
        Transaction(
            str(uuid4()),
            OLD,
            NEW,
            owner.authority_hash(),
            "switched",
            "initial",
            [{"id": "demo", "ready": True}],
        ),
    )
    switch(root, NEW)
    (root / "schedule.json").write_text("corrupt")
    supervisor = FakeSupervisor(owner)
    job = Engine(owner, supervisor)

    def existing_engine(enrollment):
        return job

    monkeypatch.setattr(worker, "Engine", existing_engine)
    await worker.tick(root / "enrollment.json")
    assert current(root) == OLD
    assert transaction(root).reason == "rollback_state_persistence_failed"
    assert blocked(root)
    actions = supervisor.actions.copy()
    await worker.tick(root / "enrollment.json")
    assert supervisor.actions == actions


async def test_cached_generation_revalidates_contract_content_and_prerequisites(
    owner, manifest, monkeypatch
):
    root = Path(owner.root)
    target = root / "releases" / NEW
    save(target / "manifest.json", manifest)
    metadata = json.loads((target / "generation.json").read_text())
    metadata["seal_sha256"] = seal(target)
    (target / "generation.json").write_text(json.dumps(metadata))
    prerequisites = AsyncMock()
    monkeypatch.setattr(bundle, "prerequisites", prerequisites)
    assert await bundle.stage(root / "unused", manifest, owner) == target
    prerequisites.assert_awaited_once()
    with pytest.raises(UpdateError, match="staged_manifest_mismatch"):
        await bundle.stage(root / "unused", replace(manifest, policy_version="2"), owner)
    (target / "injected.py").write_text("unexpected")
    with pytest.raises(UpdateError, match="generation_integrity_failed"):
        await bundle.stage(root / "unused", manifest, owner)


async def test_generation_parent_symlink_never_stages_outside_root(owner, manifest, tmp_path):
    root = Path(owner.root)
    outside = tmp_path / "outside"
    (root / "releases").rename(outside)
    (root / "releases").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UpdateError, match="generation_path_escape"):
        await bundle.stage(tmp_path / "unused", manifest, owner)
    assert (outside / OLD / "generation.json").exists()


def test_install_environment_cannot_override_locked_offline_install(monkeypatch):
    for key in ("UV_INDEX", "UV_NO_VERIFY_HASHES", "UV_PYTHON", "PIP_TARGET", "PYTHONPATH"):
        monkeypatch.setenv(key, "unsafe")
    monkeypatch.setenv("PATH", "/owner/provider/bin:/usr/bin")
    environment = bundle.command_environment()
    assert environment["PATH"] == "/owner/provider/bin:/usr/bin"
    assert environment["PYTHONDONTWRITEBYTECODE"] == "1"
    assert not any(
        key in environment
        for key in ("UV_INDEX", "UV_NO_VERIFY_HASHES", "UV_PYTHON", "PIP_TARGET", "PYTHONPATH")
    )


def test_generated_dropin_preserves_owner_path(owner):
    root = Path(owner.root)
    units(owner, root / "releases" / OLD)
    assert 'Environment="PATH=' not in (root / "units/90-hivemake-generation.conf").read_text()


async def test_wrong_service_binding_blocks_before_any_stop(owner):
    supervisor = FakeSupervisor(owner)

    async def wrong_binding():
        raise UpdateError("service_binding_changed")

    supervisor.binding = wrong_binding
    await Engine(owner, supervisor).apply(NEW)
    assert not supervisor.actions
    intent = transaction(Path(owner.root))
    assert intent.phase == "blocked" and intent.reason == "service_binding_changed"


async def test_systemd_binding_requires_exact_enrolled_launcher(owner, monkeypatch):
    root = Path(owner.root)
    (root / "bootstrap.json").write_text(json.dumps({"release": OLD}))
    expected = f"{root}/releases/{OLD}/.venv/bin/python -B -E -m runner.updates.cli launch --enrollment {root}/enrollment.json"
    command = AsyncMock(return_value=(
        f"WorkingDirectory={root}/releases/{OLD}\n"
        f"ExecStart={{ path={root}/releases/{OLD}/.venv/bin/python ; argv[]={expected} ; ignore_errors=no ; }}"
    ))
    monkeypatch.setattr(supervisor, "command", command)
    await engine.Supervisor(owner).binding()
    command.return_value = "{ path=/python ; argv[]=/python another-installation ; }"
    with pytest.raises(UpdateError, match="service_binding_changed"):
        await engine.Supervisor(owner).binding()


@pytest.mark.parametrize("boundary", ["draining", "stopping", "switched", "verifying", "committed"])
@pytest.mark.parametrize("trust", ["signed", "github"])
async def test_worker_interruption_at_actual_durable_writes(owner, monkeypatch, boundary, trust):
    class Interrupted(BaseException):
        pass

    root = Path(owner.root)
    if trust == "github":
        owner = replace(owner, feed="github://org/repo", keys={}, trust="github")
        save(root / "enrollment.json", owner)
        save(
            root / "schedule.json",
            Schedule(sequence=7, sequence_digest="c" * 64, source=owner.feed),
        )
        for release in (OLD, NEW):
            path = root / "releases" / release / "generation.json"
            data = json.loads(path.read_text())
            data["authority"] = owner.authority_hash()
            path.write_text(json.dumps(data))
    supervisor = FakeSupervisor(owner)
    job = Engine(owner, supervisor)
    original = job.record

    def interrupt_after_write(intent):
        original(intent)
        if intent.phase == boundary:
            raise Interrupted()

    monkeypatch.setattr(job, "record", interrupt_after_write)
    with pytest.raises(Interrupted):
        await job.apply(NEW)
    recovery = Engine(owner, supervisor)
    await recovery.recover()
    assert current(root) == (NEW if boundary == "committed" else OLD)
    expected = (
        "committed"
        if boundary == "committed"
        else "deferred"
        if boundary == "draining"
        else "rolled_back"
    )
    assert transaction(root).phase == expected
    actions = supervisor.actions.copy()
    await recovery.recover()
    assert supervisor.actions == actions
    if trust == "github":
        assert schedule(root).source == owner.feed and schedule(root).sequence == 7


def test_generation_seal_detects_changed_executable_mode(owner):
    directory = Path(owner.root) / "releases" / NEW
    executable = directory / "example"
    executable.write_text("code")
    executable.chmod(0o700)
    metadata = json.loads((directory / "generation.json").read_text())
    metadata["seal_sha256"] = seal(directory)
    (directory / "generation.json").write_text(json.dumps(metadata))
    verify_generation(directory, owner)
    executable.chmod(0o600)
    with pytest.raises(UpdateError, match="generation_integrity_failed"):
        verify_generation(directory, owner)


@pytest.mark.parametrize("value", ["inspect", ["private/path"], [True]])
def test_invalid_policy_capability_shapes_rejected(value):
    with pytest.raises(UpdateError, match="invalid_policy_capabilities"):
        render_profile(
            {"schema": 1, "required": value, "sections": []},
            ProfileGrant(["inspect"], {}, "Restrictions"),
        )


def test_large_receipt_snapshot_stays_within_collector_budget(owner):
    root = Path(owner.root)
    directory = root / "receipts"
    directory.mkdir()
    receipt = Receipt(
        owner.runner_id,
        NEW,
        "committed",
        "",
        1,
        policy_hashes={f"profile-{i}": OLD for i in range(1000)},
    )
    save(root / "status.json", receipt)
    for index in range(64):
        save(directory / f"{index:064x}.json", replace(receipt, release=f"{index:064x}"))
    result = receipt_snapshot(root)
    assert len(json.dumps(result).encode()) < 65536
    assert result["receipts"]
    assert len(json.loads((root / "status.json").read_text())["policy_hashes"]) == 1000


def test_cli_errors_do_not_print_configuration_secrets(owner, monkeypatch, capsys):
    sentinel = "private-secret-fixture"

    async def fail(args):
        raise ValueError(sentinel)

    monkeypatch.setattr(cli, "execute", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        ["updates", "status", "--enrollment", str(Path(owner.root) / "enrollment.json")],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    output = capsys.readouterr()
    assert sentinel not in output.out + output.err
    assert json.loads(output.out) == {"error": "ValueError"}


async def test_cached_generation_still_checks_runtime_prerequisites(owner, manifest, monkeypatch):
    prerequisites = AsyncMock(side_effect=UpdateError("runtime_prerequisite_mismatch"))
    monkeypatch.setattr(bundle, "prerequisites", prerequisites)
    with pytest.raises(UpdateError, match="runtime_prerequisite_mismatch"):
        await bundle.stage(Path(owner.root) / "unused", manifest, owner)


async def test_mismatched_source_revision_rejected_before_install(
    owner, manifest, monkeypatch, tmp_path
):
    contract = replace(manifest, sha256="c" * 64)
    monkeypatch.setattr(bundle, "prerequisites", AsyncMock())

    def wrong_source(archive, release, contract):
        (release / "source.json").write_text(json.dumps({"revision": "d" * 40}))

    monkeypatch.setattr(bundle, "extract", wrong_source)
    install = AsyncMock()
    monkeypatch.setattr(bundle, "command", install)
    with pytest.raises(UpdateError, match="source_revision_mismatch"):
        await bundle.stage(tmp_path / "unused", contract, owner)
    install.assert_not_called()


async def test_transient_retry_is_durable_and_observable(owner, monkeypatch, caplog):
    root = Path(owner.root)
    clock = 2000000000
    monkeypatch.setattr(time, "time", Mock(return_value=clock))
    monkeypatch.setattr(worker, "Engine", Mock(return_value=Engine(owner, FakeSupervisor(owner))))
    transfer = AsyncMock(side_effect=retry.RetryableError("github_rate_limited", 900))
    monkeypatch.setattr(worker, "download", transfer)
    caplog.set_level("INFO")
    await worker.tick(root / "enrollment.json")
    assert clock + 900 <= schedule(root).next_check <= clock + 960
    assert schedule(root).failures == 1
    assert not retry.load(root).blocked
    assert any(
        record.event == "retry_scheduled" and clock + 900 <= record.next_attempt <= clock + 960
        for record in caplog.records
        if record.message == "update_schedule"
    )
    caplog.clear()
    await worker.tick(root / "enrollment.json")
    assert transfer.await_count == 1
    assert not caplog.records
    monkeypatch.setattr(time, "time", Mock(return_value=clock + 961))
    await worker.tick(root / "enrollment.json")
    assert transfer.await_count == 2
    assert schedule(root).failures == 2


async def test_permanent_failure_stays_paused_until_explicit_recheck(owner, monkeypatch):
    root = Path(owner.root)
    monkeypatch.setattr(worker, "Engine", Mock(return_value=Engine(owner, FakeSupervisor(owner))))
    transfer = AsyncMock(side_effect=UpdateError("bundle_checksum_mismatch"))
    monkeypatch.setattr(worker, "download", transfer)
    await worker.tick(root / "enrollment.json")
    assert retry.load(root).blocked == "bundle_checksum_mismatch"
    state = schedule(root)
    state.next_check = 0
    save(root / "schedule.json", state)
    await worker.tick(root / "enrollment.json")
    assert transfer.await_count == 1
    await worker.tick(root / "enrollment.json", force=True)
    assert transfer.await_count == 2


def test_retry_policy_and_hourly_visibility(owner, monkeypatch, caplog):
    for failures in range(1, 100):
        assert 300 <= retry.transient_delay(failures) <= 3600
    monkeypatch.setattr(retry.time, "time", Mock(return_value=2000000000))
    assert retry.retry_after({"Retry-After": "120"}) == 120
    assert (
        retry.retry_after(
            {"Retry-After": "bad", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2000000300"}
        )
        == 300
    )
    assert retry.retry_after({"Retry-After": "Wed, 18 May 2033 03:35:00 GMT"}) == 100
    caplog.set_level("INFO")
    state = schedule(Path(owner.root))
    retry.observe(owner, state, "waiting")
    retry.observe(owner, state, "waiting")
    assert len(caplog.records) == 1
    monkeypatch.setattr(retry.time, "time", Mock(return_value=2000003600))
    retry.observe(owner, state, "waiting")
    assert len(caplog.records) == 2


@pytest.mark.parametrize("behavior", ["slow", "stall", "disconnect", "rate_limit"])
async def test_local_transfer_failure_cleanup(tmp_path, monkeypatch, behavior):
    async def handle(request):
        if behavior == "rate_limit":
            return web.Response(status=429, headers={"Retry-After": "600"})
        response = web.StreamResponse(headers={"Content-Length": "4"})
        await response.prepare(request)
        await response.write(b"ab")
        if behavior == "disconnect":
            request.transport.close()
            return response
        await asyncio.sleep(0.08 if behavior == "stall" else 0.005)
        if behavior != "stall":
            await response.write(b"cd")
        return response

    app = web.Application()
    app.router.add_get("/asset", handle)
    server = web.AppRunner(app)
    await server.setup()
    site = web.TCPSite(server, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    destination = tmp_path / "partial"
    original_timeout = bundle.aiohttp.ClientTimeout
    monkeypatch.setattr(bundle, "https_url", Mock())
    monkeypatch.setattr(
        bundle.aiohttp,
        "ClientTimeout",
        Mock(return_value=original_timeout(total=1, connect=0.2, sock_read=0.03)),
    )
    try:
        if behavior == "slow":
            await bundle.download(f"http://127.0.0.1:{port}/asset", destination, 4)
            assert destination.read_bytes() == b"abcd"
        else:
            with pytest.raises(
                (TimeoutError, bundle.aiohttp.ClientPayloadError, retry.RetryableError)
            ):
                await bundle.download(f"http://127.0.0.1:{port}/asset", destination, 4)
            assert not destination.exists()
    finally:
        await server.cleanup()


def test_tick_initializes_after_delegation_and_flushes(owner, monkeypatch):
    events = []

    def delegate(*args):
        events.append("delegate")

    def setup(**kwargs):
        assert kwargs == {"announce": False}
        events.append("setup")

    async def execute(args):
        events.append("execute")
        raise UpdateError("fixture_failure")

    def flush(**kwargs):
        events.append("flush")

    monkeypatch.setattr(
        sys, "argv", ["update", "tick", "--enrollment", str(Path(owner.root) / "enrollment.json")]
    )
    monkeypatch.setattr(cli, "load_environment", Mock())
    monkeypatch.setattr(cli, "delegate_worker", delegate)
    monkeypatch.setattr(cli, "setup_logging", setup)
    monkeypatch.setattr(cli, "execute", execute)
    monkeypatch.setattr(cli, "flush_logging", flush)
    with pytest.raises(SystemExit):
        cli.main()
    assert events == ["delegate", "setup", "execute", "flush"]
    assert public_status(Path(owner.root))["reason"] == "fixture_failure"
