"""Atomic restriction state for stock Linux timers which delegate ordinary ticks."""

import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from ..instructions import PolicyText
from ..upgrade_state import atomic_write
from .integrity import generation_path
from .models import HEX, Enrollment, UpdateError, canonical, digest, unique_fields
from .policies import compose, validate_scope

PROTOCOL = 1
FILE = "delegated-policy.json"
BOUND = "delegated-policy.bound"


@dataclass(frozen=True)
class Policy:
    authority: str
    nonce: str
    restrictions: dict[str, str]
    attempted: str | None = None
    activation: dict | None = None
    # Non-null until the daemon has drained sessions and acknowledged the hashes.
    previous: dict[str, str] | None = None
    release: str = ""

    def __post_init__(self) -> None:
        if (
            not HEX.fullmatch(self.authority)
            or str(UUID(self.nonce)) != self.nonce
            or not isinstance(self.restrictions, dict)
            or (self.attempted and str(UUID(self.attempted)) != self.attempted)
            or (
                self.previous is not None
                and (
                    not self.attempted
                    or not HEX.fullmatch(self.release)
                    or self.activation is not None
                    or not isinstance(self.previous, dict)
                    or self.previous.keys() != self.restrictions.keys()
                )
            )
        ):
            raise UpdateError("delegated_policy_corrupt")

    def owner(self, base: Enrollment) -> Enrollment:
        if self.authority != base.authority_hash() or set(self.restrictions) != set(base.profiles):
            raise UpdateError("delegated_authority_changed")
        profiles = {
            name: replace(grant, restrictions=self.restrictions[name])
            for name, grant in base.profiles.items()
        }
        return replace(base, profiles=profiles)

    def render(self, base: Enrollment, release: Path) -> dict[str, str]:
        texts = compose(release, self.owner(base))
        for name, text in texts.items():
            validate_scope(name, text)
        return texts

    def write(self, root: Path) -> None:
        data = asdict(self)
        atomic_write(root / FILE, canonical(dict(data, checksum=digest(canonical(data)))).decode())


def read(root: Path) -> Policy | None:
    path = root / FILE
    marker = root / BOUND
    if not path.exists() and not path.is_symlink():
        if marker.exists() or marker.is_symlink():
            raise UpdateError("delegated_policy_missing")
        return None
    if (
        path.resolve() != path
        or not path.is_file()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise UpdateError("delegated_policy_unsafe")
    data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or data.pop("checksum", None) != digest(canonical(data)):
        raise UpdateError("delegated_policy_corrupt")
    policy = Policy(**data)
    if marker.exists() or marker.is_symlink():
        if (
            marker.is_symlink()
            or not marker.is_file()
            or marker.stat().st_uid != os.getuid()
            or marker.stat().st_mode & 0o077
            or marker.read_text() != policy.authority
        ):
            raise UpdateError("delegated_authority_changed")
    elif policy.previous is None:
        # Only a first interrupted activation can precede marker publication.
        raise UpdateError("delegated_binding_missing")
    return policy


def initial(owner: Enrollment) -> Policy:
    return Policy(owner.authority_hash(), str(uuid4()), restrictions(owner))


def restrictions(owner: Enrollment) -> dict[str, str]:
    return {name: grant.restrictions for name, grant in owner.profiles.items()}


def hashes(texts: dict[str, str]) -> dict[str, str]:
    return {name: digest(text.encode()) for name, text in texts.items()}


def load(manager: Any, policy: Policy) -> None:
    """Only the private journal supplies policy. The local socket carries an ID only."""
    root = manager.config.auto_update
    base = Enrollment.load(root / "enrollment.json")
    release = generation_path(root, manager.generation["release"])
    if (
        base.supervisor != "systemd"
        or base.uid != os.getuid()
        or base.runner_id != manager.runner_id
        or Path(base.root) != root
        or manager.generation["authority"] != policy.authority
        or manager.config_path != release / "runner.yaml"
    ):
        raise UpdateError("delegated_identity_changed")
    texts = policy.render(base, release)
    # Replace the entire immutable session input in one event loop turn.
    manager.config = replace(
        manager.config,
        instruction_profiles={name: PolicyText(text) for name, text in texts.items()},
    )
    manager.policy_hashes = hashes(texts)


def require_protocol(release: Path) -> None:
    path = release / "runner/updates/delegated.py"
    if (
        path.resolve() != path
        or not path.is_file()
        or b"PROTOCOL = 1" not in path.read_bytes().splitlines()
    ):
        raise UpdateError("delegated_policy_unsupported")


def effective(base: Enrollment, release: Path, metadata: dict) -> dict[str, str]:
    policy = read(Path(base.root))
    if not policy:
        return metadata["policy_hashes"]
    require_protocol(release)
    return hashes(policy.render(base, release))
