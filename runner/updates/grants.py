"""Verified owner replacement of the installed grant, without changing release identity."""

import json
import os
import sys
import time
from dataclasses import asdict, dataclass, replace
from difflib import unified_diff
from pathlib import Path
from uuid import uuid4

from ..config import Config
from ..upgrade_state import atomic_write
from . import delegated
from .bundle import validate_owner
from .engine import Engine
from .integrity import generation_path, supports_recovery, tree_entries, verify_generation
from .models import ACTIVE, Enrollment, Transaction, UpdateError, canonical, digest
from .policies import compose, validate_scope
from .state import current, installation_lock, save, settings_lock, transaction


def owner_terminal() -> None:
    # Older workers can still launch a staged CLI. Legacy markers can only
    # deny access here, never establish worker identity or grant authority.
    markers = ("HIVEMAKE_RUN_ID", "HIVEMAKE_RUNNER_SOCKET", "HIVEMAKE_UNATTENDED")
    if any(key in os.environ for key in markers) or not (
        sys.stdin.isatty() and sys.stdout.isatty()
    ):
        raise UpdateError("separate_owner_terminal_required")


def confirm(owner: Enrollment, action: str) -> None:
    if input(f"Type the runner UUID to {action} the grant: ") != owner.runner_id:
        raise UpdateError("owner_confirmation_required")


def installed(path: Path) -> Enrollment:
    owner = Enrollment.load(path)
    if path != Path(owner.root) / "enrollment.json" or path.resolve() != path:
        raise UpdateError("installed_enrollment_required")
    validate_owner(owner)
    return owner


def proposal(path: Path, owner: Enrollment) -> Enrollment:
    live = Path(owner.root) / "enrollment.json"
    if (
        not path.is_file()
        or path.is_symlink()
        or path.samefile(live)
        or path.resolve() in {live.parent / "grant-change.json", live.parent / ".grant-staged"}
        or path.stat().st_uid != owner.uid
        or path.stat().st_mode & 0o077
    ):
        raise UpdateError("separate_private_enrollment_required")
    edited = Enrollment.load(path)
    expected = replace(owner, profiles=edited.profiles)
    if canonical(asdict(expected)) != canonical(asdict(edited)):
        raise UpdateError("only_profile_grants_may_change")
    if owner.profiles.keys() != edited.profiles.keys():
        raise UpdateError("profile_names_changed")
    if owner.profiles == edited.profiles:
        raise UpdateError("grant_unchanged")
    return edited


def profile_entry(text: str) -> str:
    return f"{0o600}:{digest(text.encode())}"


def hashes(texts: dict[str, str]) -> dict[str, str]:
    return {name: digest(text.encode()) for name, text in texts.items()}


@dataclass(frozen=True)
class Approval:
    id: str
    expires_at: int


@dataclass(frozen=True)
class GrantChange:
    before: Enrollment
    after: Enrollment
    metadata: dict
    original: dict[str, str]
    proposed: dict[str, str]
    previous: Transaction | None

    @property
    def root(self) -> Path:
        return Path(self.before.root)

    @property
    def release(self) -> Path:
        return generation_path(self.root, self.metadata["release"])

    @classmethod
    def prepare(cls, owner: Enrollment, edited: Enrollment) -> "GrantChange":
        root = Path(owner.root)
        if delegated.read(root):
            raise UpdateError("delegated_policy_installed")
        previous = transaction(root)
        if previous and previous.phase in ACTIVE:
            raise UpdateError("update_in_progress")
        release = generation_path(root, current(root))
        metadata = verify_generation(release, owner)
        proposed = compose(release, edited)
        for name, text in proposed.items():
            validate_scope(name, text)
        paths = {name: release / "rendered" / (name + ".md") for name in proposed}
        if (
            metadata["state_format"] != 1
            or Config.load(release / "runner.yaml").instruction_profiles != paths
            or any(path.resolve() != path for path in paths.values())
        ):
            raise UpdateError("generation_profile_binding_mismatch")
        # The publisher renames private files from the update root. Refuse an
        # incompatible mount or mode before attempting to stop a working service.
        if any(
            path.stat().st_dev != root.stat().st_dev for path in (release, release / "rendered")
        ):
            raise UpdateError("grant_cross_device")
        if any(path.stat().st_mode & 0o777 != 0o600 for path in paths.values()):
            raise UpdateError("grant_profile_mode")
        original = {name: path.read_bytes().decode() for name, path in paths.items()}
        if hashes(original) != metadata["policy_hashes"] or compose(release, owner) != original:
            raise UpdateError("installed_policy_mismatch")
        return cls(owner, edited, metadata, original, proposed, previous)

    def review(self) -> None:
        changes = {}
        for name, grant in self.after.profiles.items():
            old = asdict(self.before.profiles[name])
            changes[name] = {
                key: {"before": old[key], "after": value}
                for key, value in asdict(grant).items()
                if value != old[key]
            }
        print(
            json.dumps(
                {
                    "runner_id": self.before.runner_id,
                    "release": self.release.name,
                    "grant_changes": changes,
                    "effective_policy_diff": {
                        name: list(
                            unified_diff(
                                self.original[name].splitlines(keepends=True),
                                text.splitlines(keepends=True),
                                fromfile="installed",
                                tofile="proposed",
                            )
                        )
                        for name, text in self.proposed.items()
                        if text != self.original[name]
                    },
                    "old_policy_hashes": hashes(self.original),
                    "new_policy_hashes": hashes(self.proposed),
                    "old_authority": self.before.authority_hash(),
                    "new_authority": self.after.authority_hash(),
                },
                indent=2,
                sort_keys=True,
            )
        )

    def reserve(self, decision_id: str | None = None) -> Transaction:
        # Existing bootstrap workers understand needs_attention: admission stays
        # closed and they never attempt a release switch or quarantine this SHA.
        payload = canonical(asdict(self))
        atomic_write(self.root / "grant-change.json", payload.decode())
        intent = Transaction(
            decision_id or str(uuid4()),
            self.release.name,
            self.release.name,
            self.before.authority_hash(),
            phase="needs_attention",
            reason="grant_drain_" + digest(payload),
        )
        save(self.root / "transaction.json", intent)
        return intent

    @classmethod
    def read(cls, owner: Enrollment, intent: Transaction) -> "GrantChange":
        root = Path(owner.root)
        payload = (root / "grant-change.json").read_bytes()
        if intent.reason not in {"grant_drain_" + digest(payload), "grant_stop_" + digest(payload)}:
            raise UpdateError("grant_journal_mismatch")
        data = json.loads(payload)
        for key in ("before", "after"):
            data[key] = Enrollment.parse(data[key])
        if data["previous"]:
            data["previous"] = Transaction(**data["previous"])
        change = cls(**data)
        if (
            owner not in (change.before, change.after)
            or intent.authority != change.before.authority_hash()
            or intent.previous != change.release.name
            or current(root) != intent.previous
        ):
            raise UpdateError("grant_recovery_binding_mismatch")
        return change

    def check(self, intent: Transaction) -> Enrollment:
        owner = installed(self.root / "enrollment.json")
        if transaction(self.root) != intent or GrantChange.read(owner, intent) != self:
            raise UpdateError("grant_transaction_changed")
        return owner

    def publish(self, intent: Transaction, *, restore: bool) -> None:
        live = self.check(intent)
        if not restore and live != self.before:
            raise UpdateError("owner_changed")
        target = self.before if restore else self.after
        texts = self.original if restore else self.proposed
        release = self.release
        # Reconstruct the *old* seal even after partial writes. Only the reviewed
        # rendered files may differ. Never bless drift elsewhere in the tree.
        entries = tree_entries(release)
        for name, text in self.original.items():
            key = f"rendered/{name}.md"
            old = profile_entry(text)
            new = profile_entry(self.proposed[name])
            if entries.get(key) not in {old, new}:
                raise UpdateError("unexpected_profile_drift")
            entries[key] = old
        if digest(canonical(entries)) != self.metadata["seal_sha256"]:
            raise UpdateError("generation_integrity_failed")
        for name, text in texts.items():
            key = f"rendered/{name}.md"
            entries[key] = profile_entry(text)
            self.write(release / key, text)
        seal = canonical(entries)
        self.write(release / "generation-seal.json", seal.decode())
        metadata = dict(
            self.metadata,
            authority=target.authority_hash(),
            policy_hashes=hashes(texts),
            seal_sha256=digest(seal),
        )
        self.write(release / "generation.json", canonical(metadata).decode())
        verify_generation(release, target)
        if self.check(intent) != live:
            raise UpdateError("owner_changed")
        save(self.root / "enrollment.json", target)

    def write(self, path: Path, content: str) -> None:
        # Keep even SIGKILL leftovers outside the sealed generation.
        staged = self.root / ".grant-staged"
        atomic_write(staged, content)
        staged.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    async def restart(self, engine: Engine, intent: Transaction, *, restore: bool) -> None:
        expected = self.before if restore else self.after
        self.check(intent)
        await engine.supervisor.binding()
        await engine.supervisor.service("stop")
        self.publish(intent, restore=restore)
        await engine.supervisor.service("start")
        await engine.verify(intent, self.release.name)
        if self.check(intent) != expected:
            raise UpdateError("owner_changed")
        metadata = verify_generation(self.release, expected)
        if metadata["policy_hashes"] != hashes(self.original if restore else self.proposed):
            raise UpdateError("grant_policy_mismatch")

    def finish(self, engine: Engine, intent: Transaction, phase: str) -> None:
        restored = phase != "committed"
        owner = self.before if restored else self.after
        result = replace(
            intent, phase=phase, reason="grant_" + phase, authority=owner.authority_hash()
        )
        # This write reopens admission. No rollback on a subsequent receipt error.
        engine.record(self.previous if restored and self.previous else result)
        engine.receipt(result)
        (self.root / "grant-change.json").unlink(missing_ok=True)
        print(
            json.dumps(
                {
                    "phase": phase,
                    "policy_hashes": hashes(self.original if restored else self.proposed),
                }
            )
        )

    async def apply(self, edited: Path | None, *, decision: "Approval | None" = None) -> None:
        if (edited is None) == (decision is None):
            raise UpdateError("grant_source_required")
        engine = Engine(self.before)
        await engine.supervisor.binding()
        intent = self.reserve(decision.id if decision else None)
        try:
            await engine.drain(intent)
            status = await engine.supervisor.status(intent.id)
            if not (
                status["maintenance"]
                and status["idle"]
                and intent.before_boot
                and status["boot_id"] == intent.before_boot
                and status["generation"] == self.metadata
            ):
                raise UpdateError("service_generation_mismatch")
            if self.check(intent) != self.before or (
                edited is not None and proposal(edited, self.before) != self.after
            ):
                raise UpdateError("owner_changed")
            if verify_generation(self.release, self.before) != self.metadata:
                raise UpdateError("generation_changed")
            await engine.supervisor.binding()
            if decision and not supports_recovery(await engine.supervisor.recovery_anchor()):
                raise UpdateError("policy_timer_changed")
            if decision and time.time() >= decision.expires_at:
                raise UpdateError("policy_decision_expired")
        except Exception:
            if transaction(self.root) == intent:
                self.finish(engine, intent, "deferred")
            raise
        intent.reason = intent.reason.replace("grant_drain_", "grant_stop_")
        engine.record(intent)
        try:
            await self.restart(engine, intent, restore=False)
        except Exception:
            await self.restart(engine, intent, restore=True)
            self.finish(engine, intent, "rolled_back")
            raise
        self.finish(engine, intent, "committed")


async def recover(owner: Enrollment) -> None:
    intent = transaction(Path(owner.root))
    if not intent or not intent.pending_grant:
        raise UpdateError("no_pending_grant")
    change = GrantChange.read(owner, intent)
    print(
        json.dumps({"runner_id": owner.runner_id, "restore_policy_hashes": hashes(change.original)})
    )
    confirm(owner, "restore")
    await restore_change(change, intent)


async def restore_change(change: GrantChange, intent: Transaction) -> None:
    engine = Engine(change.before)
    if intent.reason.startswith("grant_stop_"):
        if not intent.before_boot or not intent.inventory:
            raise UpdateError("grant_journal_mismatch")
        await change.restart(engine, intent, restore=True)
        change.finish(engine, intent, "rolled_back")
    else:
        if change.check(intent) != change.before:
            raise UpdateError("owner_changed")
        verify_generation(change.release, change.before)
        change.finish(engine, intent, "deferred")


async def run(path: Path, edited: Path | None, apply: bool) -> None:
    owner_terminal()
    owner = installed(path)
    with installation_lock(owner), settings_lock(owner):
        if installed(path) != owner:
            raise UpdateError("owner_changed")
        if edited is None:
            await recover(owner)
            return
        change = GrantChange.prepare(owner, proposal(edited, owner))
    change.review()
    if not apply:
        return
    confirm(owner, "apply")
    with installation_lock(owner), settings_lock(owner):
        if (
            installed(path) != owner
            or GrantChange.prepare(owner, proposal(edited, owner)) != change
        ):
            raise UpdateError("grant_review_stale")
        await change.apply(edited)
