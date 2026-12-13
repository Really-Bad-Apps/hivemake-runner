"""Deterministic vendor policy composition under preserved owner grants."""

import json
import re
from pathlib import Path

from ..compose_scope import CAPABILITY, DECLARATION, ScopeError, session_policy
from ..instructions import MAX_INSTRUCTION_BYTES
from ..upgrade_state import atomic_write
from .models import TOKEN, Enrollment, ProfileGrant, UpdateError, digest

MARKER = re.compile(r"\{\{([a-zA-Z0-9_.-]+)\}\}")


def capability_set(values: list[str]) -> set[str]:
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not TOKEN.fullmatch(value) for value in values
    ):
        raise UpdateError("invalid_policy_capabilities")
    return set(values)


def render_profile(document: dict, grant: ProfileGrant) -> str:
    if set(document) - {"schema", "required", "sections", "resources"} or document["schema"] != 1:
        raise UpdateError("policy_schema_unsupported")
    capabilities = set(grant.capabilities)
    required_capabilities = capability_set(document["required"])
    if not required_capabilities <= capabilities:
        raise UpdateError("permission_expansion", sorted(required_capabilities - capabilities))
    for capability, required in document.get("resources", {}).items():
        capability_set([capability])
        if not isinstance(required, list) or not all(isinstance(value, str) for value in required):
            raise UpdateError("invalid_policy_resources")
        if capability not in capabilities or not set(required) <= set(
            grant.resources.get(capability, [])
        ):
            raise UpdateError("permission_expansion", [capability + ":resource-scope"])
    sections = []
    for section in document["sections"]:
        if set(section) != {"requires", "text"} or not isinstance(section["text"], str):
            raise UpdateError("invalid_policy_section")
        if not capability_set(section["requires"]) <= capabilities:
            continue  # Optional capabilities are inert, not a reason for owner escalation.
        text = section["text"]
        for key in MARKER.findall(text):
            if key not in grant.values:
                raise UpdateError("owner_value_required")
            text = text.replace("{{" + key + "}}", grant.values[key])
        if "{{" in text or "}}" in text or "\x00" in text:
            raise UpdateError("unresolved_policy_marker")
        sections.append(text)
    sections.append("Owner restrictions (remain binding):\n" + grant.restrictions)
    rendered = "\n\n".join(sections) + "\n"
    if not rendered.strip() or len(rendered.encode()) > MAX_INSTRUCTION_BYTES:
        raise UpdateError("invalid_rendered_policy")
    if (CAPABILITY in capabilities) != (DECLARATION in rendered):
        raise UpdateError("compose_declaration_mismatch")
    if CAPABILITY in capabilities:
        for key in (
            "HOSTNAME",
            "OS_USER",
            "COMPOSE_PROJECT",
            "OWNED_SERVICES",
            "HOST_RESERVED_SERVICES",
        ):
            value = grant.values.get(key, "")
            if value.splitlines() != [value]:
                raise UpdateError("invalid_compose_field")
    return rendered


def validate_scope(name: str, text: str) -> None:
    if DECLARATION not in text:
        return
    if name != "ticket-admin":
        raise UpdateError("compose_scope_requires_ticket_admin")
    try:
        effective = session_policy(text)
    except ScopeError:
        raise UpdateError("compose_scope_unavailable") from None
    if len(effective.encode()) > MAX_INSTRUCTION_BYTES:
        raise UpdateError("invalid_rendered_policy")


def compose(release: Path, owner: Enrollment) -> dict[str, str]:
    profiles = {}
    for name, grant in owner.profiles.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
            raise UpdateError("invalid_profile_name")
        document = json.loads((release / "policies" / (name + ".json")).read_text())
        profiles[name] = render_profile(document, grant)
    return profiles


def render(release: Path, owner: Enrollment) -> dict[str, str]:
    hashes = {}
    output = release / "rendered"
    output.mkdir(mode=0o700)
    for name, text in compose(release, owner).items():
        validate_scope(name, text)
        atomic_write(output / (name + ".md"), text)
        hashes[name] = digest(text.encode())
    return hashes
