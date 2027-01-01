"""Local-only equivalence check for a reviewed fixed or Compose-derived admin target."""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

from .compose_scope import CAPABILITY, DECLARATION, OWNED, verify_fixed
from .dispatch_auth import Lease
from .instructions import (
    MAX_INSTRUCTION_BYTES,
    UNATTENDED_TURN_INSTRUCTIONS,
    Instructions,
    PolicyText,
    load_instructions,
)
from .local_policy import installed, private_owner
from .updates import delegated
from .updates.models import HEX, canonical, digest, unique_fields
from .updates.policies import render_profile
from .updates.state import blocked, current

ADMIN = "ticket-admin"
FIELD = "admin_scope_sha256"


def private_run(run: dict) -> bool:
    # Missing evidence on recovery must never turn a private result into a raw reply.
    return (
        "admin_binding" in run
        or "admin_outcome" in run
        or "admin_reply" in run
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


def status_only(run: dict, *, reply: bool = False) -> dict:
    if not private_run(run):
        return {k: v for k, v in run.items() if k != "policy_binding"}
    return {
        k: run[k]
        for k in (
            "id",
            "agent_id",
            "session_id",
            "status",
            "receipt",
            "admin_outcome",
            *(["admin_reply"] if reply else []),
            "persistence_pending",
        )
        if k in run
    }


def answer(text: str) -> dict[str, str]:
    """Extract only the final structured reply, excluding progress and tool output."""
    decoder = json.JSONDecoder(object_pairs_hook=unique_fields)
    text = text.strip().removesuffix("```").rstrip()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            result, end = decoder.raw_decode(text, index)
            if end == len(text) and valid_answer(result):
                return result
        except (ValueError, RecursionError, UnicodeError):
            continue
    return {"outcome": "needs_human", "message": "No complete valid admin reply was received."}


def valid_answer(result: object) -> bool:
    if not isinstance(result, dict) or not all(isinstance(v, str) for v in result.values()):
        return False
    message = result.get("message", "")
    if not message.strip() or len(message) > 65536:
        return False
    message.encode()
    keys = {"outcome", "message"}
    kind = result.get("outcome")
    if kind == "redirect":
        return (
            set(result) == keys | {"target_project_id"}
            and str(UUID(result["target_project_id"])) == result["target_project_id"]
        )
    if kind == "needs_human" and "escalation_kind" in result:
        return set(result) == keys | {"escalation_kind"} and result["escalation_kind"] in (
            "approval",
            "dependency",
            "human_session",
        )
    return set(result) == keys and kind in (
        "resolve",
        "reject",
        "defer_to_manual",
        "needs_human",
        "request_info",
    )


def save_withheld(directory: Path, run: dict, result: dict[str, str]) -> str:
    filename = f"withheld-admin-{run['id']}.json"
    try:
        with open(directory / filename, "x", encoding="utf-8", opener=private_file) as handle:
            json.dump(result, handle)
        return f"Saved in the host runner state directory as {filename}."
    except OSError:
        return "The host could not save the private copy."


def private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def finish(run: dict, session: dict, directory: Path) -> None:
    result = answer(session.pop("private_reply", ""))
    content = " ".join(result["message"].casefold().split())
    limits = session["instructions"].private_limits
    for line in limits.splitlines():
        rule = " ".join(line.casefold().split())
        if rule and rule in content:
            location = save_withheld(directory, run, result)
            ticket = json.loads(run["prompt"].partition("\nTICKET DATA:\n")[2])["id"]
            result["message"] = (
                f"Reply withheld because it quotes a private restriction. "
                f"Outcome {result['outcome']}, ticket {ticket}, run {run['id']}. {location}"
            )
            break
    run["admin_reply"] = result
    # Pre-155 dispatchers understand only the four legacy labels.
    kind = result["outcome"]
    run["admin_outcome"] = (
        kind if kind in ("resolve", "reject", "defer_to_manual") else "needs_human"
    )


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
    return Instructions(ADMIN, text, digest(raw), central=True, private_limits=local.private_limits)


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
        if CAPABILITY not in owner.profiles[ADMIN].capabilities:
            verify_fixed(legacy.text, owner.profiles[ADMIN].values)
            hashes = manager.policy_hashes if active else manager.generation["policy_hashes"]
            if hashes[ADMIN] != scope:
                raise ValueError
            if active and active.activation is not None:
                receipt = active.activation
                recorded = receipt["hashes"][ADMIN]
                if (
                    not HEX.fullmatch(receipt["release"])
                    or not HEX.fullmatch(recorded)
                    or (receipt["release"] == manager.generation["release"] and recorded != scope)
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
        sealed = installed(manager, root, ADMIN)
        local = replace(
            load_instructions(ADMIN, {ADMIN: PolicyText(sealed.text)}),
            private_limits=sealed.restrictions,
        )
        effective = compose(local, procedure)
        if effective.sha256 == data["policy"]["sha256"] or blocked(root):
            raise ValueError
        check_current(manager, data["target"][FIELD], effective)
        return effective
    except Exception:
        # Filesystem, YAML and grant errors may include sensitive path/line excerpts.
        raise ValueError("admin_scope_unverified") from None
