"""GitHub metadata parsing and retained explicit signature verification."""

import base64
import json
import platform
import time
from dataclasses import asdict, replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .models import Enrollment, Manifest, Schedule, UpdateError, canonical, digest

MAX_MANIFEST = 4 * 1024 * 1024


def sign(manifest: Manifest, key: Ed25519PrivateKey, key_id: str) -> bytes:
    payload = canonical(asdict(manifest))
    return canonical(
        {
            "key_id": key_id,
            "payload": base64.b64encode(payload).decode(),
            "signature": base64.b64encode(key.sign(payload)).decode(),
        }
    )


def verify(content: bytes, keys: dict[str, str]) -> Manifest:
    try:
        if len(content) > MAX_MANIFEST:
            raise UpdateError("manifest_too_large")
        envelope = json.loads(content)
        if set(envelope) != {"key_id", "payload", "signature"}:
            raise UpdateError("invalid_signature_envelope")
        key = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(keys[envelope["key_id"]], validate=True)
        )
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        key.verify(signature, payload)
        parsed = json.loads(payload)
        if canonical(parsed) != payload:
            raise UpdateError("noncanonical_manifest")
        return Manifest.parse(parsed)
    except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("untrusted_manifest") from None


def parse_github(content: bytes) -> Manifest:
    """Parse metadata fetched from the enrolled GitHub repository; not a signature check."""
    if len(content) > MAX_MANIFEST:
        raise UpdateError("manifest_too_large")
    try:
        data = json.loads(content)
        if not isinstance(data, dict):
            raise UpdateError("invalid_github_manifest")
        if canonical(data) != content:
            raise UpdateError("noncanonical_manifest")
        manifest = Manifest.parse(data)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("invalid_github_manifest") from None
    if manifest.next_keys or manifest.revoked_keys:
        raise UpdateError("signature_rotation_requires_signed_mode")
    return manifest


def accept(manifest: Manifest, owner: Enrollment, state: Schedule) -> None:
    identity = digest(canonical(asdict(manifest)))
    if manifest.expires_at <= int(time.time()):
        raise UpdateError("expired_manifest")
    if manifest.channel != owner.channel:
        raise UpdateError("channel_mismatch")
    if manifest.platform != f"{platform.system().lower()}-{platform.machine()}":
        raise UpdateError("unsupported_platform")
    if manifest.sequence < state.sequence or (
        manifest.sequence == state.sequence and state.sequence_digest != identity
    ):
        raise UpdateError("manifest_replay")
    if owner.trust == "github":
        if (
            state.keys
            or state.revoked_keys
            or (state.source != owner.feed and (state.source or state.sequence))
        ):
            raise UpdateError("trust_migration_requires_enrollment")
        if manifest.next_keys or manifest.revoked_keys:
            raise UpdateError("signature_rotation_requires_signed_mode")
        state.sequence, state.sequence_digest, state.source = (
            manifest.sequence,
            identity,
            owner.feed,
        )
        return
    if state.source:
        raise UpdateError("trust_migration_requires_enrollment")
    candidate = replace(state, keys=dict(state.keys), revoked_keys=list(state.revoked_keys))
    # A rotation is trusted only because the whole manifest was signed by an enrolled key.
    for key_id, public in manifest.next_keys.items():
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public, validate=True))
        if (
            key_id in {**owner.keys, **state.keys}
            and {**owner.keys, **state.keys}[key_id] != public
        ):
            raise UpdateError("key_id_reuse")
        candidate.keys[key_id] = public
    candidate.revoked_keys = sorted(set(state.revoked_keys + manifest.revoked_keys))
    if not trusted_keys(owner, candidate):
        raise UpdateError("rotation_removes_all_keys")
    state.sequence, state.sequence_digest = manifest.sequence, identity
    state.keys, state.revoked_keys = candidate.keys, candidate.revoked_keys


def trusted_keys(owner: Enrollment, state: Schedule) -> dict[str, str]:
    return {
        name: key
        for name, key in {**owner.keys, **state.keys}.items()
        if name not in state.revoked_keys
    }
