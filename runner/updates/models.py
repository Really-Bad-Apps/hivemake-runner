"""Versioned owner authority and release trust contracts."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

PROTOCOL = 1
STATE_FORMAT = 1
TOKEN = re.compile(r"[a-zA-Z0-9_.-]{1,100}")
GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}")
HEX = re.compile(r"[a-f0-9]{64}")
ACTIVE = {"draining", "stopping", "switched", "verifying", "restoring", "needs_attention"}


class UpdateError(ValueError):
    """Stable public reason; never include private paths, content or credentials."""

    def __init__(self, reason: str, capabilities: list[str] | None = None) -> None:
        super().__init__(reason)
        self.capabilities = capabilities or []


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def https_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise UpdateError("https_required")
    return value


def absolute(value: str) -> Path:
    if not isinstance(value, str) or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", value):
        raise UpdateError("unsafe_installation_path")
    path = Path(value)
    if path.resolve() != path or ".." in path.parts:
        raise UpdateError("noncanonical_installation_path")
    return path


@dataclass(frozen=True)
class ProfileGrant:
    capabilities: list[str]
    values: dict[str, str]
    restrictions: str
    resources: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.capabilities, list)
            or not isinstance(self.values, dict)
            or not isinstance(self.resources, dict)
        ):
            raise UpdateError("invalid_profile_grant")
        if any(
            cap not in self.capabilities
            or not isinstance(values, list)
            or not all(isinstance(value, str) and value and "*" not in value for value in values)
            for cap, values in self.resources.items()
        ):
            raise UpdateError("invalid_resource_grant")
        if (
            not all(isinstance(c, str) and TOKEN.fullmatch(c) for c in self.capabilities)
            or not all(TOKEN.fullmatch(k) and isinstance(v, str) for k, v in self.values.items())
            or not isinstance(self.restrictions, str)
            or not self.restrictions.strip()
            or "\x00" in self.restrictions
        ):
            raise UpdateError("invalid_profile_grant")


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise UpdateError("duplicate_enrollment_field")
    return data


@dataclass(frozen=True)
class Enrollment:
    runner_id: str
    root: str
    config: str
    config_sha256: str
    state: str
    socket: str
    service: str
    uid: int
    feed: str
    channel: str
    keys: dict[str, str]
    profiles: dict[str, ProfileGrant]
    python: str
    uv: str
    node: str
    environment: str | None = None
    enabled: bool = False
    pin: str | None = None
    protocol: int = PROTOCOL
    same_account_trust_acknowledged: bool = False
    github_token_env: str | None = None
    trust: str | None = None
    supervisor: str = "systemd"
    launchd_plist: str | None = None

    def __post_init__(self) -> None:
        if self.supervisor not in {"systemd", "launchd"}:
            raise UpdateError("unsupported_supervisor")
        if self.supervisor == "launchd":
            if not self.launchd_plist:
                raise UpdateError("launchd_plist_required")
            absolute(self.launchd_plist)
            if not TOKEN.fullmatch(self.service):
                raise UpdateError("invalid_launchd_label")
        elif self.launchd_plist is not None:
            raise UpdateError("unexpected_launchd_plist")
        if self.trust is None:
            object.__setattr__(self, "trust", "signed" if self.keys else "github")
        if self.trust not in {"signed", "github"}:
            raise UpdateError("invalid_trust_mode")
        if self.trust == "github" and (self.keys or not self.feed.startswith("github://")):
            raise UpdateError("github_trust_requires_repository_without_keys")
        if self.trust == "signed" and not self.keys:
            raise UpdateError("signature_keys_required")
        if str(UUID(self.runner_id)) != self.runner_id:
            raise UpdateError("noncanonical_runner_id")
        if self.environment is not None:
            absolute(self.environment)
        for value in (
            self.root,
            self.config,
            self.state,
            self.socket,
            self.python,
            self.uv,
            self.node,
        ):
            absolute(value)
        if (
            self.protocol != PROTOCOL
            or not HEX.fullmatch(self.config_sha256)
            or (
                self.supervisor == "systemd"
                and not re.fullmatch(r"[a-zA-Z0-9_-]+\.service", self.service)
            )
            or not TOKEN.fullmatch(self.channel)
            or type(self.uid) is not int
            or type(self.enabled) is not bool
            or self.same_account_trust_acknowledged is not True
            or any(not TOKEN.fullmatch(k) for k in self.keys)
            or (self.pin is not None and not HEX.fullmatch(self.pin))
        ):
            raise UpdateError("invalid_enrollment")
        if self.github_token_env is not None and not re.fullmatch(
            r"[A-Z_][A-Z0-9_]*", self.github_token_env
        ):
            raise UpdateError("invalid_github_token_env")
        if self.feed.startswith("github://"):
            if not GITHUB_REPOSITORY.fullmatch(self.feed.removeprefix("github://")):
                raise UpdateError("invalid_github_repository")
        else:
            https_url(self.feed)

    @classmethod
    def load(cls, path: Path) -> "Enrollment":
        return cls.parse(json.loads(path.read_text(), object_pairs_hook=unique_fields))

    @classmethod
    def parse(cls, data: dict) -> "Enrollment":
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
            raise UpdateError("invalid_enrollment")
        data = data.copy()
        data.setdefault("keys", {})
        data["profiles"] = {k: ProfileGrant(**v) for k, v in data["profiles"].items()}
        return cls(**data)

    def authority_hash(self) -> str:
        data = asdict(self)
        if self.supervisor == "systemd":
            data.pop("supervisor")
            data.pop("launchd_plist")
        if self.trust == "signed":
            data.pop("trust")  # Preserve existing signed-generation authority hashes.
        else:
            data["repository"] = self.feed
        for key in ("enabled", "pin", "feed", "channel", "keys", "github_token_env"):
            data.pop(key)
        return digest(canonical(data))


@dataclass(frozen=True)
class FileEntry:
    sha256: str
    size: int
    executable: bool = False
    link: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.sha256, str)
            or not HEX.fullmatch(self.sha256)
            or type(self.size) is not int
            or self.size < 0
            or type(self.executable) is not bool
            or (self.link is not None and not isinstance(self.link, str))
        ):
            raise UpdateError("invalid_file_inventory")


@dataclass(frozen=True)
class Manifest:
    sequence: int
    expires_at: int
    channel: str
    revision: str
    platform: str
    python: str
    node_major: int
    url: str
    sha256: str
    size: int
    files: dict[str, FileEntry]
    policy_version: str
    policy_schema: int = 1
    protocol: int = PROTOCOL
    state_read: list[int] = field(default_factory=list)
    state_write: int = STATE_FORMAT
    next_keys: dict[str, str] = field(default_factory=dict)
    revoked_keys: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, data: dict) -> "Manifest":
        data = dict(data)
        data["files"] = {k: FileEntry(**v) for k, v in data["files"].items()}
        result = cls(**data)
        if (
            type(result.sequence) is not int
            or result.sequence < 1
            or type(result.expires_at) is not int
            or result.expires_at <= 0
            or not re.fullmatch(r"[a-f0-9]{40}", result.revision)
            or not HEX.fullmatch(result.sha256)
            or type(result.size) is not int
            or not 0 < result.size <= 2 * 1024**3
            or not result.files
            or not isinstance(result.channel, str)
            or not TOKEN.fullmatch(result.channel)
            or not isinstance(result.policy_version, str)
            or not TOKEN.fullmatch(result.policy_version)
            or not re.fullmatch(r"[0-9]+\.[0-9]+", result.python)
            or type(result.node_major) is not int
            or result.node_major < 22
            or type(result.protocol) is not int
            or type(result.policy_schema) is not int
            or not isinstance(result.state_read, list)
            or any(type(v) is not int for v in result.state_read)
            or type(result.state_write) is not int
            or result.protocol != PROTOCOL
            or result.policy_schema != 1
            or result.state_write != STATE_FORMAT
            or STATE_FORMAT not in result.state_read
        ):
            raise UpdateError("incompatible_manifest")
        https_url(result.url)
        return result


@dataclass
class Transaction:
    id: str
    previous: str
    candidate: str
    authority: str
    phase: str = "draining"
    before_boot: str = ""
    inventory: list[dict] = field(default_factory=list)
    reason: str = ""

    @property
    def pending_grant(self) -> bool:
        # A release switch always has two distinct IDs. Grant maintenance
        # reserves the current ID twice so protocol-1 bootstraps stay closed.
        return self.previous == self.candidate and self.phase == "needs_attention"

    def __post_init__(self) -> None:
        if (
            str(UUID(self.id)) != self.id
            or not HEX.fullmatch(self.previous)
            or not HEX.fullmatch(self.candidate)
            or not HEX.fullmatch(self.authority)
            or self.phase not in ACTIVE | {"committed", "rolled_back", "deferred", "blocked"}
            or not isinstance(self.inventory, list)
        ):
            raise UpdateError("invalid_transaction")


@dataclass
class Schedule:
    next_check: int = 0
    last_attempt: int = 0
    failures: int = 0
    sequence: int = 0
    sequence_digest: str = ""
    quarantined: list[str] = field(default_factory=list)
    keys: dict[str, str] = field(default_factory=dict)
    revoked_keys: list[str] = field(default_factory=list)
    source: str = ""

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (self.next_check, self.last_attempt, self.failures, self.sequence)
        ):
            raise UpdateError("invalid_schedule")
        if self.sequence and not HEX.fullmatch(self.sequence_digest):
            raise UpdateError("invalid_sequence_floor")
        if any(not HEX.fullmatch(value) for value in self.quarantined):
            raise UpdateError("invalid_quarantine")


@dataclass
class Receipt:
    runner_id: str
    release: str
    phase: str
    reason: str
    updated_at: int
    previous: str = ""
    policy_hashes: dict[str, str] = field(default_factory=dict)
    required_capabilities: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if (
            str(UUID(self.runner_id)) != self.runner_id
            or not isinstance(self.release, str)
            or (self.release != "feed" and not HEX.fullmatch(self.release))
            or self.phase
            not in ACTIVE
            | {"blocked", "deferred", "held", "committed", "rolled_back", "enrolled", "superseded"}
            or not isinstance(self.reason, str)
            or (self.reason and not TOKEN.fullmatch(self.reason))
            or type(self.updated_at) is not int
            or self.updated_at < 0
            or not isinstance(self.previous, str)
            or (self.previous and not HEX.fullmatch(self.previous))
            or not isinstance(self.policy_hashes, dict)
            or any(
                not TOKEN.fullmatch(k) or not HEX.fullmatch(v)
                for k, v in self.policy_hashes.items()
            )
            or not isinstance(self.required_capabilities, list)
            or any(
                not isinstance(cap, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", cap)
                for cap in self.required_capabilities
            )
        ):
            raise UpdateError("invalid_receipt")
