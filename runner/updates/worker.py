"""Timer entry point: daily idle checks with durable bounded backoff and recovery."""

import asyncio
import secrets
import time
from pathlib import Path

from .bundle import download, stage, validate_owner
from .engine import Engine
from .github import GitHub
from .manifest import MAX_MANIFEST, accept, trusted_keys, verify
from .models import ACTIVE, Enrollment, Receipt, UpdateError
from .state import current, emit, installation_lock, save, schedule, transaction

DAY = 86400


def next_delay(failures: int) -> int:
    return min(DAY * (2 ** min(failures, 3)) + secrets.randbelow(7201), 7 * DAY)


async def tick(enrollment_path: Path, force: bool = False) -> None:
    owner = Enrollment.load(enrollment_path)
    with installation_lock(owner):
        root = Path(owner.root)
        engine = Engine(owner)
        try:
            pending = transaction(root)
        except (ValueError, TypeError, OSError):
            emit(
                owner, Receipt(owner.runner_id, "feed", "needs_attention", "journal_unreadable", 0)
            )
            return  # never clear a corrupt maintenance journal or reset the anti-replay floor
        if pending and pending.phase in ACTIVE:
            await engine.recover()  # recovery runs even when updates have been disabled
            return
        try:
            state = schedule(root)
        except (ValueError, TypeError, OSError):
            emit(
                owner, Receipt(owner.runner_id, "feed", "needs_attention", "schedule_unreadable", 0)
            )
            return
        if not owner.enabled:
            return
        now = int(time.time())
        # Clamp backward clock jumps, without creating a catch-up loop.
        if state.next_check > now + 8 * DAY:
            state.next_check = now + DAY
            save(root / "schedule.json", state)
        if not force and now < state.next_check:
            return
        release_id = "feed"
        manifest_path = root / "download.manifest"
        bundle_path = root / "download.tar.gz"
        try:
            validate_owner(owner)
            status = await engine.supervisor.status()
            engine.validate_status(status)
            if not status["idle"]:
                emit(owner, Receipt(owner.runner_id, release_id, "deferred", "busy", now))
                return  # timer revisits; no release network traffic while busy
            state.last_attempt = now
            state.next_check = now + next_delay(state.failures)
            save(root / "schedule.json", state)  # reserve daily check before network I/O
            manifest_path.unlink(missing_ok=True)
            github = GitHub(owner) if owner.feed.startswith("github://") else None
            release = None
            if github:
                async with asyncio.timeout(300):
                    release = await github.discover(owner, manifest_path)
                if release is None:
                    state.failures = 0
                    state.next_check = now + next_delay(0)
                    save(root / "schedule.json", state)
                    emit(
                        owner,
                        Receipt(owner.runner_id, "feed", "deferred", "no_eligible_release", now),
                    )
                    return
            else:
                await download(owner.feed, manifest_path, MAX_MANIFEST)
            if owner.trust == "github":
                if github is None or release is None:
                    raise UpdateError("github_provenance_required")
                async with asyncio.timeout(300):
                    manifest = await github.metadata(release, manifest_path)
            else:
                manifest = verify(manifest_path.read_bytes(), trusted_keys(owner, state))
            if release and manifest.url != release.bundle_url:
                raise UpdateError("github_bundle_binding_mismatch")
            if release and (
                manifest.sequence != release.sequence or manifest.size != release.bundle_size
            ):
                raise UpdateError("github_metadata_mismatch")
            accept(manifest, owner, state)
            save(root / "schedule.json", state)
            release_id = manifest.sha256
            if owner.pin and owner.pin != release_id:
                emit(owner, Receipt(owner.runner_id, release_id, "held", "owner_pin", now))
                return
            if release_id in state.quarantined:
                emit(owner, Receipt(owner.runner_id, release_id, "held", "quarantined", now))
                return
            if release_id == current(root):
                finished = transaction(root)
                if finished and finished.phase == "committed":
                    engine.receipt(finished)
                state.failures = 0
                state.next_check = now + next_delay(0)
                save(root / "schedule.json", state)
                return
            bundle_path.unlink(missing_ok=True)
            if github and release:
                await github.asset(release.bundle_id, bundle_path, manifest.size)
            else:
                await download(manifest.url, bundle_path, manifest.size)
            await stage(bundle_path, manifest, owner)
            # Owner disable/pin/authority changes during download take effect before reservation.
            latest = Enrollment.load(enrollment_path)
            if not latest.enabled or latest != owner:
                emit(owner, Receipt(owner.runner_id, release_id, "deferred", "owner_changed", now))
                return
            await engine.apply(release_id)
            state = schedule(root)  # rollback may have quarantined the candidate
            result = transaction(root)
            state.failures = state.failures + 1 if result and result.phase == "blocked" else 0
            state.next_check = now + next_delay(state.failures)
            save(root / "schedule.json", state)
        except Exception as exc:
            state = schedule(root)
            state.failures += 1
            state.next_check = now + next_delay(state.failures)
            save(root / "schedule.json", state)
            reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
            transient = reason in {
                "download_unavailable",
                "github_rate_limited",
                "TimeoutError",
                "ClientConnectorError",
                "ClientConnectionError",
            }
            phase = "deferred" if transient and state.failures < 3 else "blocked"
            capabilities = exc.capabilities if isinstance(exc, UpdateError) else []
            emit(
                owner,
                Receipt(
                    owner.runner_id,
                    release_id,
                    phase,
                    reason,
                    now,
                    required_capabilities=capabilities,
                ),
            )
        finally:
            manifest_path.unlink(missing_ok=True)
            bundle_path.unlink(missing_ok=True)
