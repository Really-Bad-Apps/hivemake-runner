"""HM_ROLLOUT_ONLY — TEMPORARY. Remove after central rollout (Jason, 2026-12-31)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from runner import local_policy, rollout_only
from runner.admin_policy import ADMIN, FIELD
from runner.build_info import RunningBuild
from runner.central import Admission, admit
from runner.dispatch_auth import Lease
from runner.instructions import load_instructions
from runner.manager import Manager
from tests import test_signed_dispatch as signed
from tests.test_admin_policy import make_host

lease = signed.lease


@pytest.mark.parametrize("profile", [signed.READ_ONLY, signed.WORKSPACE])
def test_HM_ROLLOUT_ONLY_scope_and_drift(manager: Manager, lease: Lease, profile: str) -> None:
    root = signed.install(manager, lease, profile)
    manager.lease = lease
    data = signed.central_message(lease, profile)
    local = load_instructions(profile, manager.config.instruction_profiles)
    data["rollout_local_sha256"] = local.sha256

    def parse() -> Admission:
        return admit(
            signed.pack(data),
            data["target"]["execution_id"],
            lease,
            manager.agents,
            manager=manager,
        )

    with pytest.raises(ValueError):
        parse()
    manager.running_build = RunningBuild("a" * 40, "b" * 64, 16, "linux", "stable")
    actual = parse()
    assert not actual.instructions.central
    assert actual.instructions.text == local.text
    assert actual.receipt["effective_policy_sha256"] == local.sha256
    assert actual.instructions.private_limits == signed.PRIVATE
    local_policy.check_current(manager, actual.instructions)
    active = signed.override(root, profile)
    signed.delegated.load(manager, active)
    with pytest.raises(ValueError):
        local_policy.check_current(manager, actual.instructions)
    with pytest.raises(ValueError):
        parse()
    data["rollout_local_sha256"] = manager.policy_hashes[profile]
    delegated = parse().instructions
    assert "Delegated fixture boundary" in delegated.text
    local_policy.check_current(manager, delegated)
    (root / "enrollment.json").unlink()
    with pytest.raises(ValueError):
        parse()


@pytest.mark.parametrize("mode", ["fixed", "compose", "delegated"])
def test_HM_ROLLOUT_ONLY_admin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    host = make_host(tmp_path, monkeypatch, mode)
    host.running_build = RunningBuild("a" * 40, "b" * 64, 16, "linux", "stable")
    agent = SimpleNamespace(instruction_profile=ADMIN, workspace=str(tmp_path), harness="claude")
    host.agents = {"demo": agent}
    target = host.data["target"] | {
        "workspace_sha256": signed.digest(str(tmp_path).encode()),
        "harness": "claude",
    }
    host.lease = SimpleNamespace(targets={"demo": target})
    if mode == "delegated":
        signed.delegated.load(host, signed.delegated.read(host.root))
    current = rollout_only.current(host, "demo")
    assert current.sha256 == target[FIELD] and not current.central
    if mode == "compose":
        host.compose.write_text("services: {other: {image: dummy}}")
        with pytest.raises(ValueError):
            rollout_only.current(host, "demo")
