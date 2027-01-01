"""Owner-requested enrollment via HTTPS. The private key stays in the host state directory."""

import asyncio
import json
import logging
import os
import sqlite3
import stat
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import admin_policy, local_policy, upgrade_control
from .compose_scope import ScopeError
from .dispatch_auth import Lease
from .instructions import PolicyText, load_instructions
from .updates.control import idle

logger = logging.getLogger(__name__)


def log_failure(exc: Exception) -> None:
    # No arbitrary exception messages, host paths, policy fields or tracebacks.
    reason = "installed_profile_unverified"
    if isinstance(exc, OSError):
        reason = "profile_file_unavailable"
    elif isinstance(exc, ScopeError):
        reason = "invalid_host_scope"
    if str(exc) in {
        "fixed_capabilities",
        "fixed_fields",
        "ambiguous_fixed_scope",
        "unsafe_parent",
        "unsafe_file",
        "ambiguous_identity",
        "user_mismatch",
        "host_mismatch",
        "ambiguous_compose_project",
        "ambiguous_service_exception",
        "ambiguous_service_condition",
        "ambiguous_service_list",
        "fixed_field_mismatch",
        "unsupported_profile",
        "profile_changed",
        "generation_authority_mismatch",
        "generation_integrity_failed",
        "admin_scope_unverified",
        "compose_scope_unavailable",
        "instruction_profile_too_large",
        "admin_instructions_too_large",
        "private_state_required",
        "owner_configuration_changed",
        "installation_account_mismatch",
    }:
        reason = str(exc)
    logger.warning("policy_setup_verification_failed reason=%s", reason)


def evidence(manager: Any, marker: str) -> dict:
    name = manager.agents[marker].instruction_profile
    if name not in ("ticket-read-only", "ticket-workspace-agent", admin_policy.ADMIN):
        raise ValueError("unsupported_profile")
    installed = local_policy.installed(manager, manager.config.auto_update, name, preparing=True)
    local = load_instructions(name, manager.config.instruction_profiles)
    expected = load_instructions(name, {name: PolicyText(installed.text)})
    if expected != local:
        raise ValueError("profile_changed")
    if name == admin_policy.ADMIN:
        admin_policy.check_current(manager, local.sha256, admin_policy.compose(local, ""))
    return {"profile": name, "sha256": local.sha256}


def available(manager: Any) -> bool:
    return not (
        manager.stopping
        or manager.sessions
        or manager.busy
        or upgrade_control.active(manager)
        or not idle(manager)
    )


def read(db: sqlite3.Connection) -> dict | None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='policy_setup'").fetchone():
        return None
    row = db.execute("SELECT state FROM policy_setup WHERE id=1").fetchone()
    return json.loads(row[0]) if row else None


def save(db: sqlite3.Connection, state: dict) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS policy_setup(id INTEGER PRIMARY KEY, state TEXT NOT NULL)"
    )
    db.execute("INSERT OR REPLACE INTO policy_setup VALUES(1,?)", (json.dumps(state),))


def begin(manager: Any, request: dict) -> None:
    config = manager.config
    build = manager.running_build
    if (
        manager.authenticated_dispatch
        or not build
        or build.channel != "stable"
        or (build.release_sequence or 0) < 17
        or not available(manager)
        or request["runner"] != manager.runner_id
        or request["expires"] <= time.time()
    ):
        return
    info = config.state_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        log_failure(ValueError("private_state_required"))
        raise ValueError("private_state_required")
    key = Ed25519PrivateKey.generate()
    state = dict(
        request, phase="prepare", counter=0, private=key.private_bytes_raw().hex(), known=[]
    )
    with manager.store.db as db:
        save(db, state)
    manager.inventory_changed.set()


async def attach(manager: Any, payload: dict) -> None:
    if not hasattr(manager, "store") or not manager.config.hivemake_url.startswith("https://"):
        return
    db = manager.store.db
    state = read(db)
    if not state:
        return
    phase = state["phase"]
    if phase == "prepare" and not available(manager):
        return
    profiles = await collect_profiles(manager, payload["agents"], state)
    if phase == "prepare" and (
        not available(manager) or manager.discovery.get("errors") or profiles is None
    ):
        phase = "failed"
    sign_proof(manager, state, payload, phase, profiles or {})


async def collect_profiles(manager: Any, agents: list[dict], state: dict) -> dict | None:
    phase = state["phase"]
    profiles = {}
    # The seal check covers the installed profile, not one agent. Repeating it
    # for every project would outlast the 90 second registration lease.
    shared: dict[str, dict | None] = {}
    for agent in agents:
        marker = agent["id"]
        name = getattr(manager.agents.get(marker), "instruction_profile", None)
        if not name or (marker in state["known"] and name != admin_policy.ADMIN):
            continue
        if name == admin_policy.ADMIN and phase == "ready":
            if agent["busy"] or not agent["ready"]:
                continue
            # Avoid an expensive seal scan on every unchanged heartbeat.
            target = manager.lease.targets.get(marker) if manager.lease else None
            if target:
                try:
                    local = await asyncio.to_thread(
                        load_instructions, name, manager.config.instruction_profiles
                    )
                    if local.sha256 == target.get(admin_policy.FIELD):
                        continue
                except ValueError as exc:
                    log_failure(exc)
                    continue
        if name in shared:
            if shared[name]:
                profiles[marker] = dict(shared[name])
            continue
        try:
            profiles[marker] = await asyncio.to_thread(evidence, manager, marker)
        except Exception as exc:
            log_failure(exc)
            if phase == "prepare":
                return None
        if name != admin_policy.ADMIN:
            shared[name] = profiles.get(marker)
    return profiles


def sign_proof(manager: Any, state: dict, payload: dict, phase: str, profiles: dict) -> None:
    db = manager.store.db
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(state["private"]))
    state["counter"] += 1
    with db:
        save(db, state)
    proof = {k: state[k] for k in ("id", "owner", "runner", "key", "counter")}
    proof.update(
        time=int(time.time()),
        phase=phase,
        profiles=profiles,
        accepted=sorted(manager.lease.targets) if manager.lease else [],
        public=key.public_key().public_bytes_raw().hex(),
    )
    message = json.dumps(
        [
            "hm-setup-v1",
            proof,
            payload["url"],
            payload["agents"],
            payload["running_build"],
            payload["display_name"],
            payload.get("signed_dispatch", False),
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    proof["signature"] = key.sign(message).hex()
    payload["setup_proof"] = proof


def accept(manager: Any, payload: dict, reply: dict) -> None:
    """The nonce latch and local commit intent share a FULL-synchronous transaction."""
    if reply["id"] != manager.runner_id:
        raise ValueError("wrong_runner")
    db = manager.store.db
    state = read(db)
    if "setup_request" in reply:
        if not state:
            begin(manager, reply["setup_request"])
        return
    if not state:
        return
    phase = state["phase"]
    if reply.get("aborted") == state["id"] and phase != "ready":
        # Only the matching authenticated server abort may undo a tentative latch.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM policy_setup")
            if phase == "commit":
                db.execute("DROP TABLE dispatch_nonces")
        manager.authenticated_dispatch = False
        manager.lease = None
        manager.inventory_changed.set()
        return
    lease = Lease.parse(manager.runner_id, reply["dispatch_lease"], allow_empty=True)
    if lease.enrollment != state["id"] or lease.owner != state["owner"]:
        raise ValueError("wrong_lease")
    if phase == "prepare" and reply["setup_state"] == "setting_up":
        if not available(manager):
            state["phase"] = "failed"
            with db:
                save(db, state)
        else:
            state["phase"] = "commit"
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE dispatch_nonces(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)"
                )
                save(db, state)
            manager.authenticated_dispatch = True
            manager.lease = lease
        manager.inventory_changed.set()
    elif phase in ("commit", "ready") and reply["setup_state"] == "ready":
        state.update(
            phase="ready",
            known=sorted(set(state["known"]) | set(payload["setup_proof"]["profiles"])),
        )
        with db:
            save(db, state)
    else:
        raise ValueError("unexpected_setup_state")
