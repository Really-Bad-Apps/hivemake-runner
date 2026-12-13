"""Owner operator interface. Routine update operation requires no model or host approvals."""

import argparse
import asyncio
import json
import os
import platform
from dataclasses import asdict, replace
from pathlib import Path

from byteforge_loki_logging import flush_logging

from ..logging_setup import setup_logging
from . import grants
from .bundle import validate_owner
from .collector import Source, collect
from .engine import Engine
from .enroll import delegate_worker, launch, prepare
from .launchd import load_environment, prepare_recovery_unit
from .models import Enrollment, Receipt, UpdateError
from .reports import publish_local
from .state import current, emit, installation_lock, public_status, save, settings_lock, transaction
from .worker import tick


async def rollback(path: Path) -> None:
    owner = Enrollment.load(path)
    validate_owner(owner)
    with installation_lock(owner), settings_lock(owner):
        if Enrollment.load(path) != owner:
            raise UpdateError("owner_changed")
        root = Path(owner.root)
        intent = transaction(root)
        if intent and intent.pending_grant:
            raise UpdateError("use_recover_grant")
        if intent is None or intent.previous == intent.candidate:
            raise UpdateError("no_previous_generation")
        if intent.phase == "needs_attention":
            await Engine(owner).restore(intent)
        else:
            candidate = intent.previous
            await Engine(owner).apply(candidate)
        result = transaction(root)
        if result and result.phase in {"committed", "rolled_back"}:
            save(path, replace(owner, pin=current(root)))


def settings(args: argparse.Namespace) -> None:
    owner = Enrollment.load(args.enrollment)
    with settings_lock(owner):
        if Enrollment.load(args.enrollment) != owner:
            raise UpdateError("owner_changed")
        intent = transaction(Path(owner.root))
        if intent and intent.pending_grant:
            raise UpdateError("use_recover_grant")
        update_settings(args, owner)


def update_settings(args: argparse.Namespace, owner: Enrollment) -> None:
    if args.action in {"enable", "disable"}:
        owner = replace(owner, enabled=args.action == "enable")
    elif args.action == "pin":
        owner = replace(owner, pin=args.release)
    elif args.action == "unpin":
        owner = replace(owner, pin=None)
    # Atomic settings writes intentionally don't wait for the worker's lock;
    # it rechecks settings before drain. Recovery always finishes after switch.
    save(args.enrollment, owner)


def validate_repair(args: argparse.Namespace) -> None:
    """Explicit owner operation from verified repair tooling, never timer delegation."""
    owner = Enrollment.load(args.enrollment)
    if not args.acknowledge_owner_recovery:
        raise UpdateError("owner_recovery_acknowledgement_required")
    if platform.system() != "Darwin" or owner.supervisor != "launchd" or os.getuid() != owner.uid:
        raise UpdateError("launchd_account_or_platform_mismatch")
    validate_owner(owner)


async def execute(args: argparse.Namespace) -> None:
    if args.action == "collect":
        sources = [Source(**row) for row in json.loads(args.sources.read_text())]
        changed = await collect(sources, args.output)
        print(json.dumps([asdict(report) for report in changed]))
    elif args.action == "report":
        receipts = [Receipt(**json.loads(path.read_text())) for path in args.receipts]
        changed = publish_local(receipts, args.output)
        print(json.dumps([asdict(report) for report in changed]))
    elif args.action == "prepare-enrollment":
        await prepare(args.enrollment, args.bundle, args.manifest)
    elif args.action == "launch":
        launch(args.enrollment)
    elif args.action in {"tick", "repair-launchd"}:
        try:
            await tick(args.enrollment, args.now)
            if args.action == "repair-launchd":
                owner = Enrollment.load(args.enrollment)
                validate_owner(owner)
                print(json.dumps({"recovery_unit": str(prepare_recovery_unit(owner))}))
        except BlockingIOError:
            if args.action == "repair-launchd":
                raise UpdateError("repair_installation_busy") from None
            pass  # Another update owns the installation. The timer revisits later.
    elif args.action == "apply-grant":
        await grants.run(args.enrollment, args.edited, args.apply)
    elif args.action == "recover-grant":
        await grants.run(args.enrollment, None, False)
    elif args.action == "rollback":
        await rollback(args.enrollment)
    elif args.action == "status":
        root = Path(Enrollment.load(args.enrollment).root)
        intent = transaction(root)
        if intent and intent.pending_grant:
            print(
                json.dumps(
                    {"phase": intent.phase, "reason": "grant_pending", "release": intent.previous}
                )
            )
        else:
            print(json.dumps(public_status(root)))
    else:
        settings(args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in (
        "prepare-enrollment",
        "launch",
        "tick",
        "repair-launchd",
        "rollback",
        "status",
        "enable",
        "disable",
        "pin",
        "unpin",
    ):
        child = sub.add_parser(name)
        child.add_argument("--enrollment", type=Path, required=True)
        if name == "prepare-enrollment":
            child.add_argument("--bundle", type=Path)
            child.add_argument("--manifest", type=Path)
        if name in {"tick", "repair-launchd"}:
            child.add_argument(
                "--now", action="store_true", help="Owner-requested check outside daily schedule"
            )
        if name == "repair-launchd":
            child.add_argument("--acknowledge-owner-recovery", action="store_true")
        if name == "pin":
            child.add_argument("--release", required=True)
    grant = sub.add_parser(
        "apply-grant",
        help="Review an edited enrollment in a separate owner terminal",
        description="Show private grant changes and policy hashes. Ticket sessions prohibited.",
    )
    grant.add_argument("--enrollment", type=Path, required=True, help="Live enrollment.json")
    grant.add_argument(
        "--edited", type=Path, required=True, help="Private copy with profile edits only"
    )
    grant.add_argument(
        "--apply", action="store_true", help="Confirm interactively, drain and restart"
    )
    recovery = sub.add_parser(
        "recover-grant",
        help="Owner only: restore an interrupted grant change",
        description="Use the installed enrollment and private journal from a separate owner terminal.",
    )
    recovery.add_argument("--enrollment", type=Path, required=True)
    report = sub.add_parser("report")
    report.add_argument("--receipts", nargs="+", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    collector = sub.add_parser("collect")
    collector.add_argument("--sources", type=Path, required=True)
    collector.add_argument("--output", type=Path, required=True)
    os.umask(0o077)
    args = parser.parse_args()
    logging_ready = False
    try:
        if args.action == "repair-launchd":
            validate_repair(args)
        if args.action in {"launch", "tick", "repair-launchd"}:
            load_environment(Enrollment.load(args.enrollment))
        if args.action in {"tick", "repair-launchd"}:
            if args.action == "tick":
                delegate_worker(args.enrollment, args.now)
            setup_logging(announce=False)
            logging_ready = True
        asyncio.run(execute(args))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
        if args.action == "tick" or (args.action == "repair-launchd" and logging_ready):
            try:
                if not logging_ready:
                    setup_logging(announce=False)
                owner = Enrollment.load(args.enrollment)
                emit(owner, Receipt(owner.runner_id, "feed", "blocked", reason, 0))
            except Exception:
                pass  # A broken enrollment cannot safely identify a receipt destination.
        if args.action in {"apply-grant", "recover-grant"} and isinstance(exc, BlockingIOError):
            reason = "installation_busy"
        print(json.dumps({"error": reason}))
        raise SystemExit(1) from None
    finally:
        if args.action in {"tick", "repair-launchd"}:
            flush_logging(timeout=5.0)


if __name__ == "__main__":
    main()
