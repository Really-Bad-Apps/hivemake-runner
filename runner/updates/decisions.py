"""Ticket amendments come only from the enrolled HTTPS authority, never a local proposal."""

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import UUID, uuid4

import aiohttp

from ..registration import OWNER_KEY_ENV
from ..upgrade_state import atomic_write
from .bundle import validate_owner
from .engine import Engine
from .grants import Approval, GrantChange, hashes, installed, restore_change
from .integrity import generation_path, supports_recovery, verify_generation
from .models import Enrollment, Manifest, Transaction, UpdateError, canonical, digest
from .state import blocked, current, directory_lock, save, schedule, settings_lock, transaction
from .systemd import LEGACY, Timer, remember

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Attempt:
    nonce: str
    id: str | None = None
    expected: str = ""
    activation: dict | None = None

    @classmethod
    def load(cls, root: Path) -> "Attempt":
        path = root / "policy-attempt.json"
        if path.exists():
            return cls(**json.loads(path.read_text()))
        first = cls(str(uuid4()))
        save(path, first)
        return first


@dataclass(frozen=True)
class Decision(Approval):
    runner_id: str
    ticket_id: str
    base: str
    profile: str
    before: str
    after: str

    def validate(self, owner: Enrollment, base: str) -> None:
        if (
            self.runner_id != owner.runner_id
            or self.base != base
            or str(UUID(self.id)) != self.id
            or str(UUID(self.ticket_id)) != self.ticket_id
            or type(self.expires_at) is not int
            or not time.time() < self.expires_at <= time.time() + 86460
            or self.profile not in owner.profiles
            or self.before == self.after
            or any(
                not isinstance(s, str) or not s.strip() or len(s) > 4096 or "\x00" in s
                for s in (self.before, self.after)
            )
        ):
            raise UpdateError("invalid_policy_decision")

    def amend(self, owner: Enrollment) -> Enrollment:
        grant = owner.profiles[self.profile]
        start = grant.restrictions.find(self.before)
        if start < 0 or start != grant.restrictions.rfind(self.before):
            raise UpdateError("restriction_not_unique")
        updated = replace(
            grant, restrictions=grant.restrictions.replace(self.before, self.after, 1)
        )
        return replace(owner, profiles=owner.profiles | {self.profile: updated})


async def fetch(url: str, key: str, report: dict) -> Decision | None:
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
        async with client.post(
            url, json=report, allow_redirects=False, headers={"Authorization": "Bearer " + key}
        ) as response:
            if response.status != 200 or response.content_type != "application/json":
                raise UpdateError("policy_sync_failed")
            try:
                await response.content.readexactly(131073)
            except asyncio.IncompleteReadError as end:
                body = json.loads(end.partial)
                decision = body["decision"]
                return Decision(**decision) if decision is not None else None
            raise UpdateError("policy_response_too_large")


async def recover(owner: Enrollment, intent: Transaction) -> None:
    root = Path(owner.root)
    if not (root / "policy-attempt.json").exists() or Attempt.load(root).id != intent.id:
        return  # Manual grants retain the existing owner-only recovery path.
    with settings_lock(owner):
        change = GrantChange.read(owner, intent)
        await restore_change(change, intent)


def snapshot(engine: Engine, generation: dict) -> dict:
    owner = engine.owner
    attempt = Attempt.load(engine.root)
    last = transaction(engine.root)
    if (
        generation["release"] != current(engine.root)
        or generation["authority"] != owner.authority_hash()
    ):
        raise UpdateError("policy_generation_mismatch")
    if (
        attempt.activation is None
        and last
        and last.id == attempt.id
        and last.phase == "committed"
        and attempt.expected == owner.authority_hash()
    ):
        # Preserve the verified outcome across a delivery outage and later runtime switch.
        attempt = replace(
            attempt,
            activation={"release": generation["release"], "hashes": generation["policy_hashes"]},
        )
        save(engine.root / "policy-attempt.json", attempt)
    base = digest(
        canonical(
            [
                owner.runner_id,
                owner.authority_hash(),
                generation["release"],
                generation["policy_hashes"],
                attempt.nonce,
                last.id if last else None,
            ]
        )
    )
    return {
        "base": base,
        "release": generation["release"],
        "hashes": generation["policy_hashes"],
        "attempted": attempt.id,
        "activation": attempt.activation,
    }


async def migrate_timer(engine: Engine, anchor: Path) -> None:
    """Only the normal delegated worker may promote its own committed generation."""
    root, owner = engine.root, engine.owner
    with settings_lock(owner):
        release = generation_path(root, current(root))
        state = schedule(root)
        manifest = Manifest.parse(json.loads((release / "manifest.json").read_text()))
        if (
            owner.pin
            or not owner.enabled
            or blocked(root)
            or release != Path(__file__).resolve().parents[2]
            or release.name in state.quarantined
            or anchor.name in state.quarantined
            or owner.trust != "github"
            or state.source != owner.feed
            or owner.feed != "github://Really-Bad-Apps/hivemake-runner"
            or owner.channel != "stable"
            or state.keys
            or state.revoked_keys
            or manifest.channel != owner.channel
            or manifest.platform != "linux-x86_64"
            or manifest.sha256 != release.name
            or manifest.sequence != state.sequence
            or digest(canonical(asdict(manifest))) != state.sequence_digest
        ):
            raise UpdateError("policy_timer_release_held")
        metadata = verify_generation(release, owner)
        if metadata["revision"] != manifest.revision or not supports_recovery(release):
            raise UpdateError("policy_timer_recovery_missing")
        timer = await Timer.inspect(owner)
        if timer.release != anchor:
            raise UpdateError("policy_timer_changed")
        with directory_lock(root), directory_lock(timer.dropin.parent.parent) as units_fd:
            await engine.supervisor.binding()
            pid = await engine.supervisor.pid()
            status = await engine.supervisor.status()
            engine.validate_status(status)
            if (
                not status["idle"]
                or not status["maintenance"]
                or str(status["pid"]) != pid
                or status["generation"] != metadata
                or status["agents"]["errors"]
                or not status["agents"]["agents"]
                or not all(agent["ready"] for agent in status["agents"]["agents"])
                or Enrollment.load(root / "enrollment.json") != owner
            ):
                raise UpdateError("policy_timer_not_idle")
            validate_owner(owner)
            await timer.install(owner, release, units_fd=units_fd)
        logger.info("policy_timer_reloaded", extra={"runner_id": owner.runner_id})


def timer_status(engine: Engine, reason: str) -> None:
    """Record transitions separately from release and grant receipts."""
    path = engine.root / "policy-timer-status.json"
    try:
        if path.exists() and json.loads(path.read_text()).get("reason") == reason:
            return
        atomic_write(path, json.dumps({"reason": reason, "updated_at": int(time.time())}))
    except (OSError, ValueError, AttributeError):
        logger.warning("policy_timer_status_unavailable")
    logger.info(
        "policy_timer_status", extra={"runner_id": engine.owner.runner_id, "reason": reason}
    )


async def poll(engine: Engine) -> bool:
    """Called under installation lock. A timer migration or a decision consumes one tick."""
    key = os.environ.get(OWNER_KEY_ENV, "")
    if not key.startswith("hm_owner_"):
        timer_status(engine, "owner_key_unavailable")
        return False
    try:
        origin = validate_owner(engine.owner).hivemake_url
        if not origin or not origin.startswith("https://"):
            timer_status(engine, "https_registration_required")
            return False
        status = await engine.supervisor.status()
        engine.validate_status(status)
        if not status["idle"] or status["maintenance"]:
            return False
        try:
            anchor = await engine.supervisor.recovery_anchor()
            if engine.owner.supervisor == "systemd" and anchor.name in LEGACY:
                await migrate_timer(engine, anchor)
                timer_status(engine, "awaiting_next_tick")
                return True  # Require a fresh timer invocation before syncing policy.
            if not supports_recovery(anchor):
                raise UpdateError("policy_timer_recovery_missing")
            if engine.owner.supervisor == "systemd":
                # A manager restart may have loaded the override before the record write.
                remember(engine.owner, anchor)
        except (OSError, TimeoutError, KeyError, ValueError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
            timer_status(engine, reason)
            return False
        timer_status(engine, "recovery_verified")
        report = snapshot(engine, status["generation"])
        url = f"{origin}/api/runners/{engine.owner.runner_id}/policy/sync"
        decision = await fetch(url, key, report)
        if decision is None:
            return False
        decision.validate(engine.owner, report["base"])
    except (
        aiohttp.ClientError,
        OSError,
        TimeoutError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
    ):
        logger.warning("runner_policy_sync_unavailable")
        return False
    return await activate(engine, decision, status["generation"])


async def activate(engine: Engine, decision: Decision, generation: dict) -> bool:
    with settings_lock(engine.owner):
        if installed(engine.root / "enrollment.json") != engine.owner:
            raise UpdateError("owner_changed")
        attempt = Attempt(str(uuid4()), decision.id)
        path = engine.root / "policy-attempt.json"
        try:
            updated = decision.amend(engine.owner)
            change = GrantChange.prepare(engine.owner, updated)
            if (
                change.metadata != generation
                or hashes(change.proposed) == generation["policy_hashes"]
            ):
                raise UpdateError("policy_generation_mismatch")
        except UpdateError:
            # Report a mismatched clause or invalid composition once. Do not keep
            # retrying an unusable amendment or starve normal runtime updates.
            save(path, attempt)
            logger.warning("runner_policy_rejected")
            return True
        # Burn this base before reservation. Only a verified durable commit counts as adoption.
        save(path, replace(attempt, expected=updated.authority_hash()))
        await change.apply(None, decision=decision)
        # Persist the exact verified evidence now. snapshot() reconstructs it from
        # the durable transaction if killed between commit and this write.
        save(
            path,
            replace(
                attempt,
                expected=updated.authority_hash(),
                activation={"release": change.release.name, "hashes": hashes(change.proposed)},
            ),
        )
    return True
