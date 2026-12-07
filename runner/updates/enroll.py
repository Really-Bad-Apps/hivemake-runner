"""Prepare explicit owner enrollment; never install units or restart a host."""

import json
import os
import secrets
import time
from pathlib import Path

from ..upgrade_state import atomic_write, read_plan
from .bundle import stage, validate_owner
from .integrity import generation_path, verify_generation
from .manifest import accept, verify
from .models import ACTIVE, Enrollment, Receipt, Schedule, UpdateError
from .state import current, emit, installation_lock, save, switch, transaction


def units(owner: Enrollment, bootstrap: Path) -> None:
    root = Path(owner.root)
    directory = root / "units"
    directory.mkdir(mode=0o700, exist_ok=True)
    worker = "hivemake-update-" + owner.runner_id
    invocation = f"{bootstrap}/.venv/bin/python -B -E -m runner.updates.cli"
    common = f"--enrollment {root}/enrollment.json"
    environment = f"EnvironmentFile={owner.environment}\n" if owner.environment else ""
    # No PartOf/BindsTo dependency on the runner: it must survive runner stop.
    atomic_write(
        directory / (worker + ".service"),
        "[Unit]\nDescription=HiveMake independent update and recovery\n"
        "[Service]\nType=oneshot\nUMask=0077\n"
        f"WorkingDirectory={bootstrap}\n{environment}ExecStart={invocation} tick {common}\n"
        "TimeoutStartSec=1800\nKillMode=control-group\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n",
    )
    atomic_write(
        directory / (worker + ".timer"),
        "[Unit]\nDescription=HiveMake update recovery timer\n[Timer]\n"
        "OnStartupSec=15\nOnUnitInactiveSec=60\nAccuracySec=5\n"
        f"Unit={worker}.service\n[Install]\nWantedBy=timers.target\n",
    )
    atomic_write(
        directory / "90-hivemake-generation.conf",
        "[Service]\nExecStart=\n"
        f"ExecStart={invocation} launch {common}\nWorkingDirectory={bootstrap}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n",
    )


async def prepare(path: Path, archive: Path, manifest_path: Path) -> None:
    owner = Enrollment.load(path)
    validate_owner(owner)
    root = Path(owner.root)
    if root.exists():
        raise UpdateError("enrollment_root_already_exists")
    previous = read_plan(Path(owner.state))
    if previous and previous.phase in {"requested", "ready", "applying"}:
        raise UpdateError("legacy_update_active")
    root.mkdir(parents=True, mode=0o700)
    with installation_lock(owner):
        manifest = verify(manifest_path.read_bytes(), owner.keys)
        state = Schedule(next_check=int(time.time()) + 86400 + secrets.randbelow(7201))
        accept(manifest, owner, state)
        release = await stage(archive, manifest, owner)
        atomic_write(root / "enrollment.json", path.read_text())
        save(root / "schedule.json", state)
        switch(root, manifest.sha256)
        atomic_write(root / "bootstrap.json", json.dumps({"release": manifest.sha256}))
        units(owner, release)
        emit(owner, Receipt(owner.runner_id, manifest.sha256, "enrolled", "units_not_installed", 0))


def launch(path: Path) -> None:
    owner = Enrollment.load(path)
    validate_owner(owner)
    root = Path(owner.root)
    release = generation_path(root, current(root))
    if release.is_symlink() or not release.resolve().is_relative_to(root / "releases"):
        raise UpdateError("generation_path_escape")
    metadata = verify_generation(release, owner)
    if metadata["authority"] != owner.authority_hash():
        raise UpdateError("generation_authority_mismatch")
    os.environ["PATH"] = str(release / "node-bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.chdir(release)
    executable = str(release / ".venv/bin/python")
    os.execv(
        executable,
        [executable, "-B", "-E", "-m", "runner.daemon", "--config", str(release / "runner.yaml")],
    )


def delegate_worker(path: Path, force: bool = False) -> None:
    """Use updated worker code normally; retain bootstrap code for interrupted-switch recovery."""
    owner = Enrollment.load(path)
    root = Path(owner.root)
    try:
        intent = transaction(root)
    except (ValueError, TypeError, OSError):
        return  # bootstrap tick reports corruption without executing a candidate
    if intent and intent.phase in ACTIVE:
        return
    release = generation_path(root, current(root))
    if release == Path(__file__).resolve().parents[2]:
        return
    validate_owner(owner)
    metadata = verify_generation(release, owner)
    if metadata["authority"] != owner.authority_hash() or release.is_symlink():
        raise UpdateError("generation_authority_mismatch")
    executable = str(release / ".venv/bin/python")
    arguments = [
        executable,
        "-B",
        "-E",
        "-m",
        "runner.updates.cli",
        "tick",
        "--enrollment",
        str(path),
    ]
    if force:
        arguments.append("--now")
    os.chdir(release)
    os.execv(executable, arguments)
