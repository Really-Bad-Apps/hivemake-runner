"""Durable installation journal, shared lock and bounded public receipts."""

import fcntl
import json
import logging
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from ..upgrade_state import atomic_write
from . import delegated
from .models import ACTIVE, HEX, Enrollment, Receipt, Schedule, Transaction, UpdateError


def save(path: Path, value: object) -> None:
    data = asdict(value)
    if isinstance(value, Enrollment) and value.supervisor == "systemd":
        data.pop("supervisor")
        data.pop("launchd_plist")
    if isinstance(value, Enrollment) and value.trust == "signed":
        data.pop("trust")  # Keep old signed bootstrap readers compatible.
    if isinstance(value, Schedule) and not value.source:
        data.pop("source")
    atomic_write(path, json.dumps(data, sort_keys=True) + "\n")


def transaction(root: Path) -> Transaction | None:
    path = root / "transaction.json"
    return Transaction(**json.loads(path.read_text())) if path.exists() else None


@contextmanager
def directory_lock(path: Path, *, shared: bool = False) -> Iterator[int]:
    """Linux process-lifetime reservation. A killed timer leaves no stale journal."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def blocked(root: Path) -> bool:
    try:
        if sys.platform == "linux" and root.exists():
            # The delegated worker holds this lock across its final idle check
            # and publication of the pending journal. The daemon checks it on every admission.
            with directory_lock(root, shared=True):
                pass
        policy = delegated.read(root)
        if policy and policy.previous is not None:
            return True
        intent = transaction(root)
        return intent is not None and intent.phase in ACTIVE
    except (OSError, ValueError, TypeError):
        return True


def current(root: Path) -> str:
    value = json.loads((root / "current.json").read_text())["release"]
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise UpdateError("invalid_current_generation")
    return value


def switch(root: Path, release: str) -> None:
    if not HEX.fullmatch(release):
        raise UpdateError("invalid_generation")
    atomic_write(root / "current.json", json.dumps({"release": release}) + "\n")


def schedule(root: Path) -> Schedule:
    path = root / "schedule.json"
    if not path.exists():
        raise UpdateError("schedule_missing")
    return Schedule(**json.loads(path.read_text()))


@contextmanager
def installation_lock(enrollment: Enrollment) -> Iterator[None]:
    # Same lock as the legacy manual updater, so paths cannot race each other.
    with exclusive(Path(enrollment.state) / "upgrade.lock"):
        yield


@contextmanager
def settings_lock(enrollment: Enrollment) -> Iterator[None]:
    # A disable/pin can still interrupt a normal download or drain. Never let
    # settings overwrite a grant while its enrollment is being replaced.
    with exclusive(Path(enrollment.root) / "settings.lock"):
        yield


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def emit(enrollment: Enrollment, receipt: Receipt) -> None:
    root = Path(enrollment.root)
    receipt.updated_at = int(time.time())
    if receipt.reason == "busy" and (root / "status.json").exists():
        previous = public_status(root)
        if previous.get("reason") == "busy" and receipt.updated_at - previous["updated_at"] < 3600:
            return
    directory = root / "receipts"
    directory.mkdir(mode=0o700, exist_ok=True)
    # One latest receipt per release; repeat retries do not create a notification storm.
    key = receipt.release if HEX.fullmatch(receipt.release) else "feed"
    save(directory / (key + ".json"), receipt)
    save(root / "status.json", receipt)
    logging.getLogger(__name__).info(
        "update_receipt",
        extra={
            "runner_id": receipt.runner_id,
            "release": receipt.release,
            "phase": receipt.phase,
            "reason": receipt.reason,
            "update_receipt": json.dumps(asdict(receipt), sort_keys=True),
        },
    )


def public_status(root: Path) -> dict:
    path = root / "status.json"
    return json.loads(path.read_text()) if path.exists() else {"phase": "not_checked"}


def receipt_snapshot(root: Path) -> dict:
    paths = sorted((root / "receipts").glob("*.json"), key=modified, reverse=True)[:64]
    result = {"status": compact_receipt(public_status(root)), "receipts": []}
    for path in paths:
        value = json.loads(path.read_text())
        Receipt(**value)
        candidate = {**result, "receipts": result["receipts"] + [compact_receipt(value)]}
        if len(json.dumps(candidate).encode()) <= 60000:
            result = candidate
    return result


def modified(path: Path) -> float:
    return path.stat().st_mtime


def compact_receipt(value: dict) -> dict:
    if len(json.dumps(value).encode()) <= 8192:
        return value
    # Full hashes remain on disk/in structured logs. Keep the collector response bounded.
    return {
        **value,
        "policy_hashes": {},
        "required_capabilities": value.get("required_capabilities", [])[:32],
    }
