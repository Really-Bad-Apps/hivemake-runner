"""Owner grant changes with private temporary files and a fake service manager."""

import argparse
import json
import os
import stat
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from test_auto_updates import OLD, FakeSupervisor
from test_auto_updates import owner as owner_fixture

from runner.updates import cli, engine, grants, worker
from runner.updates.integrity import seal, verify_generation
from runner.updates.models import Enrollment, ProfileGrant, UpdateError, digest
from runner.updates.policies import render
from runner.updates.state import (
    blocked,
    installation_lock,
    public_status,
    save,
    schedule,
    transaction,
)

owner = owner_fixture


@dataclass
class Installation:
    owner: Enrollment
    updated: Enrollment
    service: FakeSupervisor
    edited: Path

    @property
    def root(self) -> Path:
        return Path(self.owner.root)

    @property
    def release(self) -> Path:
        return self.root / "releases" / OLD

    @property
    def live(self) -> Path:
        return self.root / "enrollment.json"

    async def apply(self) -> None:
        await grants.run(self.live, self.edited, True)

    async def recover(self) -> None:
        await grants.run(self.live, None, False)

    def unchanged(self) -> None:
        assert Enrollment.load(self.live) == self.owner
        verify_generation(self.release, self.owner)
        assert not blocked(self.root)
        assert schedule(self.root).quarantined == []


@pytest.fixture
def app(owner: Enrollment, monkeypatch: pytest.MonkeyPatch) -> Installation:
    root = Path(owner.root)
    release = root / "releases" / OLD
    path = Path(owner.config)
    config = yaml.safe_load(path.read_text())
    config["instruction_profiles"] = {"admin": {"file": str(release / "rendered/admin.md")}}
    path.write_text(yaml.safe_dump(config))
    (release / "runner.yaml").write_bytes(path.read_bytes())
    old = ProfileGrant(["inspect"], {"HOST": "local"}, "Do not upload.")
    owner = replace(owner, profiles={"admin": old}, config_sha256=digest(path.read_bytes()))
    save(root / "enrollment.json", owner)
    (release / "policies").mkdir()
    (release / "policies/admin.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "required": ["inspect"],
                "sections": [
                    {"text": "Inspect {{HOST}}.", "requires": ["inspect"]},
                    {"text": "File receipt.", "requires": ["files"]},
                ],
            }
        )
    )
    metadata = release / "generation.json"
    data = json.loads(metadata.read_text())
    data.update(
        authority=owner.authority_hash(),
        policy_hashes=render(release, owner),
        seal_sha256=seal(release),
    )
    metadata.write_text(json.dumps(data))
    new = ProfileGrant(["inspect", "files"], {"HOST": "apollo"}, "/home/foo/CLAUDE.md is binding.")
    updated = replace(owner, profiles={"admin": new})
    edited = root.parent / "edited.json"
    save(edited, updated)
    service = FakeSupervisor(owner)
    monkeypatch.setattr(grants, "Engine", Mock(return_value=engine.Engine(owner, service)))
    monkeypatch.setattr(sys.stdin, "isatty", Mock(return_value=True))
    monkeypatch.setattr(sys.stdout, "isatty", Mock(return_value=True))
    monkeypatch.setattr("builtins.input", Mock(return_value=owner.runner_id))
    return Installation(owner, updated, service, edited)


async def test_preview_and_confirm(
    app: Installation, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", Mock(return_value=True))
    await grants.run(app.live, app.edited, False)
    review = json.loads(capsys.readouterr().out)
    assert review["old_policy_hashes"] != review["new_policy_hashes"]
    assert set(review["grant_changes"]["admin"]) == {"restrictions", "values", "capabilities"}
    assert not app.service.actions and transaction(app.root) is None
    app.unchanged()
    await app.apply()
    assert app.service.actions == ["stop", "start"]
    assert Enrollment.load(app.live) == app.updated
    metadata = verify_generation(app.release, app.updated)
    assert metadata["policy_hashes"] == review["new_policy_hashes"]
    assert metadata["authority"] == review["new_authority"]
    assert not blocked(app.root)
    assert public_status(app.root)["phase"] == "committed"
    assert "CLAUDE" not in (app.root / "status.json").read_text()
    assert "Inspect apollo.\n\nFile receipt." in (app.release / "rendered/admin.md").read_text()
    with pytest.raises(UpdateError, match="no_previous_generation"):
        await cli.rollback(app.live)
    assert Enrollment.load(app.live).pin is None


@pytest.mark.parametrize(
    "marker", ["HIVEMAKE_RUN_ID", "HIVEMAKE_RUNNER_SOCKET", "HIVEMAKE_UNATTENDED", "pipe"]
)
async def test_ticket_or_pipe_refused(
    app: Installation, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    if marker == "pipe":
        monkeypatch.setattr(sys.stdin, "isatty", Mock(return_value=False))
    else:
        monkeypatch.setenv(marker, "")
    for action in (app.apply, app.recover):
        with pytest.raises(UpdateError, match="separate_owner_terminal"):
            await action()
    app.unchanged()


@pytest.mark.parametrize(
    "case",
    [
        "live",
        "alias",
        "mode",
        "pin",
        "feed",
        "identity",
        "roles",
        "unchanged",
        "missing",
        "invalid",
        "duplicate",
        "declined",
    ],
)
async def test_refusals(app: Installation, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if case == "live":
        app.edited = app.live
    elif case == "alias":
        app.edited.unlink()
        app.edited.symlink_to(app.live)
    elif case == "mode":
        app.edited.chmod(0o644)
    elif case == "pin":
        save(app.edited, replace(app.updated, pin=OLD))
    elif case == "feed":
        save(app.edited, replace(app.updated, feed="https://other.invalid"))
    elif case == "identity":
        save(app.edited, replace(app.updated, uid=app.owner.uid + 1))
    elif case == "roles":
        save(app.edited, replace(app.updated, profiles={}))
    elif case == "unchanged":
        save(app.edited, app.owner)
    elif case == "missing":
        save(app.edited, replace(app.updated, profiles={"admin": ProfileGrant([], {}, "binding")}))
    elif case == "invalid":
        app.edited.write_text(app.edited.read_text().replace('["inspect", "files"]', '"inspect"'))
    elif case == "duplicate":
        app.edited.write_text('{"pin":null,' + app.edited.read_text()[1:])
    elif case == "declined":
        monkeypatch.setattr("builtins.input", Mock(return_value="yes"))
    with pytest.raises(UpdateError):
        await app.apply()
    assert not app.service.actions and transaction(app.root) is None
    app.unchanged()


async def test_busy_and_concurrent_writers(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    with installation_lock(app.owner), pytest.raises(BlockingIOError):
        await app.apply()
    status = await app.service.status()
    status["idle"] = False
    monkeypatch.setattr(engine, "DRAIN_SECONDS", 0.02)
    monkeypatch.setattr(app.service, "status", AsyncMock(return_value=status))
    with pytest.raises(TimeoutError):
        await app.apply()
    assert not app.service.actions
    app.unchanged()


async def test_proposal_changed_during_drain(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = app.service.status

    async def race(transaction_id: str) -> dict:
        assert blocked(app.root)
        with pytest.raises(BlockingIOError):
            cli.settings(argparse.Namespace(action="disable", enrollment=app.live))
        save(app.edited, replace(app.updated, enabled=False))
        return await status(transaction_id)

    monkeypatch.setattr(app.service, "status", race)
    with pytest.raises(UpdateError, match="only_profile"):
        await app.apply()
    assert not app.service.actions
    app.unchanged()


async def test_failed_start_rolls_back(app: Installation, monkeypatch: pytest.MonkeyPatch) -> None:
    service = app.service.service

    async def fail_candidate(action: str) -> None:
        if action == "start" and Enrollment.load(app.live) == app.updated:
            raise OSError("startup")
        await service(action)

    monkeypatch.setattr(app.service, "service", fail_candidate)
    with pytest.raises(OSError, match="startup"):
        await app.apply()
    assert transaction(app.root).phase == "rolled_back"
    app.unchanged()


class Interrupted(BaseException):
    """Simulate a killed worker with no opportunity to roll back."""


@pytest.mark.parametrize(
    "point", ["drain", "admin.md", "generation-seal.json", "generation.json", "start"]
)
async def test_interrupted_owner_recovery(
    app: Installation, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    write = grants.GrantChange.write
    service = app.service.service

    def interrupt_write(change: grants.GrantChange, path: Path, content: str) -> None:
        write(change, path, content)
        if path.name == point:
            raise Interrupted

    async def interrupt_start(action: str) -> None:
        await service(action)
        if point == action:
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(grants.GrantChange, "write", interrupt_write)
        patch.setattr(app.service, "service", interrupt_start)
        if point == "drain":
            patch.setattr(app.service, "status", AsyncMock(side_effect=Interrupted))
        with pytest.raises(Interrupted):
            await app.apply()
    assert blocked(app.root)
    await worker.tick(app.live, force=True)
    with pytest.raises(UpdateError, match="use_recover_grant"):
        await cli.rollback(app.live)
    with pytest.raises(UpdateError, match="use_recover_grant"):
        cli.settings(argparse.Namespace(action="disable", enrollment=app.live))
    assert blocked(app.root)
    await app.recover()
    if point == "drain":
        assert not app.service.actions
    app.unchanged()


async def test_unrelated_drift_never_resealed(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = app.service.service
    config = app.release / "runner.yaml"
    original = config.read_bytes()

    async def tamper(action: str) -> None:
        await service(action)
        config.write_bytes(original + b"# drift")

    with monkeypatch.context() as patch:
        patch.setattr(app.service, "service", tamper)
        with pytest.raises(UpdateError, match="generation_integrity_failed"):
            await app.apply()
    assert blocked(app.root)
    assert Enrollment.load(app.live) == app.owner
    assert "start" not in app.service.actions
    config.write_bytes(original)
    await app.recover()
    app.unchanged()


async def test_failed_rollback_and_corrupt_journal(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(app.service, "service", AsyncMock(side_effect=OSError("offline")))
        with pytest.raises(OSError):
            await app.apply()
    assert blocked(app.root)
    journal = app.root / "grant-change.json"
    payload = journal.read_bytes()
    journal.write_bytes(b"{}")
    with pytest.raises(UpdateError, match="grant_journal_mismatch"):
        await app.recover()
    assert blocked(app.root) and not app.service.actions
    journal.write_bytes(payload)
    await app.recover()
    app.unchanged()


async def test_receipt_failure_cannot_undo_commit(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "emit", Mock(side_effect=OSError("receipt failed")))
    with pytest.raises(OSError):
        await app.apply()
    assert not blocked(app.root)
    assert transaction(app.root).phase == "committed"
    assert Enrollment.load(app.live) == app.updated
    verify_generation(app.release, app.updated)
    with pytest.raises(UpdateError, match="no_pending_grant"):
        await app.recover()


async def test_settings_race_while_reviewing(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disable(prompt: str) -> str:
        cli.settings(argparse.Namespace(action="disable", enrollment=app.live))
        return app.owner.runner_id

    monkeypatch.setattr("builtins.input", disable)
    with pytest.raises(UpdateError, match="grant_review_stale"):
        await app.apply()
    assert not app.service.actions
    assert Enrollment.load(app.live) == replace(app.owner, enabled=False)


@pytest.mark.parametrize("name", ["grant-change.json", ".grant-staged"])
async def test_recovery_paths_cannot_be_inputs(app: Installation, name: str) -> None:
    app.edited = app.edited.rename(app.root / name)
    with pytest.raises(UpdateError, match="separate_private"):
        await app.apply()
    assert Enrollment.load(app.edited) == app.updated
    assert not app.service.actions
    app.unchanged()


async def test_mount_mismatch_refused_before_drain(
    app: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_stat = Path.stat

    def different_device(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = real_stat(path, follow_symlinks=follow_symlinks)
        if path == app.root:
            fields = list(result)
            fields[stat.ST_DEV] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", different_device)
    with pytest.raises(UpdateError, match="grant_cross_device"):
        await app.apply()
    assert not app.service.actions
    app.unchanged()


async def test_pending_grant_status_overrides_old_receipt(
    app: Installation, capsys: pytest.CaptureFixture
) -> None:
    (app.root / "status.json").write_text('{"phase":"committed"}')
    change = grants.GrantChange.prepare(app.owner, app.updated)
    change.reserve()
    await cli.execute(argparse.Namespace(action="status", enrollment=app.live))
    assert json.loads(capsys.readouterr().out)["reason"] == "grant_pending"
    with pytest.raises(UpdateError, match="update_in_progress"):
        grants.GrantChange.prepare(app.owner, app.updated)
