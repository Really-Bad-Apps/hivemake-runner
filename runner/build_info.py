"""Startup snapshot of the executing payload, independent of updater settings.

A source checkout without build metadata is deliberately unknown. Reading git
HEAD during a heartbeat could describe code that this process never loaded.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RunningBuild:
    source_sha: str
    build_id: str | None = None
    release_sequence: int | None = None
    platform: str | None = None
    channel: str | None = None


def capture_running_build(payload: Path) -> RunningBuild | None:
    """Read only metadata next to the executing module, never updater state."""
    try:
        source = json.loads((payload / "source.json").read_text())
        revision = source["revision"]
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
            return None
        manifest_path = payload / "manifest.json"
        if not manifest_path.exists():
            return RunningBuild(source_sha=revision)
        manifest = json.loads(manifest_path.read_text())
        if manifest["revision"] != revision:
            return None
        sequence = manifest["sequence"]
        build_id = manifest["sha256"]
        if type(sequence) is not int or sequence < 1:
            return None
        if not isinstance(build_id, str) or not re.fullmatch(r"[a-f0-9]{64}", build_id):
            return None
        for name in ("platform", "channel"):
            value = manifest[name]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
                return None
        return RunningBuild(revision, build_id, sequence, manifest["platform"], manifest["channel"])
    except (OSError, ValueError, KeyError, TypeError):
        # Missing or damaged provenance must never prevent the runner starting.
        return None
