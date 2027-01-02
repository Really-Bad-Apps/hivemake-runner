"""Only temporary unit files and a recording systemd manager. No host commands."""

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from test_auto_updates import manifest as manifest_fixture
from test_grants import Installation
from test_policy_decisions import app as app_fixture
from test_policy_decisions import host as host_fixture
from test_policy_decisions import issue
from test_policy_decisions import owner as owner_fixture

from runner.config import Config
from runner.updates import (
    bundle,
    control,
    decisions,
    enroll,
    retire_override,
    supervisor,
    systemd,
    worker,
)
from runner.updates.integrity import seal
from runner.updates.models import Enrollment, Manifest, UpdateError, canonical, digest
from runner.updates.state import (
    save,
    schedule,
)

app = app_fixture
owner = owner_fixture
host = host_fixture
manifest = manifest_fixture


# Every first release still installed on a Linux runner, with its source revision.
BOOTSTRAPS = {
    "bf89836c60305d2f669002d1de62e6c91e7e527058c461ba0b57ca0b75f33d85": "75b9a93",
    "dd37134f84583becc048d895be95cc262bdf2caa06378f555beebd98918d6f74": "f993c19",
    "ce838c3e0f40d6fd4b6cec8c0f00825519ad0dc3d7625024f094ad2d7314a13c": "030c213",
    "3c397bb60b7bb681aceb2436e85ea13b89c4241cf2eed3941645cd91be5edac6": "5f1cc4d",
}


def extract(release: Path, revision: str) -> None:
    """Install shipped runner code with a working interpreter."""
    archive = subprocess.check_output(["git", "archive", revision, "runner"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(release, filter="data")
    (release / ".venv/bin").mkdir(parents=True)
    (release / ".venv/bin/python").symlink_to(sys.executable)
    for name in ("lib", "pyvenv.cfg"):
        (release / ".venv" / name).symlink_to(Path(sys.prefix) / name)


def finish_generation(release: Path, owner: Enrollment) -> None:
    metadata = {"release": release.name, "authority": owner.authority_hash()}
    (release / "generation.json").write_text(json.dumps(metadata | {"seal_sha256": seal(release)}))


@dataclass
class Manager:
    """A user manager which changes its loaded updater only on daemon-reload."""

    host: Installation
    base: Path
    directory: Path
    loaded: Path
    loaded_dropins: str = ""
    reloads: int = 0
    drift: str = ""
    pending: list[str] = field(default_factory=list)

    @property
    def service(self) -> str:
        return f"hivemake-update-{self.host.owner.runner_id}.service"

    @property
    def dropin(self) -> Path:
        return self.directory / (self.service + ".d/90-hivemake-recovery.conf")

    def on_disk(self) -> str:
        return " ".join(str(path) for path in sorted(self.dropin.parent.glob("*.conf")))

    def reload(self) -> None:
        self.reloads += 1
        self.loaded_dropins = self.on_disk()
        source = self.dropin if self.dropin.exists() else self.directory / self.service
        for line in source.read_text().splitlines():
            if line.startswith("WorkingDirectory="):
                self.loaded = Path(line.split("=", 1)[1])

    async def run(self, argv: list[str], timeout: int, *, cwd: Path | None = None) -> str:
        if argv[0] != "systemctl":
            assert argv[0] == f"{self.base}/.venv/bin/python" and argv[-1] == "--help"
            return await bundle.command(argv, timeout, cwd=cwd)
        assert argv[1] == "--user"
        if argv[2:] == ["daemon-reload"]:
            self.reload()
            return ""
        assert argv[2] == "show"
        unit, names = argv[-1], argv[argv.index("-p") + 1].split(",")
        if unit == "*":
            units = {self.service: self.dirty(), "dbus.service": "no"}
            units.update(dict.fromkeys(self.pending, "yes"))
            return "\n\n".join(f"Id={key}\nNeedDaemonReload={units[key]}" for key in units)
        assert unit in {self.service, self.service.replace(".service", ".timer")}
        values = {"Id": unit, "FragmentPath": str(self.directory / unit), "LoadState": "loaded"}
        if unit.endswith(".timer"):
            active = "inactive" if self.drift == "inactive" else "active"
            values.update(ActiveState=active, Triggers=self.service, UnitFileState="enabled")
            values.update(DropInPaths="", NeedDaemonReload="no")
        else:
            values.update(self.worker())
        return "\n".join(f"{name}={values[name]}" for name in names)

    def dirty(self) -> str:
        return "yes" if self.on_disk() != self.loaded_dropins else "no"

    def worker(self) -> dict[str, str]:
        pid = 0 if self.drift == "pid" else os.getpid()
        expected = systemd.tick_command(self.host.owner, self.loaded)
        line = f"{{ path={self.loaded}/.venv/bin/python ; argv[]={expected} ; ignore_errors=no ; pid={pid} ; }}"
        if self.drift == "duplicate":
            line += " ; " + line
        if self.drift == "argv":
            line = line.replace(" tick ", " launch ")
        if self.drift == "executable":
            line = line.replace(f"path={self.loaded}", "path=/wrong")
        return {
            "Type": "oneshot",
            "WorkingDirectory": str(self.loaded),
            "ExecStart": line,
            "MainPID": str(pid),
            "DropInPaths": self.loaded_dropins,
            "NeedDaemonReload": self.dirty(),
        }


@pytest.fixture
def service_manager() -> dict[str, str]:
    return {}


def serve_policy(manager: Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer maintenance requests with the real control path."""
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


@pytest.fixture
def manager(
    host: Installation,
    manifest: Manifest,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Manager:
    old = host.root / "releases" / getattr(request, "param", next(iter(BOOTSTRAPS)))
    extract(old, BOOTSTRAPS[old.name])
    (host.root / "bootstrap.json").write_text(json.dumps({"release": old.name}))
    host.owner = replace(
        host.owner, keys={}, trust="github", feed="github://Really-Bad-Apps/hivemake-runner"
    )
    save(host.live, host.owner)
    finish_generation(old, host.owner)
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
    manager = Manager(host, old, directory, old)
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
    monkeypatch.setattr(retire_override, "command", manager.run)
    monkeypatch.setattr(decisions, "__file__", str(release / "runner/updates/decisions.py"))
    serve_policy(manager, monkeypatch)
    return manager


@pytest.mark.parametrize("manager", sorted(BOOTSTRAPS), indirect=True)
@pytest.mark.parametrize("pending", [[], ["dbus.service", "dbus.socket"]])
async def test_one_setup_for_every_bootstrap(manager: Manager, pending: list[str]) -> None:
    """Same units, same policy journal, no reload, whichever release came first."""
    app = manager.host
    manager.pending = pending
    await issue(app)
    reason = json.loads((app.root / "policy-timer-status.json").read_text())["reason"]
    assert reason == "delegated_recovery_verified"
    assert not manager.reloads and not app.service.actions
    assert not manager.dropin.parent.exists()
    assert not (app.root / "timer-recovery.json").exists()


@pytest.mark.parametrize(
    "drift",
    [
        "pid",
        "duplicate",
        "argv",
        "inactive",
        "executable",
        "override",
        "timer_override",
        "bootstrap",
        "interpreter",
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
    if drift == "timer_override":
        directory = manager.directory / manager.service.replace(".service", ".timer.d")
        directory.mkdir()
        (directory / "owner.conf").write_text("[Timer]\n")
    if drift == "bootstrap":
        (manager.base / "runner/updates/enroll.py").write_text("# edited")
    if drift == "interpreter":
        (manager.base / ".venv/bin/python").unlink()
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


def test_existing_owner_file_cannot_be_replaced(tmp_path: Path) -> None:
    path = tmp_path / "timer-recovery.json"
    path.write_text("owner")
    with pytest.raises(FileExistsError):
        systemd.publish(path, "replacement")
    assert path.read_text() == "owner"


@dataclass
class Reenrollment:
    """An account whose previous updates root was moved away, as on Bragi."""

    owner: Enrollment
    path: Path
    directory: Path
    bundle: Manifest

    @property
    def service(self) -> str:
        return f"hivemake-update-{self.owner.runner_id}.service"

    @property
    def dropin(self) -> Path:
        return self.directory / (self.service + ".d/90-hivemake-recovery.conf")

    def effective(self) -> dict[str, str]:
        """Apply drop-ins over the unit on disk, as a user manager does on reload."""
        values: dict[str, str] = {}
        files = [self.directory / self.service, *sorted(self.dropin.parent.glob("*.conf"))]
        for file in files:
            for line in file.read_text().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    values[key] = value
        return values

    def activate(self) -> None:
        """Install the generated updater units the way the documented procedure does."""
        for file in (Path(self.owner.root) / "units").glob("hivemake-update-*"):
            (self.directory / file.name).write_bytes(file.read_bytes())


@pytest.fixture
def reenrollment(
    owner: Enrollment, manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Reenrollment:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".config/systemd/user"
    directory.mkdir(parents=True)
    owner = replace(
        owner,
        root=str(tmp_path / "new-updates"),
        keys={},
        trust="github",
        feed="github://Really-Bad-Apps/hivemake-runner",
    )
    path = tmp_path / "owner-enrollment.json"
    save(path, owner)

    async def staged(archive: Path, bundle: Manifest, enrolled: Enrollment) -> Path:
        release = Path(enrolled.root) / "releases" / bundle.sha256
        (release / ".venv/bin").mkdir(parents=True)
        (release / ".venv/bin/python").touch(mode=0o700)
        return release

    monkeypatch.setattr(enroll, "validate_owner", Mock())
    monkeypatch.setattr(enroll, "accept", Mock())
    monkeypatch.setattr(
        enroll,
        "github_baseline",
        AsyncMock(return_value=enroll.Baseline(manifest, tmp_path / "bundle")),
    )
    monkeypatch.setattr(enroll, "stage", staged)
    return Reenrollment(owner, path, directory, manifest)


def retain_override(setup: Reenrollment, root: Path) -> None:
    previous = replace(setup.owner, root=str(root))
    setup.dropin.parent.mkdir(mode=0o700)
    systemd.publish(
        setup.dropin, retire_override.override(previous, root / "releases" / ("e" * 64))
    )


@pytest.mark.parametrize("changed_root", [True, False])
async def test_reenrollment_refuses_retained_recovery_override(
    reenrollment: Reenrollment, changed_root: bool
) -> None:
    setup = reenrollment
    root = Path(setup.owner.root)
    retain_override(setup, root.parent / "old-updates" if changed_root else root)
    original = setup.dropin.read_bytes()
    with pytest.raises(UpdateError, match="^existing_updater_override$"):
        await enroll.prepare(setup.path, None, None)
    # Refused before anything was created, downloaded or changed.
    assert not root.exists() and setup.dropin.read_bytes() == original
    enroll.github_baseline.assert_not_awaited()

    # The owner retires the file and repeats the same command.
    setup.dropin.unlink()
    await enroll.prepare(setup.path, None, None)
    setup.activate()
    release = root / "releases" / setup.bundle.sha256
    effective = setup.effective()
    assert effective["ExecStart"] == systemd.tick_command(setup.owner, release)
    assert effective["WorkingDirectory"] == str(release)
    assert os.access(effective["ExecStart"].split()[0], os.X_OK)


@pytest.mark.parametrize("kind", ["service", "timer", "dangling", "directory_link"])
async def test_reenrollment_preserves_custom_updater_override(
    reenrollment: Reenrollment, kind: str
) -> None:
    setup = reenrollment
    name = setup.service.replace(".service", ".timer") if kind == "timer" else setup.service
    overrides = setup.directory / (name + ".d")
    custom = overrides / "owner.conf"
    if kind == "directory_link":
        overrides.symlink_to(setup.directory.parent)
    else:
        overrides.mkdir()
    if kind == "dangling":
        custom.symlink_to("missing")
    elif kind != "directory_link":
        custom.write_text("[Service]\nNice=5\n")
    with pytest.raises(UpdateError, match="^existing_updater_override$"):
        await enroll.prepare(setup.path, None, None)
    assert not Path(setup.owner.root).exists()
    assert overrides.is_symlink() or custom.is_symlink() or "Nice=5" in custom.read_text()


async def test_enrollment_ignores_unrelated_overrides(reenrollment: Reenrollment) -> None:
    setup = reenrollment
    setup.dropin.parent.mkdir()
    for unit in (setup.owner.service, f"hivemake-update-{uuid4()}.service"):
        (setup.directory / (unit + ".d")).mkdir()
        (setup.directory / (unit + ".d/90-hivemake-recovery.conf")).write_text("[Service]\n")
    await enroll.prepare(setup.path, None, None)
    assert (Path(setup.owner.root) / "bootstrap.json").exists()
