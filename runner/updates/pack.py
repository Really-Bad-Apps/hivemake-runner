"""GitHub release packer; signing is optional, publication requires --publish."""

import argparse
import base64
import gzip
import json
import os
import re
import tarfile
from dataclasses import asdict
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .bundle import file_hash, safe_name
from .github import REPOSITORY, asset_names
from .manifest import parse_github, sign, verify
from .models import FileEntry, Manifest, UpdateError, canonical, digest
from .publication import publish

REQUIRED = {
    "source.json",
    "runner/daemon.py",
    "runner/updates/cli.py",
    "requirements-runtime.txt",
    "requirements.txt",
    "git-overrides.txt",
    "adapters/package.json",
    "adapters/package-lock.json",
}
RESERVED = {
    "runner.yaml",
    "generation.json",
    "manifest.json",
    "rendered",
    "generation-seal.json",
    "node-bin",
}


def inventory(payload: Path) -> dict[str, FileEntry]:
    files = {}
    for path in sorted(payload.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        name = path.relative_to(payload).as_posix()
        safe_name(name)
        if name.split("/")[0] in RESERVED or "__pycache__" in path.parts or ".git" in path.parts:
            raise UpdateError("reserved_payload_file")
        if path.is_symlink():
            link = os.readlink(path)
            if not path.resolve().is_relative_to(payload.resolve()) or not path.is_file():
                raise UpdateError("payload_link_escape")
            files[name] = FileEntry(digest(link.encode()), 0, False, link)
        elif path.is_file():
            files[name] = FileEntry(
                file_hash(path), path.stat().st_size, bool(path.stat().st_mode & 0o111)
            )
        else:
            raise UpdateError("unsupported_payload_file")
    if not REQUIRED <= files.keys() or not any(name.startswith("wheels/") for name in files):
        raise UpdateError("incomplete_payload")
    return files


def archive_payload(payload: Path, output: Path) -> dict[str, FileEntry]:
    files = inventory(payload)
    with output.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for name, entry in files.items():
                    info = tarfile.TarInfo(name)
                    info.mode = 0o700 if entry.executable else 0o600
                    if entry.link is not None:
                        info.type, info.linkname = tarfile.SYMTYPE, entry.link
                        archive.addfile(info)
                    else:
                        info.size = entry.size
                        with (payload / name).open("rb") as source:
                            archive.addfile(info, source)
        raw.flush()
        os.fsync(raw.fileno())
    return files


def validate_native_check(path: Path | None, manifest: Manifest) -> None:
    if manifest.platform != "darwin-arm64":
        return
    if path is None:
        return  # Native behavior may be established by the owner enrollment retry.
    native = json.loads(path.read_text())
    expected = {name: entry.sha256 for name, entry in manifest.files.items()}
    if (
        native.get("platform") != manifest.platform
        or native.get("python") != manifest.python
        or native.get("node_major") != manifest.node_major
        or native.get("files") != expected
    ):
        raise UpdateError("native_validation_mismatch")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path)
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--native-check", type=Path)
    parser.add_argument(
        "--key", type=Path, help="Optional legacy signed mode: existing base64 Ed25519 private key"
    )
    parser.add_argument("--key-id")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-repo", default="Really-Bad-Apps/hivemake-runner")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Explicitly create and publish a GitHub Release using publisher gh authentication",
    )
    existing = parser.add_mutually_exclusive_group()
    existing.add_argument(
        "--publish-manifest", type=Path,
        help="Publish verified prebuilt assets for the first time; requires --publish",
    )
    existing.add_argument(
        "--resume-manifest",
        type=Path,
        help="Check and resume publication of existing release assets; requires --publish",
    )
    args = parser.parse_args()
    if not REPOSITORY.fullmatch(args.github_repo):
        raise UpdateError("invalid_github_repository")
    key = None
    if args.key:
        key = Ed25519PrivateKey.from_private_bytes(
            base64.b64decode(args.key.read_bytes().strip(), validate=True)
        )
    if args.key_id and key is None:
        raise UpdateError("signature_key_required")
    existing_manifest = args.resume_manifest or args.publish_manifest
    if existing_manifest:
        if not args.publish:
            raise UpdateError("resume_requires_publish")
        if key:
            envelope = json.loads(existing_manifest.read_bytes())
            public = base64.b64encode(
                key.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
            ).decode()
            manifest = verify(existing_manifest.read_bytes(), {envelope["key_id"]: public})
        else:
            manifest = parse_github(existing_manifest.read_bytes())
        expected = args.output / asset_names(manifest.channel, manifest.platform)[0]
        if existing_manifest.resolve() != expected.resolve():
            raise UpdateError("resume_manifest_path_mismatch")
        validate_native_check(args.native_check, manifest)
        publish(args.github_repo, manifest, args.output, resume=bool(args.resume_manifest))
        return
    if not args.payload or not args.metadata or (key is not None and not args.key_id):
        raise UpdateError("packaging_arguments_required")
    os.umask(0o077)
    args.output.mkdir(mode=0o700)
    archive = args.output / "bundle.tar.gz"
    files = archive_payload(args.payload, archive)
    data = json.loads(args.metadata.read_text())
    data.update(
        files={k: asdict(v) for k, v in files.items()},
        sha256=file_hash(archive),
        size=archive.stat().st_size,
    )
    # One release per channel/sequence/platform; no main-commit update trigger.
    tag = f"runner-{data['channel']}-{data['sequence']}-{data['platform']}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", tag):
        raise UpdateError("invalid_github_tag")
    manifest_name, bundle_name = asset_names(data["channel"], data["platform"])
    data["url"] = f"https://github.com/{args.github_repo}/releases/download/{tag}/{bundle_name}"
    manifest = Manifest.parse(data)
    validate_native_check(args.native_check, manifest)
    if json.loads((args.payload / "source.json").read_text())["revision"] != manifest.revision:
        raise UpdateError("source_revision_mismatch")
    metadata_path = args.output / manifest_name
    content = sign(manifest, key, args.key_id) if key else canonical(asdict(manifest))
    if key is None:
        parse_github(content)  # Reject signature/key-rotation fields in GitHub mode.
    metadata_path.write_bytes(content)
    archive.rename(args.output / bundle_name)
    if args.publish:
        publish(args.github_repo, manifest, args.output)
    print(json.dumps({"release": manifest.sha256, "sequence": manifest.sequence}))


if __name__ == "__main__":
    main()
