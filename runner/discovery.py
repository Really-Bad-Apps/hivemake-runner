"""Opt-in recursive discovery. Ambiguous IDs are never runnable."""

import os
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from . import project_keys
from .instructions import PROFILE_NAME, InstructionError, load_instructions

SKIP = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "venv",
    ".venv",
    "env",
    "__pycache__",
    ".tox",
    ".cache",
    ".pytest_cache",
    ".ruff_cache",
}


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    harness: str
    workspace: str
    instruction_profile: str | None = None

    def to_dict(self):
        return asdict(self)


def discover(roots, commands, instruction_profiles=None, central=(), admins=(), connected=None):
    agents, errors, seen, duplicates = {}, [], set(), set()
    keyed, declared = {}, {}
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            errors.append({"path": str(root), "error": "root_missing_or_symlink"})
            continue

        def on_error(exc):
            errors.append({"path": exc.filename, "error": "directory_unreadable"})

        for directory, dirs, files in os.walk(root, followlinks=False, onerror=on_error):
            base = Path(directory)
            # Both conventional venvs and root-level virtual environments.
            dirs[:] = sorted(d for d in dirs if d not in SKIP and not (base / d).is_symlink())
            if "pyvenv.cfg" in files:
                dirs[:] = [d for d in dirs if d not in {"bin", "lib", "lib64", "include", "share"}]
            marker = base / "agent.yaml"
            project = project_keys.read(base, files, dirs)
            if project:
                (declared if "agent.yaml" in files else keyed)[project.workspace] = project
            if "agent.yaml" not in files or marker in seen:
                continue
            seen.add(marker)
            try:
                if marker.is_symlink() or marker.stat().st_size > 16384:
                    raise ValueError("marker_symlink_or_too_large")
                data = yaml.safe_load(marker.read_text())
                if not isinstance(data, dict) or set(data) - {
                    "version",
                    "id",
                    "name",
                    "harness",
                    "runner",
                }:
                    raise ValueError("invalid_marker_fields")
                if type(data.get("version")) is not int or data["version"] != 1:
                    raise ValueError("unsupported_marker_version")
                agent_id = data.get("id")
                if not isinstance(agent_id, str) or not re.fullmatch(
                    r"[a-z0-9][a-z0-9_-]{0,63}", agent_id
                ):
                    raise ValueError("invalid_agent_id")
                harness = data.get("harness")
                if harness not in ("codex", "claude"):
                    raise ValueError("unsupported_harness")
                name = data.get("name", agent_id)
                if not isinstance(name, str) or not name.strip() or len(name) > 128:
                    raise ValueError("invalid_agent_name")
                runner = data.get("runner", {})
                if not isinstance(runner, dict) or set(runner) - {"instruction_profile"}:
                    raise ValueError("invalid_runner_fields")
                profile = runner.get("instruction_profile")
                if "instruction_profile" in runner and (
                    not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile)
                ):
                    raise ValueError("invalid_instruction_profile")
                agent = Agent(agent_id, name, harness, str(base.resolve()), profile)
                if agent_id in agents or agent_id in duplicates:
                    agents.pop(agent_id, None)
                    duplicates.add(agent_id)
                    errors.append(
                        {
                            "path": str(marker),
                            "error": "duplicate_agent_id",
                            "agent_id": agent_id,
                        }
                    )
                else:
                    agents[agent_id] = agent
            except (OSError, UnicodeError, yaml.YAMLError, ValueError, TypeError):
                errors.append({"path": str(marker), "error": "invalid_marker"})
    unresolved = []
    # A host without the read-only profile keeps its declared agents only.
    if project_keys.PROFILE in (instruction_profiles or {}):
        usable, unresolved = project_keys.select(
            list(keyed.values()), list(declared.values()), connected or {}
        )
        for project in usable:
            agent = _keyed(project)
            agents.setdefault(agent.id, agent)
    rows = []
    for agent in sorted(agents.values(), key=lambda a: a.id):
        command = commands.get(agent.harness)
        ready = bool(command and shutil.which(command[0]))
        unavailable_reason = None if ready else "adapter_not_installed"
        try:
            if agent.id in central and (agent.instruction_profile == "ticket-admin") != (
                agent.id in admins
            ):
                raise InstructionError("admin_import_deferred")
            if agent.id not in central or agent.id in admins:
                load_instructions(agent.instruction_profile, instruction_profiles or {})
        except InstructionError as exc:
            ready, unavailable_reason = False, str(exc)
        rows.append(
            {
                **agent.to_dict(),
                "ready": ready,
                "unavailable_reason": unavailable_reason,
            }
        )
    for project in unresolved:
        # Listed for the owner, never runnable.
        rows.append(
            {
                **_keyed(project).to_dict(),
                "ready": False,
                "unavailable_reason": project_keys.DUPLICATE,
            }
        )
    return agents, {"agents": rows, "errors": errors}


def _keyed(project: project_keys.Project) -> Agent:
    (marker,) = project.markers
    return Agent(
        marker,
        project.workspace.name[:128],
        project.harness,
        str(project.workspace),
        project_keys.PROFILE,
    )
