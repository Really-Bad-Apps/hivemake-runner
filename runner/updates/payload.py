"""Assemble an offline release payload from reviewed source and supplied wheel artifacts."""

import argparse
import json
import re
import shutil
import subprocess
import zipfile
from email.parser import Parser
from pathlib import Path

from .bundle import file_hash
from .models import UpdateError


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def wheel_requirements(directory: Path) -> dict[str, str]:
    requirements = {}
    for wheel in sorted(directory.glob("*.whl")):
        with zipfile.ZipFile(wheel) as archive:
            metadata_files = [
                name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_files) != 1:
                raise UpdateError("invalid_wheel_metadata")
            metadata = Parser().parsestr(archive.read(metadata_files[0]).decode())
        name, version = metadata["Name"], metadata["Version"]
        if not name or not version or normalized(name) in requirements:
            raise UpdateError("duplicate_or_invalid_wheel")
        requirements[normalized(name)] = f"{name}=={version} --hash=sha256:{file_hash(wheel)}"
    if not requirements:
        raise UpdateError("wheelhouse_empty")
    return requirements


def check_source_pins(source: Path, requirements: dict[str, str], provenance: dict) -> None:
    pins = {}
    for line in (source / "requirements.txt").read_text().splitlines():
        if not line or line.startswith((" ", "#")):
            continue
        if "==" in line:
            name, version = line.split("==", 1)
            pins[normalized(name)] = version
        elif " @ git+" in line:
            name, url = line.split(" @ ", 1)
            if not re.search(r"@[a-f0-9]{40}$", url):
                raise UpdateError("private_dependency_not_pinned")
            if provenance.get(normalized(name)) != url:
                raise UpdateError("wheel_source_provenance_required")
            pins[normalized(name)] = None
        else:
            raise UpdateError("unsupported_source_pin")
    if set(pins) != set(requirements):
        raise UpdateError("wheelhouse_does_not_match_source_lock")
    for name, version in pins.items():
        wheel_version = requirements[name].split("==", 1)[1].split(" ", 1)[0]
        if version and version != wheel_version:
            raise UpdateError("wheel_version_mismatch")


def assemble(source: Path, wheels: Path, output: Path) -> None:
    revision = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    dirty = subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "status",
            "--porcelain",
            "--",
            "runner",
            "policies",
            "requirements.txt",
            "git-overrides.txt",
            "adapters/package.json",
            "adapters/package-lock.json",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    if dirty or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise UpdateError("reviewed_clean_source_required")
    requirements = wheel_requirements(wheels)
    provenance = json.loads((wheels / "provenance.json").read_text())
    check_source_pins(source, requirements, provenance)
    if not (source / "adapters/node_modules/.package-lock.json").is_file():
        raise UpdateError("adapters_not_prepared_with_npm_ci")
    output.mkdir(mode=0o700)
    (output / "source.json").write_text(json.dumps({"revision": revision}) + "\n")
    tracked = subprocess.run(
        ["git", "-C", str(source), "ls-files", "-z", "--", "runner", "policies"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.split("\0")
    for name in tracked:
        if not name:
            continue
        original = source / name
        if original.is_symlink() or not original.is_file():
            raise UpdateError("source_file_not_regular")
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
    # Never copy adapter-local .npmrc, .env, credentials or unrelated build files.
    (output / "adapters").mkdir()
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(source / "adapters" / name, output / "adapters" / name)
    shutil.copytree(
        source / "adapters/node_modules", output / "adapters/node_modules", symlinks=True
    )
    (output / "wheels").mkdir()
    for wheel in wheels.glob("*.whl"):
        shutil.copyfile(wheel, output / "wheels" / wheel.name)
    for name in ("requirements.txt", "git-overrides.txt"):
        shutil.copyfile(source / name, output / name)
    (output / "requirements-runtime.txt").write_text("\n".join(requirements.values()) + "\n")
    (output / "wheel-provenance.json").write_text(json.dumps(provenance, sort_keys=True) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assemble(args.source, args.wheels, args.output)


if __name__ == "__main__":
    main()
