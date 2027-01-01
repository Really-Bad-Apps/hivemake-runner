"""Local owner evidence for signed dispatch. No private text on the wire."""

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .compose_scope import CAPABILITY, read_owned, verify_fixed
from .config import Config
from .instructions import Instructions, PolicyText, load_instructions
from .updates import delegated
from .updates.bundle import validate_owner
from .updates.integrity import generation_path, verify_generation
from .updates.models import Enrollment, ProfileGrant, digest, unique_fields
from .updates.policies import MARKER, render_profile
from .updates.state import blocked, current


@dataclass(frozen=True)
class Installed:
    text: str = field(repr=False)
    restrictions: str = field(repr=False)


def private_owner(root: Path) -> Enrollment:
    data = read_owned(root / "enrollment.json", private=True)
    return Enrollment.parse(json.loads(data.decode(), object_pairs_hook=unique_fields))


def verify_fixed_grant(sealed: dict, grant: ProfileGrant, text: str) -> None:
    # Never drop extra owner fields when the Compose-only section is inactive.
    if grant.capabilities != ["ticket-admin"] or grant.resources:
        raise ValueError("fixed_capabilities")
    fields = {
        key
        for section in sealed["sections"]
        if set(section["requires"]) <= set(grant.capabilities)
        for key in MARKER.findall(section["text"])
    }
    if fields != grant.values.keys():
        raise ValueError("fixed_fields")
    verify_fixed(text, grant.values)


def installed(manager: Any, root: Path, name: str, *, preparing: bool = False) -> Installed:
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
        or not (config.authenticated_dispatch or preparing or manager.authenticated_dispatch)
    ):
        raise ValueError
    generation = verify_generation(release, owner)
    if generation != manager.generation:
        raise ValueError
    sealed = json.loads(
        (release / f"policies/{name}.json").read_bytes().decode(),
        object_pairs_hook=unique_fields,
    )
    base = owner.profiles[name]
    active = delegated.read(root)
    loaded = Config.load(manager.config_path)
    if active:
        if active.previous is not None or owner.supervisor != "systemd":
            raise ValueError
        owner = active.owner(owner)
        loaded = replace(loaded, instruction_profiles=config.instruction_profiles)
    if loaded != config:
        raise ValueError
    grant = owner.profiles[name]
    text = render_profile(sealed, grant)
    if name == "ticket-admin":
        if name not in grant.capabilities:
            raise ValueError
        if CAPABILITY not in grant.capabilities:
            verify_fixed_grant(sealed, grant, text)
            # A delegated appendix may differ, but cannot mask a conflicting base.
            if (
                active
                and digest(render_profile(sealed, base).encode())
                != generation["policy_hashes"][name]
            ):
                raise ValueError
    elif grant.capabilities != [name] or grant.values or grant.resources:
        # No lossless non-admin mapping for extra or substituted local grants.
        raise ValueError
    hashes = manager.policy_hashes if active else generation["policy_hashes"]
    if hashes[name] != digest(text.encode()):
        raise ValueError
    return Installed(text, reply_limits(name, grant))


def reply_limits(name: str, grant: ProfileGrant) -> str:
    restrictions = grant.restrictions
    if name == "ticket-admin" and CAPABILITY not in grant.capabilities:
        # Keep owner annotations in the reply filter as well as the sealed text.
        for key in ("HOSTNAME", "OS_USER", "COMPOSE_PROJECT", "OWNED_SERVICES"):
            value = grant.values[key]
            if "(" in value or ";" in value or " and any " in value or "`" in value:
                restrictions += "\n" + value
    return restrictions


def limits(manager: Any, name: str) -> str:
    """Use the grant itself, never parse private text out of rendered prose."""
    try:
        root = manager.config.auto_update
        if not root or blocked(root) or os.path.lexists(root / "grant-change.json"):
            raise ValueError
        profile = installed(manager, root, name)
        loaded = load_instructions(name, manager.config.instruction_profiles)
        if loaded.text != profile.text:
            raise ValueError
        return profile.restrictions
    except Exception:
        raise ValueError("local_policy_unverified") from None


def check_current(manager: Any, effective: Instructions) -> None:
    """Recheck changing inputs after the off-loop seal scan, before reservation."""
    try:
        root = manager.config.auto_update
        name = effective.profile
        owner = private_owner(root)
        active = delegated.read(root)
        configured = manager.config.instruction_profiles[name]
        if (
            blocked(root)
            or os.path.lexists(root / "grant-change.json")
            or current(root) != manager.generation["release"]
            or owner.authority_hash() != manager.generation["authority"]
            or isinstance(configured, PolicyText) != bool(active)
        ):
            raise ValueError
        if active:
            owner = active.owner(owner)
        hashes = manager.policy_hashes if active else manager.generation["policy_hashes"]
        loaded = load_instructions(name, manager.config.instruction_profiles)
        # HM_ROLLOUT_ONLY — TEMPORARY. The installed profile has its own
        # restriction formatting. Compare the entire profile before reservation.
        if not effective.central:
            if loaded.sha256 != hashes[name] or effective != replace(
                loaded, private_limits=owner.profiles[name].restrictions
            ):
                raise ValueError
            return
        if (
            loaded.sha256 != hashes[name]
            or effective.private_limits != owner.profiles[name].restrictions
            or not effective.text.endswith("\n" + effective.private_limits)
        ):
            raise ValueError
    except Exception:
        raise ValueError("local_policy_unverified") from None


def final_response(text: str, limits: str) -> str:
    """Discard ACP progress and withhold literal echoes, including split or JSON-escaped lines."""
    decoder = json.JSONDecoder(object_pairs_hook=unique_fields)
    text = text.strip().removesuffix("```").rstrip()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            answer, end = decoder.raw_decode(text, index)
        except (ValueError, RecursionError):
            continue
        if end != len(text):
            continue
        if not isinstance(answer, dict) or not all(isinstance(v, str) for v in answer.values()):
            return ""
        if set(answer) - {"outcome", "message", "escalation_kind", "target_project_id"}:
            return ""
        content = " ".join(" ".join(answer.values()).casefold().split())
        for line in limits.splitlines():
            rule = " ".join(line.casefold().split())
            if rule and rule in content:
                return ""
        return json.dumps(answer)
    return ""
