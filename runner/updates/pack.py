"""Offline signed bundle packer; never publishes, fetches packages or creates signing keys."""

import argparse
import base64
import gzip
import json
import os
import tarfile
from dataclasses import asdict
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .bundle import file_hash, safe_name
from .manifest import sign
from .models import FileEntry, Manifest, UpdateError, digest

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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument(
        "--key", type=Path, required=True, help="Existing base64 raw Ed25519 private key"
    )
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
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
    manifest = Manifest.parse(data)
    if json.loads((args.payload / "source.json").read_text())["revision"] != manifest.revision:
        raise UpdateError("source_revision_mismatch")
    key = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(args.key.read_bytes(), validate=True)
    )
    (args.output / "manifest.json").write_bytes(sign(manifest, key, args.key_id))
    print(json.dumps({"release": manifest.sha256, "sequence": manifest.sequence}))


if __name__ == "__main__":
    main()
