"""Validate the enrolled user timer and its independent recovery service."""

import json
import os
import secrets
from pathlib import Path

from .bundle import command
from .integrity import generation_path, sealed_worker
from .models import Enrollment, UpdateError
from .state import schedule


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


def user_units() -> Path:
    return Path.home() / ".config/systemd/user"


def has_overrides(owner: Enrollment) -> bool:
    """Every Linux updater runs its generated units exactly, without drop-ins."""
    for suffix in (".service.d", ".timer.d"):
        overrides = user_units() / ("hivemake-update-" + owner.runner_id + suffix)
        if overrides.is_symlink() or any(overrides.glob("*.conf")):
            return True
    return False


async def properties(unit: str, names: str) -> dict[str, str]:
    raw = await command(["systemctl", "--user", "show", "--all", "-p", names, unit], 10)
    return parse_properties(raw, names)


def parse_properties(raw: str, names: str) -> dict[str, str]:
    lines = raw.splitlines()
    fields = dict(line.split("=", 1) for line in lines)
    if len(fields) != len(lines) or set(fields) != set(names.split(",")):
        raise UpdateError("systemd_properties_ambiguous")
    return fields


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


def bootstrap(owner: Enrollment) -> Path:
    root = Path(owner.root)
    return generation_path(root, json.loads((root / "bootstrap.json").read_text())["release"])


async def inspect_timer(owner: Enrollment) -> Path:
    """Verify the loaded and installed timer, and return the bootstrap release it runs."""
    base = bootstrap(owner)
    name = "hivemake-update-" + owner.runner_id
    service = name + ".service"
    fields = "Id,LoadState,FragmentPath,DropInPaths,NeedDaemonReload"
    timer = await properties(name + ".timer", fields + ",ActiveState,UnitFileState,Triggers")
    worker = await properties(service, fields + ",Type,WorkingDirectory,ExecStart,MainPID")
    expected = systemd_units(owner, base)
    for unit, values in ((name + ".timer", timer), (service, worker)):
        path = user_units() / unit
        if (
            values["Id"] != unit
            or values["LoadState"] != "loaded"
            or values["FragmentPath"] != str(path)
        ):
            raise UpdateError("policy_timer_unit_changed")
        check_file(path, expected[unit])
    if has_overrides(owner) or timer["DropInPaths"] or worker["DropInPaths"]:
        raise UpdateError("policy_timer_override_changed")
    if timer["NeedDaemonReload"] != "no" or worker["NeedDaemonReload"] != "no":
        raise UpdateError("policy_timer_reload_pending")
    if (
        timer["ActiveState"] != "active"
        or timer["UnitFileState"] != "enabled"
        or timer["Triggers"] != service
        or worker["Type"] != "oneshot"
    ):
        raise UpdateError("policy_timer_unavailable")
    if worker["MainPID"] != str(os.getpid()):
        raise UpdateError("policy_timer_identity_changed")
    command_line = worker["ExecStart"]
    if (
        worker["WorkingDirectory"] != str(base)
        or command_line.count("argv[]=") != 1
        or not command_line.startswith(
            f"{{ path={base}/.venv/bin/python ; argv[]={tick_command(owner, base)} ; "
            "ignore_errors=no ;"
        )
    ):
        raise UpdateError("policy_timer_command_changed")
    if base.name in schedule(Path(owner.root)).quarantined:
        raise UpdateError("policy_timer_release_held")
    if not sealed_worker(base):
        raise UpdateError("policy_delegate_unverified")
    return base
