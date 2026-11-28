"""Shared instruction files, snapshotted once per runner session."""

import hashlib
import re
from dataclasses import dataclass

PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_INSTRUCTION_BYTES = 65536

UNATTENDED_TURN_INSTRUCTIONS = """Unattended execution lifecycle:
This dispatched run has one turn. Returning end_turn ends the run and closes the
session; background notifications will not resume it. Do not use run_in_background,
Monitor-style tools, detached shell jobs, or background agents to wait for results.
Use bounded foreground waits within the remaining run budget. If a tool already
returned a task/session ID, collect its result in this same turn using the tool's
foreground wait/output mechanism; do not start the operation again. Do not end
with a promise to wait. Before returning, account for every operation you started
and return the dispatcher's requested structured outcome, including completed
side effects, evidence, failures and remaining work. If completion cannot be
confirmed within the budget, report that uncertainty through the requested
outcome format and request the appropriate human handling. Never claim success
or retry a mutation merely because its outcome is missing. The supported runner
self-upgrade handoff, when authorized by installed policy, is the sole exception:
return its runner_upgrade acknowledgement as documented; its durable supervisor
owns completion.
"""


class InstructionError(ValueError):
    pass


@dataclass(frozen=True)
class Instructions:
    profile: str
    text: str
    sha256: str

    def metadata(self, harness):
        return {
            "profile": self.profile,
            "sha256": self.sha256,
            "delivery": "system_prompt_append" if harness == "claude" else "initial_prompt",
        }


def load_instructions(name, profiles):
    if name is None:
        return None
    path = profiles.get(name)
    if path is None:
        raise InstructionError("instruction_profile_not_found")
    try:
        with path.open("rb") as source:
            content = source.read(MAX_INSTRUCTION_BYTES + 1)
        if len(content) > MAX_INSTRUCTION_BYTES:
            raise InstructionError("instruction_profile_too_large")
        text = content.decode("utf-8")
        if not text.strip() or "\x00" in text:
            raise InstructionError("instruction_profile_invalid")
    except (OSError, UnicodeError):
        raise InstructionError("instruction_profile_unreadable") from None
    return Instructions(name, text, hashlib.sha256(content).hexdigest())
