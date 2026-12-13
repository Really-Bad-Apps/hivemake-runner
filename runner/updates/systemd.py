"""Validate the enrolled user timer and its independent recovery service."""

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..upgrade_state import atomic_write
from .bundle import command
from .integrity import generation_path, supports_recovery, verify_generation
from .models import Enrollment, UpdateError
from .state import schedule

# Published Linux bootstrap archive identities from the legacy fleet inventory.
LEGACY = {
    "bf89836c60305d2f669002d1de62e6c91e7e527058c461ba0b57ca0b75f33d85",
    "dd37134f84583becc048d895be95cc262bdf2caa06378f555beebd98918d6f74",
    "ce838c3e0f40d6fd4b6cec8c0f00825519ad0dc3d7625024f094ad2d7314a13c",
}


def systemd_units(owner: Enrollment, bootstrap: Path) -> dict[str, str]:
    root = Path(owner.root)
    worker = "hivemake-update-" + owner.runner_id
    invocation = f"{bootstrap}/.venv/bin/python -B -E -m runner.updates.cli"
    common = f"--enrollment {root}/enrollment.json"
    environment = f"EnvironmentFile={owner.environment}\n" if owner.environment else ""
    # No PartOf/BindsTo dependency on the runner: it must survive runner stop.
    return {
        worker + ".service": "[Unit]\nDescription=HiveMake independent update and recovery\n"
        "[Service]\nType=oneshot\nUMask=0077\n"
        f"WorkingDirectory={bootstrap}\n{environment}ExecStart={invocation} tick {common}\n"
        "TimeoutStartSec=1800\nKillMode=control-group\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n",
        worker + ".timer": "[Unit]\nDescription=HiveMake update recovery timer\n[Timer]\n"
        "OnStartupSec=15\nOnUnitInactiveSec=60\nAccuracySec=5\n"
        f"Unit={worker}.service\n[Install]\nWantedBy=timers.target\n",
        "90-hivemake-generation.conf": "[Service]\nExecStart=\n"
        f"ExecStart={invocation} launch {common}\nWorkingDirectory={bootstrap}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n",
    }


def tick_command(owner: Enrollment, release: Path) -> str:
    return (
        f"{release}/.venv/bin/python -B -E -m runner.updates.cli tick "
        f"--enrollment {owner.root}/enrollment.json"
    )


def override(owner: Enrollment, release: Path) -> str:
    return (
        f"[Service]\nWorkingDirectory={release}\nExecStart=\n"
        f"ExecStart={tick_command(owner, release)}\n"
    )


async def properties(unit: str, names: str) -> dict[str, str]:
    raw = await command(["systemctl", "--user", "show", "--all", "-p", names, unit], 10)
    return dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)


def retained(owner: Enrollment, release: Path) -> str:
    return json.dumps({"runner_id": owner.runner_id, "release": release.name}) + "\n"


def remember(owner: Enrollment, release: Path) -> None:
    record = Path(owner.root) / "timer-recovery.json"
    if record.exists() or record.is_symlink():
        check_file(record, retained(owner, release))
        return
    atomic_write(record, retained(owner, release))


def check_file(path: Path, content: str) -> None:
    if (
        path.resolve() != path
        or not path.is_file()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o022
        or path.read_bytes() != content.encode()
    ):
        raise UpdateError("policy_timer_unit_changed")


def publish(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    sync_directory(path.parent.parent)
    if path.parent.resolve() != path.parent or path.parent.stat().st_mode & 0o022:
        raise UpdateError("policy_timer_directory_changed")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".recovery-") as staged:
        staged.write(content.encode())
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)
    sync_directory(path.parent)


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Timer:
    release: Path
    dropin: Path
    pid: str

    @classmethod
    async def inspect(cls, owner: Enrollment) -> "Timer":
        root = Path(owner.root)
        base = generation_path(root, json.loads((root / "bootstrap.json").read_text())["release"])
        name = "hivemake-update-" + owner.runner_id
        directory = Path.home() / ".config/systemd/user"
        service = name + ".service"
        dropin = directory / (service + ".d/90-hivemake-recovery.conf")
        fields = "Id,LoadState,FragmentPath,DropInPaths,NeedDaemonReload"
        timer = await properties(name + ".timer", fields + ",ActiveState,UnitFileState,Triggers")
        worker = await properties(service, fields + ",Type,WorkingDirectory,ExecStart,MainPID")
        expected = systemd_units(owner, base)
        for unit, values in ((name + ".timer", timer), (service, worker)):
            path = directory / unit
            if (
                values["Id"] != unit
                or values["LoadState"] != "loaded"
                or values["FragmentPath"] != str(path)
            ):
                raise UpdateError("policy_timer_unit_changed")
            check_file(path, expected[unit])
        if (
            timer["ActiveState"] != "active"
            or timer["UnitFileState"] != "enabled"
            or timer["Triggers"] != service
            or timer["DropInPaths"]
            or timer["NeedDaemonReload"] != "no"
            or worker["Type"] != "oneshot"
        ):
            raise UpdateError("policy_timer_unavailable")
        release = generation_path(root, Path(worker["WorkingDirectory"]).name)
        loaded = cls(release, dropin, worker["MainPID"])
        loaded.check_command(owner, worker, base)
        record = root / "timer-recovery.json"
        if record.exists() or record.is_symlink():
            # An interrupted reload can leave the original command loaded.
            expected_release = loaded.pending(owner) if release.name in LEGACY else release
            check_file(record, retained(owner, expected_release))
        return loaded

    def pending(self, owner: Enrollment) -> Path:
        root = Path(owner.root)
        record = json.loads((root / "timer-recovery.json").read_text())
        target = generation_path(root, record["release"])
        check_file(self.dropin, override(owner, target))
        return target

    def check_command(self, owner: Enrollment, worker: dict[str, str], base: Path) -> None:
        expected = tick_command(owner, self.release)
        command_line = worker["ExecStart"]
        if (
            str(self.release) != worker["WorkingDirectory"]
            or command_line.count("argv[]=") != 1
            or not command_line.startswith(
                f"{{ path={self.release}/.venv/bin/python ; argv[]={expected} ; ignore_errors=no ;"
            )
        ):
            raise UpdateError("policy_timer_command_changed")
        if self.dropin.parent.resolve() != self.dropin.parent or (
            self.dropin.parent.exists()
            and (
                self.dropin.parent.stat().st_uid != owner.uid
                or self.dropin.parent.stat().st_mode & 0o022
            )
        ):
            raise UpdateError("policy_timer_directory_changed")
        # No other per-service overrides, including edits waiting for a reload.
        if any(path != self.dropin for path in self.dropin.parent.glob("*.conf")):
            raise UpdateError("policy_timer_override_changed")
        if self.release == base:
            if base.name not in LEGACY and (self.dropin.exists() or self.dropin.is_symlink()):
                raise UpdateError("policy_timer_override_changed")
            if not worker["DropInPaths"] and (
                worker["NeedDaemonReload"] == "no"
                or (base.name in LEGACY and self.dropin.is_file())
            ):
                return
        elif (
            base.name in LEGACY
            and worker["DropInPaths"] == str(self.dropin)
            and worker["NeedDaemonReload"] == "no"
        ):
            check_file(self.dropin, override(owner, self.release))
            return
        raise UpdateError("policy_timer_override_changed")

    async def install(self, owner: Enrollment, target: Path) -> None:
        # Never reload a manager with known pending changes to unrelated units.
        raw = await command(
            ["systemctl", "--user", "show", "--all", "-p", "Id,NeedDaemonReload", "*"], 15
        )
        service = "hivemake-update-" + owner.runner_id + ".service"
        dirty = set()
        seen = set()
        for block in raw.strip().split("\n\n"):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            seen.add(fields["Id"])
            if fields["NeedDaemonReload"] != "no":
                dirty.add(fields["Id"])
        if service not in seen or dirty - {service}:
            raise UpdateError("policy_timer_manager_dirty")
        if await Timer.inspect(owner) != self or self.pid != str(os.getpid()):
            raise UpdateError("policy_timer_identity_changed")
        path = self.dropin
        if (Path(owner.root) / "timer-recovery.json").exists():
            # A later runtime may have arrived during a reload outage. Keep the
            # already published recovery target, never repoint a managed file.
            target = self.pending(owner)
            verify_generation(target, owner)
            if target.name in schedule(Path(owner.root)).quarantined or not supports_recovery(
                target
            ):
                raise UpdateError("policy_timer_recovery_missing")
        content = override(owner, target)
        if path.exists() or path.is_symlink():
            check_file(path, content)  # Interrupted after publication. Retry only reload.
        else:
            if dirty:
                raise UpdateError("policy_timer_manager_dirty")
            publish(path, content)
        check_file(path, content)
        remember(owner, target)
        await command(["systemctl", "--user", "daemon-reload"], 30)
        if (await Timer.inspect(owner)).release != target:
            raise UpdateError("policy_timer_reload_pending")
