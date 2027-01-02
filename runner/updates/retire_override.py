"""TEMPORARY: bring every Linux updater onto its generated units, without an override.

Stable 8 gave some runners a 90-hivemake-recovery.conf drop-in and every one of them, plus
re-enrolled runners, a timer-recovery.json record. Neither is needed since policy changes
have their own journal. Removal condition: every Linux runner has run a release with this
module and has neither file. Then delete this module, its call in worker.tick, its tests
and the timer-recovery.json check in bundle.stage.
"""

import json
import os
from pathlib import Path

from ..upgrade_state import atomic_write
from . import decisions
from .bundle import command
from .engine import Engine
from .integrity import generation_path, sealed_worker
from .models import Enrollment, UpdateError
from .systemd import (
    bootstrap,
    check_file,
    parse_properties,
    properties,
    systemd_units,
    tick_command,
    user_units,
)

FIELDS = "DropInPaths,NeedDaemonReload"


async def finished(engine: Engine) -> bool:
    """False while the old setup remains. The updater itself works at every step."""
    owner = engine.owner
    if owner.supervisor != "systemd":
        return True
    try:
        if not (os.path.lexists(dropin(owner)) or os.path.lexists(record(owner))):
            return True
        status = await engine.supervisor.status()
        engine.validate_status(status)
        if not status["idle"] or status["maintenance"]:
            return False
        await retire(owner)
        return True
    except Exception as exc:  # Never let this transition stop ordinary updates.
        reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
        decisions.timer_status(engine, reason)
        return False


def service_name(owner: Enrollment) -> str:
    return f"hivemake-update-{owner.runner_id}.service"


def dropin(owner: Enrollment) -> Path:
    return user_units() / (service_name(owner) + ".d") / "90-hivemake-recovery.conf"


def record(owner: Enrollment) -> Path:
    return Path(owner.root) / "timer-recovery.json"


def override(owner: Enrollment, release: Path) -> str:
    return (
        f"[Service]\nWorkingDirectory={release}\nExecStart=\n"
        f"ExecStart={tick_command(owner, release)}\n"
    )


async def retire(owner: Enrollment) -> None:
    """Remove the file, reload only our own change, and drop the record last."""
    base, path, service = bootstrap(owner), dropin(owner), service_name(owner)
    check_file(user_units() / service, systemd_units(owner, base)[service])
    if path.parent.is_symlink() or any(other != path for other in path.parent.glob("*.conf")):
        raise UpdateError("policy_timer_override_changed")
    if os.path.lexists(path):
        # While anything else is pending, leave the whole old setup for a later tick.
        await only_pending(set())
        await remove(owner, base, path)
    loaded = await properties(service, FIELDS)
    if loaded["DropInPaths"] == str(path):
        await only_pending({service})
        await command(["systemctl", "--user", "daemon-reload"], 30)
        loaded = await properties(service, FIELDS)
    if loaded != {"DropInPaths": "", "NeedDaemonReload": "no"}:
        raise UpdateError("policy_timer_reload_pending")
    try:
        path.parent.rmdir()
    except OSError:
        pass  # Absent, or holds something that is not ours.
    record(owner).unlink(missing_ok=True)


async def remove(owner: Enrollment, base: Path, path: Path) -> None:
    """The loaded command keeps working until a reload. Its release is never pruned."""
    release = generation_path(Path(owner.root), Path(path.read_text().splitlines()[1]).name)
    check_file(path, override(owner, release))
    # Prove the command that takes over before giving up the one that works.
    if not sealed_worker(base):
        raise UpdateError("policy_delegate_unverified")
    python = str(base / ".venv/bin/python")
    await command([python, "-B", "-E", "-m", "runner.updates.cli", "--help"], 60, cwd=base)
    if not os.path.lexists(record(owner)):
        # The record marks an unfinished transition if interrupted before the reload.
        content = json.dumps({"runner_id": owner.runner_id, "release": release.name}) + "\n"
        atomic_write(record(owner), content)
    path.unlink()


async def only_pending(expected: set[str]) -> None:
    """A reload is account-wide. Never activate anyone else's pending unit changes."""
    fields = "Id,NeedDaemonReload"
    raw = await command(["systemctl", "--user", "show", "--all", "-p", fields, "*"], 15)
    pending = set()
    for block in raw.split("\n\n"):
        unit = parse_properties(block.strip(), fields)
        if unit["NeedDaemonReload"] != "no":
            pending.add(unit["Id"])
    if pending != expected:
        raise UpdateError("policy_timer_manager_dirty")
