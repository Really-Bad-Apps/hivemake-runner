"""One actionable report per release; no per-host tickets or notifications."""

import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from ..upgrade_state import atomic_write
from .models import Receipt, canonical, digest

ACTIONS = {
    "permission_expansion": "Review the signed capability delta once for the listed cohort, or publish a compatible release.",
    "rollback_failed": "Restore the recorded known-good generation on affected installations; admission remains closed.",
    "untrusted_manifest": "Check the release signature and enrolled trust root; do not bypass verification.",
    "owner_configuration_changed": "Reconcile owner configuration and re-enroll its digest; do not overwrite local restrictions.",
    "quarantined": "Publish a corrected release; the previous generation continues running.",
}


@dataclass
class Group:
    phase: str
    reason: str
    installations: list[str] = field(default_factory=list)
    action: str = ""
    required_capabilities: list[str] = field(default_factory=list)


@dataclass
class ReleaseReport:
    release: str
    groups: list[Group]
    actionable: bool
    fingerprint: str = ""


def aggregate(receipts: list[Receipt]) -> list[ReleaseReport]:
    latest = {}
    for receipt in receipts:
        key = (receipt.release, receipt.runner_id)
        if key not in latest or receipt.updated_at > latest[key].updated_at:
            latest[key] = receipt
    successes = {}
    for receipt in latest.values():
        if receipt.phase == "committed":
            previous = successes.get(receipt.runner_id)
            if previous is None or receipt.updated_at > previous.updated_at:
                successes[receipt.runner_id] = receipt
    releases = {}
    for receipt in latest.values():
        success = successes.get(receipt.runner_id)
        if (
            success
            and success.release != receipt.release
            and success.updated_at > receipt.updated_at
            and receipt.phase in {"blocked", "needs_attention", "rolled_back", "held", "deferred"}
        ):
            receipt = replace(receipt, phase="superseded")
        groups = releases.setdefault(receipt.release, {})
        key = (receipt.phase, receipt.reason)
        group = groups.setdefault(key, Group(*key))
        group.installations.append(receipt.runner_id)
        group.required_capabilities = sorted(
            set(group.required_capabilities + receipt.required_capabilities)
        )
    reports = []
    for release, grouped in sorted(releases.items()):
        groups = []
        actionable = False
        for key in sorted(grouped):
            group = grouped[key]
            group.installations.sort()
            if group.phase in {"blocked", "needs_attention", "rolled_back"} or (
                group.phase == "held" and group.reason == "quarantined"
            ):
                group.action = ACTIONS.get(
                    group.reason,
                    "Inspect the retained receipts and correct this shared cause before retrying.",
                )
                actionable = True
            groups.append(group)
        report = ReleaseReport(release, groups, actionable)
        report.fingerprint = digest(canonical([asdict(group) for group in groups if group.action]))
        reports.append(report)
    return reports


def publish_local(receipts: list[Receipt], destination: Path) -> list[ReleaseReport]:
    reports = aggregate(receipts)
    previous = json.loads(destination.read_text()) if destination.exists() else []
    fingerprints = {r["release"]: r["fingerprint"] for r in previous}
    previously_actionable = {r["release"] for r in previous if r["actionable"]}
    atomic_write(destination, json.dumps([asdict(r) for r in reports], indent=2) + "\n")
    return [
        r
        for r in reports
        if (r.actionable or r.release in previously_actionable)
        and fingerprints.get(r.release) != r.fingerprint
    ]
