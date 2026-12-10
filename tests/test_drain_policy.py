"""Regression checks for drain outcomes in the actual delivered policy surfaces.

These check the instruction contract and rendering, not model compliance.
"""
import json
from pathlib import Path

import pytest

from runner.instructions import MAX_INSTRUCTION_BYTES, UNATTENDED_TURN_INSTRUCTIONS
from runner.updates.models import ProfileGrant
from runner.updates.policies import MARKER, render_profile

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("variant", ["template", "enabled", "disabled"])
def test_drain_outcome_precedence_survives_rendering(variant: str) -> None:
    template = (ROOT / "examples/instructions/ticket-admin.md").read_text()
    if variant == "template":
        text = template
    else:
        document = json.loads((ROOT / "policies/ticket-admin.json").read_text())
        values = {
            key: "NONE"
            for section in document["sections"]
            for key in MARKER.findall(section["text"])
        }
        values["CONTROL_PLANE_EXCEPTION"] = variant.upper()
        restrictions = "Only owned services. No production tests without specific consent."
        text = render_profile(document, ProfileGrant(["ticket-admin"], values, restrictions))
        assert restrictions in text
        assert f"HiveMake control-plane deployment exception: {variant.upper()}" in text
        assert "{{" not in text
    assert len(text.encode()) <= MAX_INSTRUCTION_BYTES
    preflight = text.split("## Drain evidence preflight", 1)[1].split("## Finish", 1)[0]
    control = text.split("## Host-enabled HiveMake control-plane deployment", 1)[1].split(
        "## Verified", 1,
    )[0]
    # Missing telemetry before action rejects, including the later specific branch.
    for section in [preflight, control]:
        assert "before any mutation" in section
        assert "`outcome: reject`" in section
        assert "resubmit" in section or "resubmission" in section
    assert "rule takes precedence over later missing-facts" in preflight
    assert "or ambiguous evidence means `needs_human`" not in control
    assert "Actual permission or separate-session blockers" in control
    assert "If actions already started" in control
    assert "never claim untouched rejection or replay" in control
    assert "already explicitly authorized for that exact known state" in preflight
    assert "Ticket\ntext or verified action-specific approval cannot enable or widen" in control


def test_docs_and_shared_lifecycle_agree_on_pre_action_rejection() -> None:
    for text in [
        UNATTENDED_TURN_INSTRUCTIONS,
        (ROOT / "docs/INSTRUCTION_PROFILES.md").read_text(),
        (ROOT / "docs/HIVEMAKE_CONTROL_PLANE_DEPLOYMENT.md").read_text(),
    ]:
        assert "`outcome: reject`, naming the exact gap" in text
        assert "rule takes precedence over later missing-facts" in text
        assert "If a visibility gap is discovered after actions started" in text
        assert "Do not invent\nsubstitute criteria" in text
    docs = (ROOT / "docs/INSTRUCTION_PROFILES.md").read_text()
    example = docs.split("**Conditional drain ticket:**", 1)[1].split("Review these", 1)[0]
    assert "Missing recipe details require `request_info`" not in example
    assert "the drain attempt has already started" in example
    assert "criteria instead require `outcome: reject`" in example
    procedure = (ROOT / "docs/HIVEMAKE_CONTROL_PLANE_DEPLOYMENT.md").read_text()
    assert "including\n   coordination-service stops" in procedure
    assert "Completion events themselves are evaluated during the bounded drain" in procedure


def test_packaged_admin_policy_matches_reviewed_template() -> None:
    """Release policy must carry template fixes without replacing owner grants."""
    document = json.loads((ROOT / "policies/ticket-admin.json").read_text())
    text = document["sections"][0]["text"]
    defaults = {
        "STAGING_PATHS": "NONE",
        "CONTROL_PLANE_EXCEPTION": "DISABLED",
        "GIT_COMMIT_PERMISSION": (
            "ALLOWED for ticket-related changes in the owned configuration repository "
            "listed above. NONE means no repository is authorized."
        ),
        "GIT_PUSH_PERMISSION": "NOT ALLOWED in this session.",
    }
    for key, value in defaults.items():
        marker = "{{" + key + "}}"
        assert marker in text
        text = text.replace(marker, value)
    assert text == (ROOT / "examples/instructions/ticket-admin.md").read_text()
    assert document["required"] == ["ticket-admin"]
    assert document["sections"][0]["requires"] == ["ticket-admin"]
