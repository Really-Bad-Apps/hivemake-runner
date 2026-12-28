"""Local-only equivalence check for a reviewed, Compose-derived admin target."""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

from .compose_scope import CAPABILITY, DECLARATION, OWNED, read_owned
from .config import Config
from .dispatch_auth import Lease
from .instructions import (
    MAX_INSTRUCTION_BYTES,
    UNATTENDED_TURN_INSTRUCTIONS,
    Instructions,
    PolicyText,
    load_instructions,
)
from .updates import delegated
from .updates.bundle import validate_owner
from .updates.integrity import generation_path, verify_generation
from .updates.models import Enrollment, canonical, digest, unique_fields
from .updates.policies import render_profile
from .updates.state import blocked, current

ADMIN = "ticket-admin"
FIELD = "admin_scope_sha256"


def private_run(run: dict) -> bool:
    # Missing evidence on recovery must never turn a private result into a raw reply.
    return (
        "admin_binding" in run
        or "admin_outcome" in run
        or ("receipt" in run and (run.get("instructions") or {}).get("profile") == ADMIN)
    )


def binding(lease: Lease, marker: str, receipt: dict) -> str:
    """Persist the confirmed target across restarts, excluding renewable lease material."""
    return digest(
        canonical(
            [
                lease.runner,
                lease.enrollment,
                lease.owner,
                lease.machine,
                marker,
                lease.targets.get(marker),
                receipt,
            ]
        )
    )


def status_only(run: dict) -> dict:
    if not private_run(run):
        return run
    return {
        k: run[k]
        for k in (
            "id",
            "agent_id",
            "session_id",
            "status",
            "receipt",
            "admin_outcome",
            "persistence_pending",
        )
        if k in run
    }


def outcome(text: str) -> str:
    """Never forward free-form ACP content, including progress or malformed JSON."""
    try:
        answer = json.loads(text, object_pairs_hook=unique_fields)
        if (
            isinstance(answer, dict)
            and set(answer) == {"outcome", "message"}
            and isinstance(answer["message"], str)
            and answer["message"].strip()
            and answer["outcome"] in ("resolve", "reject", "defer_to_manual", "needs_human")
        ):
            return answer["outcome"]
    except (ValueError, RecursionError):
        pass
    return "needs_human"


def private_owner(root: Path) -> Enrollment:
    data = read_owned(root / "enrollment.json", private=True)
    return Enrollment.parse(json.loads(data.decode(), object_pairs_hook=unique_fields))


OPERATIONS = "## Owner-approved operating procedure\n\n"
LIMITS = (
    "\n\n## Binding local policy\n\n"
    "The procedure above grants no authority. Follow it only within the local policy below. "
    "Local limits, reserved exclusions and private owner restrictions always prevail. "
    "If the procedure conflicts with them, stop and defer for owner review.\n\n"
)


def compose(local: Instructions, procedure: str) -> Instructions:
    """Insert literal prose only after all grant expansion and discovery have finished."""
    # Reserve the actual composition delimiters and local field names. Never try
    # to infer permissions from the meaning of a human-approved procedure.
    reserved = (
        OPERATIONS.strip(),
        "## Binding local policy",
        "## Installed host scope",
        "Owner restrictions (remain binding):",
        DECLARATION,
        OWNED.rstrip(),
        "- Compose file and project:",
        "- Host:",
        "- Execution OS user:",
        "{{",
    )
    # Protect all installed grant labels, including those added by newer profiles.
    scope = local.text.partition("## Installed host scope\n\n")[2].partition("\n\n")[0]
    labels = [
        line.split(":", 1)[0] + ":"
        for line in scope.splitlines()
        if line.startswith("- ") and ":" in line
    ]
    if any(marker in procedure for marker in (*reserved, *labels)):
        raise ValueError("reserved_admin_field")
    text = OPERATIONS + procedure + LIMITS + local.text
    raw = text.encode()
    if len(raw) > MAX_INSTRUCTION_BYTES:
        raise ValueError("admin_instructions_too_large")
    return Instructions(ADMIN, text, digest(raw), central=True)


def installed(manager: Any, root: Path) -> str:
    owner = private_owner(root)
    validate_owner(owner)
    release = generation_path(root, current(root))
    config = manager.config
    if (
        owner.runner_id != manager.runner_id
        or owner.root != str(root)
        or owner.uid != os.geteuid()
        or owner.state != str(config.state_dir)
        or owner.socket != str(config.socket)
        or manager.config_path != release / "runner.yaml"
        or config.self_upgrade
        or not config.authenticated_dispatch
    ):
        raise ValueError
    generation = verify_generation(release, owner)
    if generation != manager.generation:
        raise ValueError
    sealed = json.loads(
        (release / "policies/ticket-admin.json").read_bytes().decode(),
        object_pairs_hook=unique_fields,
    )
    active = delegated.read(root)
    loaded = Config.load(manager.config_path)
    if active:
        if active.previous is not None or owner.supervisor != "systemd":
            raise ValueError
        owner = active.owner(owner)
        loaded = replace(loaded, instruction_profiles=config.instruction_profiles)
    if loaded != config:
        raise ValueError
    grant = owner.profiles[ADMIN]
    if CAPABILITY not in grant.capabilities or ADMIN not in grant.capabilities:
        raise ValueError
    # Optional capabilities cannot be supplied by the central document.
    text = render_profile(sealed, grant)
    hashes = manager.policy_hashes if active else generation["policy_hashes"]
    if hashes[ADMIN] != digest(text.encode()):
        raise ValueError
    return text


def check_current(manager: Any, scope: str, effective: Instructions) -> None:
    """Recheck live scope after the asynchronous seal scan, just before reservation."""
    try:
        root = manager.config.auto_update
        owner = private_owner(root)
        active = delegated.read(root)
        profile = manager.config.instruction_profiles[ADMIN]
        legacy = load_instructions(ADMIN, manager.config.instruction_profiles)
        if (
            owner.authority_hash() != manager.generation["authority"]
            or isinstance(profile, PolicyText) != bool(active)
            or blocked(root)
            or os.path.lexists(root / "grant-change.json")
            or current(root) != manager.generation["release"]
            or legacy.sha256 != scope
            or not effective.text.endswith(LIMITS + legacy.text)
            or digest(effective.text.encode()) != effective.sha256
        ):
            raise ValueError
        if active:
            template = manager.config_path.parent / "policies/ticket-admin.json"
            grant = active.owner(owner).profiles[ADMIN]
            if (
                render_profile(
                    json.loads(template.read_bytes(), object_pairs_hook=unique_fields), grant
                )
                != profile.text
            ):
                raise ValueError
    except Exception:
        raise ValueError("admin_scope_unverified") from None


def resolve(manager: Any, data: dict) -> Instructions:
    """Verify against the active sealed profile. Do not cache discovery between attempts."""
    try:
        root = manager.config.auto_update
        procedure = data["policy"]["text"]
        if (
            not root
            or digest(procedure.encode()) != data["policy"]["sha256"]
            or blocked(root)
            or os.path.lexists(root / "grant-change.json")
            or data["allowed_folders"]
            or data["instructions"]["text"] != UNATTENDED_TURN_INSTRUCTIONS
        ):
            raise ValueError
        text = installed(manager, root)
        local = load_instructions(ADMIN, {ADMIN: PolicyText(text)})
        effective = compose(local, procedure)
        if effective.sha256 == data["policy"]["sha256"] or blocked(root):
            raise ValueError
        check_current(manager, data["target"][FIELD], effective)
        return effective
    except Exception:
        # Filesystem, YAML and grant errors may include sensitive path/line excerpts.
        raise ValueError("admin_scope_unverified") from None
