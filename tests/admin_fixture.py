"""Synthetic sealed generation. Only public inputs and a digest leave this process."""

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from runner import compose_scope
from runner.admin_policy import ADMIN
from runner.admin_policy import compose as compose_admin
from runner.instructions import UNATTENDED_TURN_INSTRUCTIONS, PolicyText, load_instructions
from runner.updates import delegated
from runner.updates.integrity import seal
from runner.updates.models import Enrollment, ProfileGrant, digest
from runner.updates.policies import MARKER, render
from runner.updates.state import save, switch

RELEASE = "c" * 64
PRIVATE = "PRIVATE_FIXTURE_LIMIT"
PROCEDURE = "Before maintenance, record the initial health of each requested service."
TEMPLATE = (Path(__file__).resolve().parents[1] / "policies/ticket-admin.json").read_text()


def fake_identity() -> None:
    compose_scope.socket = SimpleNamespace(gethostname=Mock(return_value="synthetic-host"))
    compose_scope.pwd = SimpleNamespace(
        getpwuid=Mock(return_value=SimpleNamespace(pw_name="fixture"))
    )


def grant_for(compose: Path, mode: str) -> ProfileGrant:
    values = dict.fromkeys(MARKER.findall(TEMPLATE), "NONE")
    values.update(
        HOSTNAME="synthetic-host",
        OS_USER="fixture",
        COMPOSE_PROJECT=f"{compose} synthetic",
    )
    if mode == "compose":
        values["HOST_RESERVED_SERVICES"] = "reservedproxy"
        return ProfileGrant([ADMIN, "compose-derived"], values, PRIVATE)
    assert mode in ("fixed", "delegated")
    del values["HOST_RESERVED_SERVICES"]
    values["OWNED_SERVICES"] = "privateapp, fixedworker"
    return ProfileGrant([ADMIN], values, PRIVATE + " exclude reservedproxy")


def prepare(fixture: Path, runner_id: str, mode: str = "compose") -> dict:
    state = fixture / "state"
    state.mkdir()
    (state / "identity.json").write_text(json.dumps({"id": runner_id}))
    compose = fixture / "compose.yml"
    compose.write_text(
        "name: synthetic\nservices: {privateapp: {image: dummy}, reservedproxy: {image: dummy}}"
    )
    compose.chmod(0o600)
    root = fixture / "updates"
    release = root / "releases" / RELEASE
    (release / "policies").mkdir(parents=True)
    root.chmod(0o700)
    (release / "policies/ticket-admin.json").write_text(TEMPLATE)
    profile = release / "rendered/ticket-admin.md"
    commands = {
        h: [sys.executable, str(Path(__file__).with_name("fake_agent.py").resolve())]
        for h in ("codex", "claude")
    }
    config = dict(
        roots=[str(fixture / "project")],
        socket=str(fixture / "local.sock"),
        state_dir=str(state),
        commands=commands,
        auto_update=str(root),
        authenticated_dispatch=True,
        hivemake_url="https://fixture.invalid",
        listen_host="100.64.0.10",
        instruction_profiles={ADMIN: {"file": str(profile)}},
    )
    path = fixture / "owner.yaml"
    path.write_text(json.dumps(config))
    (release / "runner.yaml").write_bytes(path.read_bytes())
    grant = grant_for(compose, mode)
    owner = Enrollment(
        runner_id,
        str(root),
        str(path),
        digest(path.read_bytes()),
        str(state),
        config["socket"],
        "fixture.service",
        os.getuid(),
        "https://fixture.invalid/feed",
        "stable",
        {"test": "unused"},
        {ADMIN: grant},
        str(Path(sys.executable).resolve()),
        "/usr/bin/uv",
        "/usr/bin/node",
        same_account_trust_acknowledged=True,
    )
    save(root / "enrollment.json", owner)
    hashes = render(release, owner)
    metadata = dict(
        release=RELEASE,
        state_format=1,
        authority=owner.authority_hash(),
        policy_hashes=hashes,
        seal_sha256=seal(release),
        revision="a" * 40,
    )
    (release / "generation.json").write_text(json.dumps(metadata))
    switch(root, RELEASE)
    if mode == "delegated":
        active = replace(
            delegated.initial(owner),
            restrictions={ADMIN: PRIVATE + " delegated exclusion reservedproxy"},
        )
        active.write(root)
        marker = root / delegated.BOUND
        marker.write_text(owner.authority_hash())
        marker.chmod(0o600)
        profile = PolicyText(active.render(owner, release)[ADMIN])
    legacy = load_instructions(ADMIN, {ADMIN: profile})
    return {
        "procedure": PROCEDURE,
        "rules": UNATTENDED_TURN_INSTRUCTIONS,
        "effective": compose_admin(legacy, PROCEDURE).sha256,
        "scope": legacy.sha256,
    }


if __name__ == "__main__":
    fake_identity()
    print(json.dumps(prepare(Path(sys.argv[1]), *sys.argv[2:])))
