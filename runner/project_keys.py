"""Recognize a project by a fingerprint of its HiveMake key. Keys never leave this module."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

PREFIX = "key-"
FINGERPRINT = 48
PROFILE = "ticket-read-only"
DUPLICATE = "duplicate_project_key"
LIMIT = 1024 * 1024
MARKER = re.compile(PREFIX + "[a-f0-9]{" + str(FINGERPRINT) + "}")
# Agent keys only. Owner and policy credentials do not identify a project.
KEY = re.compile(r"(?<![A-Za-z0-9_])hm_(?!owner_|policy_)[A-Za-z0-9_.-]{20,200}")


@dataclass(frozen=True)
class Project:
    workspace: Path
    harness: str
    markers: frozenset[str]


def _markers(path: Path) -> frozenset[str]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > LIMIT:
            return frozenset()
        text = path.read_text()
    except (OSError, UnicodeError):
        return frozenset()
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    found = set()
    for key in KEY.findall("\n".join(lines)):
        found.add(PREFIX + hashlib.sha256(key.encode()).hexdigest()[:FINGERPRINT])
    return frozenset(found)


def read(base: Path, files: list[str], dirs: list[str]) -> Project | None:
    """Claude and Codex project settings only, never the account's own settings."""
    if base == Path.home():
        return None
    claude = _markers(base / ".mcp.json") if ".mcp.json" in files else frozenset()
    codex = frozenset()
    if ".codex" in dirs and not (base / ".codex").is_symlink():
        codex = _markers(base / ".codex" / "config.toml")
    markers = claude | codex
    if not markers:
        return None
    return Project(base.resolve(), "codex" if codex else "claude", markers)


def select(
    projects: list[Project], declared: list[Project], connected: dict[str, str]
) -> tuple[list[Project], list[Project]]:
    """Return usable and ambiguous projects. Each result has exactly one marker.

    A declared project (agent.yaml) always wins. A copy inside the project that
    owns the key is ignored, as is a working copy kept inside another project
    when only one independent folder remains. A connected folder (marker to
    workspace digest) keeps its agent. Anything else is never guessed.
    """
    roots = {project.workspace for project in (*projects, *declared)}
    taken = {marker for project in declared for marker in project.markers}
    owners: dict[str, list[Project]] = {}
    for project in sorted(projects, key=_depth):
        for marker in project.markers - taken:
            known = owners.setdefault(marker, [])
            if not any(other.workspace in project.workspace.parents for other in known):
                known.append(project)
    usable, ambiguous = [], []
    for marker, found in sorted(owners.items()):
        kept = [
            p
            for p in projects
            if marker in p.markers and digest(p.workspace) == connected.get(marker)
        ]
        if kept:
            found = owners[marker] = kept[:1]
        elif len(found) > 1:
            outside = [p for p in found if roots.isdisjoint(p.workspace.parents)]
            found = outside if len(outside) == 1 else found
        project = found[0]
        single = Project(project.workspace, project.harness, frozenset({marker}))
        others = [m for m, rows in owners.items() if m != marker and project in rows]
        (ambiguous if len(found) > 1 or others else usable).append(single)
    return usable, ambiguous


def declared_only(discovery: dict) -> dict:
    """The projects with an agent.yaml, for checks before and after an update.

    Updaters require an unchanged, fully ready list. Projects found by their key
    come and go by themselves and older releases don't list them.
    """
    agents = [row for row in discovery.get("agents", []) if not MARKER.fullmatch(row["id"])]
    return {**discovery, "agents": agents}


def digest(workspace: Path) -> str:
    return hashlib.sha256(str(workspace).encode()).hexdigest()


def _depth(project: Project) -> tuple[int, str]:
    return len(project.workspace.parts), str(project.workspace)
