"""Synthetic owner enrollment shared by runner and loopback integration tests."""

import json
import os
import sys
from dataclasses import replace
from pathlib import Path

from runner.config import Config
from runner.updates import delegated
from runner.updates.integrity import seal
from runner.updates.models import Enrollment, ProfileGrant, digest
from runner.updates.policies import render
from runner.updates.state import save, switch

PRIVATE = "Synthetic owner boundary α"
RELEASE = "c" * 64


def prepare(
    config: Config, runner_id: str, profile: str, *, assignments: bool = False, signed: bool = True
) -> Path:
    project = config.roots[0]
    state = config.state_dir
    (state / "identity.json").write_text(json.dumps({"id": runner_id}))
    root = state.parent / "updates"
    release = root / "releases" / RELEASE
    (release / "policies").mkdir(parents=True)
    root.chmod(0o700)
    document = {
        "schema": 1,
        "required": [profile],
        "sections": [{"requires": [profile], "text": "LOCAL_TEMPLATE_ONLY"}],
    }
    restriction = PRIVATE
    if assignments:
        template = Path(__file__).resolve().parents[1] / "policies" / (profile + ".json")
        document = json.loads(template.read_bytes())
        restriction += ". Preserve only the individual fixture file exception."
    (release / "policies" / (profile + ".json")).write_text(json.dumps(document))
    settings = dict(
        roots=[str(project)],
        state_dir=str(state),
        socket=str(config.socket),
        commands=config.commands,
        run_timeout=config.run_timeout,
        startup_timeout=config.startup_timeout,
        auto_update=str(root),
        authenticated_dispatch=signed,
        hivemake_url="https://fixture.invalid",
        listen_host="100.64.0.10",
        instruction_profiles={profile: {"file": str(release / "rendered" / (profile + ".md"))}},
    )
    owner_path = state.parent / "owner.yaml"
    owner_path.write_text(json.dumps(settings))
    path = release / "runner.yaml"
    path.write_bytes(owner_path.read_bytes())
    owner = Enrollment(
        runner_id,
        str(root),
        str(owner_path),
        digest(owner_path.read_bytes()),
        str(state),
        str(config.socket),
        "fixture.service",
        os.getuid(),
        "https://fixture.invalid/feed",
        "stable",
        {"fixture": "unused"},
        {profile: ProfileGrant([profile], {}, restriction)},
        str(Path(sys.executable).resolve()),
        "/usr/bin/uv",
        "/usr/bin/node",
        same_account_trust_acknowledged=True,
    )
    save(root / "enrollment.json", owner)
    hashes = render(release, owner)
    (release / "generation.json").write_text(
        json.dumps(
            {
                "release": RELEASE,
                "authority": owner.authority_hash(),
                "policy_hashes": hashes,
                "seal_sha256": seal(release),
            }
        )
    )
    switch(root, RELEASE)
    return path


def override(
    root: Path, profile: str, restriction: str = "Delegated fixture boundary"
) -> delegated.Policy:
    owner = Enrollment.load(root / "enrollment.json")
    active = replace(delegated.initial(owner), restrictions={profile: restriction})
    active.write(root)
    marker = root / delegated.BOUND
    marker.write_text(owner.authority_hash())
    marker.chmod(0o600)
    return active
