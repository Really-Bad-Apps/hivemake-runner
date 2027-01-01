"""Local maintenance admission shared by all daemon ingress paths."""

import json
import os
from pathlib import Path
from typing import Any

from .. import project_keys
from . import delegated
from .models import ACTIVE, UpdateError, digest
from .state import blocked, public_status, transaction


def load_policy(manager: Any) -> None:
    policy = delegated.read(manager.config.auto_update)
    if policy:
        delegated.load(manager, policy)


def active(manager: Any) -> bool:
    root = manager.config.auto_update
    return root is not None and blocked(root)


def idle(manager: Any) -> bool:
    scanning = manager.discovery_task and not manager.discovery_task.done()
    return not (manager.tasks or manager.pending_results or manager.cancel_tasks or scanning)


def snapshot(manager: Any) -> dict:
    root = manager.config.auto_update
    metadata = getattr(manager, "generation", {})
    return {
        "runner_id": manager.runner_id,
        "boot_id": manager.boot_id,
        "pid": os.getpid(),
        "idle": idle(manager),
        "generation": metadata,
        "policy_drained": not getattr(manager, "sessions", {}),
        "effective_hashes": getattr(manager, "policy_hashes", metadata.get("policy_hashes")),
        "agents": project_keys.declared_only(manager.discovery),
        "registered": manager.registered,
        "maintenance": active(manager),
        "status": public_status(root) if root else {"phase": "not_enrolled"},
    }


async def reserve(manager: Any, data: dict) -> dict:
    root = manager.config.auto_update
    if root is None or set(data) != {"transaction"}:
        raise UpdateError("not_enrolled")
    intent = transaction(root)
    policy = delegated.read(root)
    pending = policy is not None and policy.previous is not None
    if pending:
        if (
            policy.attempted != data["transaction"]
            or not policy.attempted
            or (intent and intent.phase in ACTIVE)
        ):
            raise UpdateError("maintenance_transaction_mismatch")
    elif intent is None or intent.id != data["transaction"] or intent.phase not in ACTIVE:
        raise UpdateError("maintenance_transaction_mismatch")
    # Durable reservation is visible synchronously in every admission path.
    # Recheck after awaiting closing idle sessions; no new sessions can enter.
    manager._flush_pending()
    if idle(manager):
        for session_id in list(manager.sessions):
            await manager.close_session(session_id)
    if pending and idle(manager) and not manager.sessions:
        if delegated.read(root) != policy:
            raise UpdateError("delegated_policy_changed")
        delegated.load(manager, policy)
    manager.inventory_changed.set()
    return snapshot(manager)


def load_generation(config_path: Path | None) -> dict:
    if config_path is None:
        return {}
    path = config_path.parent / "generation.json"
    if not path.exists():
        return {}
    metadata = json.loads(path.read_text())
    for name, expected in metadata["policy_hashes"].items():
        if digest((path.parent / "rendered" / (name + ".md")).read_bytes()) != expected:
            raise UpdateError("rendered_policy_changed")
    return metadata
