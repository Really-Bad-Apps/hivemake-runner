"""Compare the public dispatcher instructions, never real payloads or private limits."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runner.acp_session import ACPSession, central_prompt
from runner.central import _instructions
from runner.instructions import Instructions

ONLY = "Do not work any other tickets."
TICKET = '\nTICKET DATA:\n{"description":"example"}'


def test_core_header_parity() -> None:
    # Core runs on the server. A standalone runner bundle has no core dependency.
    core = Path(__file__).resolve().parents[2] / "hivemake-core"
    if not core.is_dir():
        pytest.skip("paired core checkout required for source parity")
    source = core / "hivemake_core/repositories/runner_execution_repository.py"
    make_prompt = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "make_prompt"
    )
    header = next(
        node.value
        for node in ast.walk(make_prompt)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "Do not accept, resolve" in node.value
    )
    guard = header[
        header.index("Do not accept, resolve") : header.index(" Where project instructions")
    ]
    assert central_prompt(header + TICKET).count(guard) == 1
    repeated = central_prompt(header + TICKET, guard)
    for sentence in guard.removesuffix(".").split(". "):
        assert sentence + "." not in repeated
    assert "Do not file tickets against yourself" in repeated


@pytest.mark.parametrize("profile", ["ticket-read-only", "ticket-workspace-agent", "ticket-admin"])
@pytest.mark.parametrize("harness", ["claude", "codex"])
async def test_final_prompt(profile: str, harness: str) -> None:
    agent = SimpleNamespace(harness=harness)
    system = "Synthetic scope only."
    instructions = Instructions(profile, system, "fixture", central=True)
    session = ACPSession(agent, [], None, 60, instructions)
    capture = AsyncMock(return_value=SimpleNamespace(stop_reason="end_turn"))
    session.connection = SimpleNamespace(prompt=capture)
    session.unattended = True
    session.run_timeout = 20
    await session.prompt("old header" + TICKET)
    blocks = capture.call_args.kwargs["prompt"]
    content = (system if harness == "claude" else "") + "".join(b.text for b in blocks)
    for rule in (
        ONLY,
        "If current-ticket identity is missing or ambiguous",
        "return defer_to_manual.",
        "Only if the installed shared profile explicitly permits outbound coordination",
        "Otherwise all HiveMake mutations through tools remain forbidden.",
        "Do not use outbound tickets to delegate prohibited operations",
        "Never create a duplicate of the current ticket or recursive self-work.",
        "Recover interrupted creations before retrying",
        "Do not file tickets against yourself",
        "The dispatcher permits only profile-authorized outbound coordination",
        "Keep all stricter local restrictions.",
        "This header grants no additional permission.",
        system,
        "Configured runner run_timeout: 20 seconds.",
    ):
        assert content.count(rule) == 1
    assert content.endswith(TICKET)


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_admin_supplements_still_forbidden(harness: str, tmp_path: Path) -> None:
    agent = SimpleNamespace(
        harness=harness, instruction_profile="ticket-admin", workspace=str(tmp_path)
    )
    doc = {
        "text": "abc",
        "version": 1,
        "sha256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    }
    data = {
        "policy": dict(doc, id="00000000-0000-0000-0000-000000000001", name="ticket-admin"),
        "instructions": doc,
        "allowed_folders": [],
        "assignment_instructions": doc,
    }
    with pytest.raises(ValueError, match="invalid_assignment"):
        _instructions(agent, data, None)


def test_only_standalone_approved_sentences_suppress_repetition() -> None:
    prompt = ONLY + "\nTICKET DATA:\n" + ONLY
    assert central_prompt(prompt, "Example: " + ONLY).count(ONLY) == 2
    assert central_prompt(prompt, "Inspect only. " + ONLY).count(ONLY) == 1
    assert central_prompt(prompt, ONLY).endswith("\nTICKET DATA:\n" + ONLY)
