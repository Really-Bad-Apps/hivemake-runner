"""Validate the enrolled user timer and its independent recovery service."""

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from .bundle import command
from .integrity import generation_path, sealed_worker, verify_generation
from .models import Enrollment, UpdateError, digest
from .state import current, schedule

# Archive SHA -> digest of shipped CLI, delegation, verification and journal code.
LEGACY = {
    "bf89836c60305d2f669002d1de62e6c91e7e527058c461ba0b57ca0b75f33d85": "4af56f9965fbaa090b456b1b6b9b95c29bdcc9e8fb9225fb8f5597822ed610ae",
    "dd37134f84583becc048d895be95cc262bdf2caa06378f555beebd98918d6f74": "572e8367b41f1e7a97e2a09274598b83dedc8dd725138162ba8781aeca695165",
    "ce838c3e0f40d6fd4b6cec8c0f00825519ad0dc3d7625024f094ad2d7314a13c": "29f4df2dfeba35e2183a1bff7ada8cf421661df92123b41b37f9c5001a570e8e",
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
    return parse_properties(raw, names)


def parse_properties(raw: str, names: str) -> dict[str, str]:
    lines = raw.splitlines()
    fields = dict(line.split("=", 1) for line in lines)
    if len(fields) != len(lines) or set(fields) != set(names.split(",")):
        raise UpdateError("systemd_properties_ambiguous")
    return fields


def retained(owner: Enrollment, release: Path) -> str:
    return json.dumps({"runner_id": owner.runner_id, "release": release.name}) + "\n"


def remember(owner: Enrollment, release: Path) -> None:
    record = Path(owner.root) / "timer-recovery.json"
    if record.exists() or record.is_symlink():
        check_file(record, retained(owner, release))
        return
    publish(record, retained(owner, release))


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
    """Create without replacement and keep every write relative to a checked directory."""
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if (
            not os.path.samestat(os.fstat(fd), path.parent.stat())
            or path.parent.resolve() != path.parent
        ):
            raise UpdateError("policy_timer_directory_changed")
        if path.suffix == ".conf" and (
            os.fstat(fd).st_uid != os.getuid() or os.fstat(fd).st_mode & 0o022
        ):
            raise UpdateError("policy_timer_directory_changed")
        temporary = ".recovery-" + secrets.token_hex(16)
        stage = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(stage, "wb") as stream:
                stream.write(content.encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=fd)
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
        timer_overrides = directory / (name + ".timer.d")
        if timer_overrides.is_symlink() or any(timer_overrides.glob("*.conf")):
            raise UpdateError("policy_timer_override_changed")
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
        if loaded.pid != str(os.getpid()):
            raise UpdateError("policy_timer_identity_changed")
        if release.name in schedule(root).quarantined:
            raise UpdateError("policy_timer_release_held")
        loaded.check_command(owner, worker, base)
        record = root / "timer-recovery.json"
        if record.exists() or record.is_symlink():
            if release.name in LEGACY:
                raise UpdateError("policy_timer_override_missing")
            check_file(record, retained(owner, release))
        elif release != base:
            # Crash between linking the override and recording it. Only the
            # current, verified generation can be adopted without a record.
            if current(root) != release.name:
                raise UpdateError("policy_timer_unrecorded")
            verify_generation(release, owner)
        return loaded

    def stock(self) -> bool:
        if self.dropin.exists() or self.dropin.is_symlink():
            return False
        modules = ("cli", "enroll", "integrity", "state", "models", "worker")
        if (
            self.release.name not in LEGACY
            or not sealed_worker(self.release, legacy=True)
            or digest(
                b"".join(
                    (self.release / "runner/updates" / (name + ".py")).read_bytes()
                    for name in modules
                )
            )
            != LEGACY[self.release.name]
        ):
            raise UpdateError("policy_delegate_unverified")
        return True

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
            if self.dropin.exists() or self.dropin.is_symlink():
                raise UpdateError("policy_timer_override_pending")
            if not worker["DropInPaths"] and worker["NeedDaemonReload"] == "no":
                return
        elif (
            base.name in LEGACY
            and worker["DropInPaths"] == str(self.dropin)
            and worker["NeedDaemonReload"] == "no"
        ):
            check_file(self.dropin, override(owner, self.release))
            return
        raise UpdateError("policy_timer_override_changed")
