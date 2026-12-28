"""Ticket amendments come only from the enrolled HTTPS authority, never a local proposal."""

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import UUID, uuid4

import aiohttp

from ..compose_scope import read_owned
from ..registration import OWNER_KEY_ENV
from ..upgrade_state import atomic_write
from . import delegated, retry
from .bundle import validate_owner
from .engine import Engine
from .grants import Approval, GrantChange, hashes, installed, restore_change
from .integrity import generation_path, supports_recovery, verify_generation
from .models import (
    HEX,
    Enrollment,
    Manifest,
    Transaction,
    UpdateError,
    canonical,
    digest,
    unique_fields,
)
from .state import blocked, current, directory_lock, save, schedule, settings_lock, transaction
from .systemd import LEGACY, Timer, publish, remember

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
    before: str | None = field(default=None, repr=False)
    after: str | None = field(default=None, repr=False)
    proposal_id: str | None = None
    proposal_sha256: str | None = None

    def _valid_change(self) -> bool:
        if self.proposal_id is not None or self.proposal_sha256 is not None:
            return (
                self.profile == "ticket-admin"
                and self.before is None
                and self.after is None
                and isinstance(self.proposal_id, str)
                and isinstance(self.proposal_sha256, str)
                and str(UUID(self.proposal_id)) == self.proposal_id
                and bool(HEX.fullmatch(self.proposal_sha256))
            )
        return self.before != self.after and all(
            isinstance(s, str) and s.strip() and len(s) <= 4096 and "\x00" not in s
            for s in (self.before, self.after)
        )

    def _local(self, owner: Enrollment) -> "Decision":
        """Resolve only a private owner file bound to the exact verified decision."""
        try:
            self.validate(owner, self.base)
            path = Path(owner.root) / "private-proposals" / (self.proposal_id + ".json")
            raw = read_owned(path, private=True)
            if digest(raw) != self.proposal_sha256:
                raise ValueError
            data = json.loads(raw.decode(), object_pairs_hook=unique_fields)
            before, after = data.pop("before"), data.pop("after")
            if data != {
                key: getattr(self, key)
                for key in ("proposal_id", "runner_id", "ticket_id", "base", "profile")
            }:
                raise ValueError
            local = replace(
                self, before=before, after=after, proposal_id=None, proposal_sha256=None
            )
            local.validate(owner, self.base)
            return local
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise UpdateError("invalid_private_proposal") from None

    def validate(self, owner: Enrollment, base: str) -> None:
        if (
            self.runner_id != owner.runner_id
            or self.base != base
            or str(UUID(self.id)) != self.id
            or str(UUID(self.ticket_id)) != self.ticket_id
            or type(self.expires_at) is not int
            or not time.time() < self.expires_at <= time.time() + 86460
            or self.profile not in owner.profiles
            or not self._valid_change()
        ):
            raise UpdateError("invalid_policy_decision")

    def amend(self, owner: Enrollment) -> Enrollment:
        if self.proposal_id is not None:
            return self._local(owner).amend(owner)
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


def trusted_release(engine: Engine, anchor: Path) -> dict:
    root, owner = engine.root, engine.owner
    release = generation_path(root, current(root))
    state = schedule(root)
    manifest = Manifest.parse(json.loads((release / "manifest.json").read_text()))
    if (
        owner.pin
        or not owner.enabled
        or retry.load(root).blocked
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
    return metadata


async def confirm_idle(engine: Engine, metadata: dict) -> None:
    root, owner = engine.root, engine.owner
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


async def inspect_legacy(engine: Engine, anchor: Path) -> None:
    """Verify ordinary delegation without mutating or reloading any user units."""
    root, owner = engine.root, engine.owner
    with settings_lock(owner):
        if blocked(root):
            raise UpdateError("policy_timer_not_idle")
        metadata = trusted_release(engine, anchor)
        timer = await Timer.inspect(owner)
        if timer.release != anchor:
            raise UpdateError("policy_timer_changed")
        if not timer.stock():
            raise UpdateError("delegated_timer_changed")
        delegated.require_protocol(generation_path(root, metadata["release"]))
        with directory_lock(root):
            await confirm_idle(engine, metadata)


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
    """Called under installation lock. A decision consumes one tick."""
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
        stock = False
        try:
            anchor = await engine.supervisor.recovery_anchor()
            if engine.owner.supervisor == "systemd" and anchor.name in LEGACY:
                await inspect_legacy(engine, anchor)
                stock = True
            elif delegated.read(engine.root):
                raise UpdateError("delegated_timer_changed")
            elif not supports_recovery(anchor):
                raise UpdateError("policy_timer_recovery_missing")
            if not stock and engine.owner.supervisor == "systemd":
                # A manager restart may have loaded the override before the record write.
                remember(engine.owner, anchor)
        except (OSError, TimeoutError, KeyError, ValueError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
            timer_status(engine, reason)
            return False
        if stock:
            try:
                return await poll_stock(engine, status, origin, key)
            except UpdateError as exc:
                timer_status(engine, str(exc))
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


async def poll_stock(engine: Engine, status: dict, origin: str, key: str) -> bool:
    root, owner = engine.root, engine.owner
    live = delegated.read(root)
    policy = live or replace(delegated.initial(owner), nonce=Attempt.load(root).nonce)
    release = generation_path(root, current(root))
    effective = delegated.hashes(policy.render(owner, release))
    if (
        status.get("effective_hashes") != effective
        or status["generation"]["release"] != release.name
        or status["generation"]["authority"] != policy.authority
    ):
        raise UpdateError("delegated_policy_mismatch")
    timer_status(engine, "delegated_recovery_verified")
    prior = transaction(root)
    base = digest(
        canonical(
            [
                owner.runner_id,
                policy.owner(owner).authority_hash(),
                release.name,
                effective,
                policy.nonce,
                prior.id if prior else None,
            ]
        )
    )
    report = dict(
        base=base,
        release=release.name,
        hashes=effective,
        attempted=policy.attempted,
        activation=policy.activation,
    )
    decision = await fetch(f"{origin}/api/runners/{owner.runner_id}/policy/sync", key, report)
    if not decision:
        return False
    decision.validate(owner, base)
    with settings_lock(owner):
        if delegated.read(root) != live or installed(root / "enrollment.json") != owner:
            raise UpdateError("owner_changed")
        updated = decision.amend(policy.owner(owner))
        pending = delegated.Policy(
            owner.authority_hash(),
            str(uuid4()),
            delegated.restrictions(updated),
            decision.id,
            previous=policy.restrictions,
            release=release.name,
        )
        if delegated.hashes(pending.render(owner, release)) == effective:
            raise UpdateError("policy_generation_mismatch")
        await check_stock(engine, release)
        with directory_lock(root):
            await confirm_idle(engine, status["generation"])
            decision.validate(owner, base)
            if transaction(root) != prior or delegated.read(root) != live:
                raise UpdateError("delegated_policy_changed")
            # Older bootstrap rollback commands read only the terminal release
            # transaction. Retire a pre-protocol target before publishing policy.
            protect_rollback(engine, prior, release)
            pending.write(root)
        await finish_stock(engine, pending, decision)
    return True


def protect_rollback(engine: Engine, prior: Transaction | None, release: Path) -> None:
    if not prior or prior.previous == release.name:
        return
    target = generation_path(engine.root, prior.previous)
    try:
        delegated.require_protocol(target)
        verify_generation(target, engine.owner)
    except (OSError, ValueError, TypeError, KeyError):
        engine.record(
            replace(
                prior,
                previous=release.name,
                candidate=release.name,
                reason="delegated_policy_floor",
            )
        )


async def check_stock(engine: Engine, release: Path) -> None:
    root, owner = engine.root, engine.owner
    await engine.supervisor.binding()
    timer = await Timer.inspect(owner)
    if (
        not timer.stock()
        or trusted_release(engine, timer.release)["release"] != release.name
        or installed(root / "enrollment.json") != owner
    ):
        raise UpdateError("delegated_timer_changed")


async def finish_stock(
    engine: Engine, pending: delegated.Policy, decision: Decision | None
) -> None:
    """Only this atomic write releases admission. An interrupted attempt always restores."""
    root, owner = engine.root, engine.owner
    release = generation_path(root, pending.release)
    metadata = verify_generation(release, owner)
    expected = delegated.hashes(pending.render(owner, release))
    await engine.supervisor.binding()
    status = await engine.supervisor.status(pending.attempted)
    engine.validate_status(status)
    if (
        not status["maintenance"]
        or not status["idle"]
        or status["generation"] != metadata
        or status.get("effective_hashes") != expected
        or not status.get("policy_drained")
        or str(status["pid"]) != await engine.supervisor.pid()
        or status["agents"]["errors"]
        or not status["agents"]["agents"]
        or not all(agent["ready"] for agent in status["agents"]["agents"])
    ):
        raise UpdateError("delegated_policy_unverified")
    activation = None
    if decision:
        await check_stock(engine, release)
        activation = dict(release=release.name, hashes=expected)
    if (
        installed(root / "enrollment.json") != owner
        or current(root) != release.name
        or delegated.read(root) != pending
        or verify_generation(release, owner) != metadata
    ):
        raise UpdateError("delegated_policy_changed")
    if not (root / delegated.BOUND).exists():
        publish(root / delegated.BOUND, pending.authority)
    if decision and time.time() >= decision.expires_at:
        raise UpdateError("policy_decision_expired")
    replace(pending, previous=None, activation=activation).write(root)
    timer_status(engine, "delegated_policy_committed" if decision else "delegated_policy_restored")


async def restore_stock(engine: Engine, pending: delegated.Policy) -> None:
    with settings_lock(engine.owner):
        if (
            not pending.previous
            or delegated.read(engine.root) != pending
            or installed(engine.root / "enrollment.json") != engine.owner
            or pending.release != current(engine.root)
        ):
            raise UpdateError("delegated_journal_changed")
        restored = replace(pending, restrictions=pending.previous)
        restored.owner(engine.owner)
        restored.write(engine.root)
        await finish_stock(engine, restored, None)
