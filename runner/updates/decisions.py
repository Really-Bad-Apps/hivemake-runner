"""Ticket amendments come only from the enrolled HTTPS authority, never a local proposal."""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID, uuid4

import aiohttp

from ..registration import OWNER_KEY_ENV
from .bundle import validate_owner
from .engine import Engine
from .grants import Approval, GrantChange, hashes, installed, restore_change
from .integrity import supports_recovery
from .models import Enrollment, Transaction, UpdateError, canonical, digest
from .state import current, save, settings_lock, transaction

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


async def poll(engine: Engine) -> bool:
    """Called under installation lock. Only consume a timer cycle for an actual decision."""
    key = os.environ.get(OWNER_KEY_ENV, "")
    if not key.startswith("hm_owner_"):
        return False
    try:
        origin = validate_owner(engine.owner).hivemake_url
        if not origin or not origin.startswith("https://"):
            return False
        status = await engine.supervisor.status()
        engine.validate_status(status)
        if not status["idle"] or status["maintenance"]:
            return False
        if not supports_recovery(await engine.supervisor.recovery_anchor()):
            return False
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
