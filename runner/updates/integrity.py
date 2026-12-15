"""Generation boundaries and a durable seal for locally prepared environments."""

import hashlib
import json
import os
from pathlib import Path

from ..upgrade_state import atomic_write
from .models import HEX, Enrollment, UpdateError, canonical, digest


def generation_path(root: Path, release_id: str) -> Path:
    if not isinstance(release_id, str) or not HEX.fullmatch(release_id):
        raise UpdateError("invalid_generation")
    path = root / "releases" / release_id
    if path.resolve() != path:
        raise UpdateError("generation_path_escape")
    return path


def tree_entries(root: Path) -> dict[str, str]:
    entries = {}
    for directory, children, files in os.walk(root, followlinks=False):
        children[:] = sorted(name for name in children if name != "__pycache__")
        base = Path(directory)
        for name in sorted(children + files):
            path = base / name
            relative = path.relative_to(root).as_posix()
            if relative in {"generation.json", "generation-seal.json"} or name.endswith(".pyc"):
                continue
            if path.is_symlink():
                entries[relative] = "link:" + os.readlink(path)
            elif path.is_file():
                with path.open("rb") as source:
                    entries[relative] = (
                        str(path.stat().st_mode & 0o777)
                        + ":"
                        + hashlib.file_digest(source, "sha256").hexdigest()
                    )
            elif not path.is_dir():
                raise UpdateError("generation_special_file")
    return entries


def seal(root: Path) -> str:
    content = canonical(tree_entries(root))
    atomic_write(root / "generation-seal.json", content.decode())
    return digest(content)


def verify_generation(root: Path, owner: Enrollment) -> dict:
    metadata = json.loads((root / "generation.json").read_text())
    if metadata["authority"] != owner.authority_hash() or metadata["release"] != root.name:
        raise UpdateError("generation_authority_mismatch")
    content = (root / "generation-seal.json").read_bytes()
    if digest(content) != metadata.get("seal_sha256") or json.loads(content) != tree_entries(root):
        raise UpdateError("generation_integrity_failed")
    return metadata


def supports_recovery(release: Path) -> bool:
    return sealed_worker(release, legacy=False)


def sealed_worker(release: Path, *, legacy: bool) -> bool:
    """Verify the retained timer code independently of the current grant authority."""
    metadata = json.loads((release / "generation.json").read_text())
    content = (release / "generation-seal.json").read_bytes()
    if metadata["release"] != release.name or digest(content) != metadata["seal_sha256"]:
        return False
    entries = json.loads(content)
    interpreter = release / ".venv/bin/python"
    if (
        interpreter.parent.resolve() != interpreter.parent
        or not interpreter.is_file()
        or not os.access(interpreter, os.X_OK)
    ):
        return False
    if interpreter.is_symlink():
        identity = "link:" + os.readlink(interpreter)
    else:
        identity = f"{interpreter.stat().st_mode & 0o777}:{digest(interpreter.read_bytes())}"
    if entries.get(".venv/bin/python") != identity:
        return False
    modules = {
        "cli",
        "enroll",
        "worker",
        "engine",
        "grants",
        "decisions",
        "state",
        "integrity",
        "supervisor",
    }
    if legacy:
        modules -= {"grants", "decisions", "supervisor"}
    names = {f"runner/updates/{module}.py" for module in modules}
    # Validate the inventory in both directions, including package initializers
    # and helpers imported outside runner.updates during journal recovery.
    names.update(key for key in entries if key.startswith("runner/") and key.endswith(".py"))
    names.update(
        path.relative_to(release).as_posix() for path in (release / "runner").rglob("*.py")
    )
    for name in names:
        path = release / name
        if path.resolve() != path or not path.is_file():
            return False
        code = path.read_bytes()
        if entries.get(name) != f"{path.stat().st_mode & 0o777}:{digest(code)}":
            return False
        if (
            not legacy
            and name == "runner/updates/worker.py"
            and b"POLICY_RECOVERY_PROTOCOL = 1" not in code.splitlines()
        ):
            return False
    return True
