"""Bounded downloads, exact archive inventory and offline generation preparation."""

import asyncio
import hashlib
import json
import os
import shutil
import tarfile
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator

import aiohttp
import yaml

from ..config import Config
from ..upgrade_state import atomic_write
from .integrity import generation_path, seal, verify_generation
from .manifest import MAX_MANIFEST
from .models import Enrollment, Manifest, UpdateError, digest, https_url
from .policies import render
from .retry import RetryableError, retry_after
from .state import current


def command_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_", "PYTHON"))
    }
    environment.update(PYTHONDONTWRITEBYTECODE="1", UV_NO_CACHE="1")
    return environment


async def bounded_stderr(stream: asyncio.StreamReader) -> bytes:
    """Drain the pipe fully without retaining unbounded or potentially secret output."""
    captured = bytearray()
    while chunk := await stream.read(4096):
        captured.extend(chunk[: max(0, 4096 - len(captured))])
    return bytes(captured)


def command_failure(argv: list[str], returncode: int, stderr: bytes) -> str:
    # Raw stderr/argv can contain credentials. Emit bounded context and known
    # failure categories only, never command arguments, environment or raw text.
    executable = Path(argv[0]).name
    if executable not in {"launchctl", "systemctl", "uv", "python", "node"}:
        executable = "subprocess"
    operation = argv[1] if len(argv) > 1 else "unknown"
    if operation not in {"print", "list", "bootout", "bootstrap", "start", "stop", "show"}:
        operation = "command"
    detail = stderr.lower()
    category = "redacted"
    for marker, name in (
        (b"could not find service", "service_not_found"),
        (b"could not find domain", "domain_not_found"),
        (b"permission denied", "permission_denied"),
        (b"operation not permitted", "operation_not_permitted"),
        (b"usage:", "invalid_usage"),
    ):
        if marker in detail:
            category = name
            break
    return f"command_failed:{executable}:{operation}:exit={returncode}:stderr={category}"


async def command(argv: list[str], timeout: float = 120, *, cwd: Path | None = None) -> str:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=command_environment(),
    )
    stderr_task = asyncio.create_task(bounded_stderr(process.stderr))
    try:
        async with asyncio.timeout(timeout):
            stdout = await process.stdout.read()
            await process.wait()
            stderr = await stderr_task
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        raise
    if process.returncode:
        raise UpdateError(command_failure(argv, process.returncode, stderr))
    return stdout.decode().strip()


async def download(url: str, destination: Path, limit: int) -> None:
    https_url(url)
    timeout = aiohttp.ClientTimeout(
        total=1800 if limit > MAX_MANIFEST else 300, connect=15, sock_read=30
    )
    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
            async with client.get(url, allow_redirects=False) as response:
                if response.status in {408, 429} or response.status >= 500:
                    raise RetryableError("download_unavailable", retry_after(response.headers))
                if response.status != 200:
                    raise UpdateError("download_rejected")
                size = 0
                with destination.open("xb") as output:
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > limit:
                            raise UpdateError("download_too_large")
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def file_hash(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter_chunks(source):
            result.update(chunk)
    return result.hexdigest()


def iter_chunks(source: BinaryIO) -> Iterator[bytes]:
    while chunk := source.read(65536):
        yield chunk


def safe_name(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or ".." in path.parts
        or str(path) != name
        or not path.parts
        or path.parts[0]
        in {
            "generation.json",
            "generation-seal.json",
            "manifest.json",
            "runner.yaml",
            "rendered",
            "node-bin",
        }
        or any(part.startswith(".venv") for part in path.parts)
    ):
        raise UpdateError("unsafe_archive_path")
    return path


def extract(archive: Path, release: Path, manifest: Manifest) -> None:
    if archive.stat().st_size != manifest.size or file_hash(archive) != manifest.sha256:
        raise UpdateError("bundle_checksum_mismatch")
    if sum(entry.size for entry in manifest.files.values()) > 4 * 1024**3:
        raise UpdateError("expanded_bundle_too_large")
    seen = set()
    links = []
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            name = str(safe_name(member.name))
            if name not in manifest.files or name in seen:
                raise UpdateError("unexpected_archive_member")
            seen.add(name)
            entry = manifest.files[name]
            target = release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.issym() and entry.link == member.linkname:
                resolved = (target.parent / member.linkname).resolve()
                if PurePosixPath(member.linkname).is_absolute() or not resolved.is_relative_to(
                    release.resolve()
                ):
                    raise UpdateError("archive_link_escape")
                if entry.sha256 != digest(member.linkname.encode()) or entry.size != 0:
                    raise UpdateError("archive_link_mismatch")
                links.append((target, member.linkname))
            elif member.isfile() and entry.link is None and member.size == entry.size:
                handle = source.extractfile(member)
                if handle is None:
                    raise UpdateError("archive_file_missing")
                with target.open("xb") as output:
                    shutil.copyfileobj(handle, output, 65536)
                    output.flush()
                    os.fsync(output.fileno())
                if file_hash(target) != entry.sha256:
                    raise UpdateError("archive_file_mismatch")
                target.chmod(0o700 if entry.executable else 0o600)
            else:
                raise UpdateError("unsupported_archive_member")
    if seen != set(manifest.files):
        raise UpdateError("incomplete_archive")
    # Links are created last; no archive file can write through one.
    for target, link in links:
        target.symlink_to(link)
    for target, _ in links:
        if not target.resolve().is_relative_to(release.resolve()) or not target.is_file():
            raise UpdateError("invalid_archive_link")


def validate_owner(owner: Enrollment) -> Config:
    if os.getuid() != owner.uid:
        raise UpdateError("installation_account_mismatch")
    path = Path(owner.config)
    if digest(path.read_bytes()) != owner.config_sha256:
        raise UpdateError("owner_configuration_changed")
    config = Config.load(path)
    if (
        str(config.state_dir) != owner.state
        or str(config.socket) != owner.socket
        or set(config.instruction_profiles) != set(owner.profiles)
        or str(config.auto_update) != owner.root
    ):
        raise UpdateError("installation_binding_mismatch")
    identity = json.loads((config.state_dir / "identity.json").read_text())
    if identity["id"] != owner.runner_id:
        raise UpdateError("installation_identity_mismatch")
    return config


async def prerequisites(owner: Enrollment, manifest: Manifest) -> None:
    python = await command(
        [owner.python, "-c", "import sys; print('.'.join(map(str,sys.version_info[:2])))"]
    )
    node = await command([owner.node, "--version"])
    if python != manifest.python or int(node.lstrip("v").split(".")[0]) != manifest.node_major:
        raise UpdateError("runtime_prerequisite_mismatch")


def generation_config(release: Path, owner: Enrollment) -> None:
    config = validate_owner(owner)
    data = yaml.safe_load(Path(owner.config).read_text())
    binaries = {"claude": "claude-agent-acp", "codex": "codex-acp"}
    for harness, command_args in config.commands.items():
        binary = binaries[harness]
        if len(command_args) != 1 or (
            command_args[0] != binary
            and not command_args[0].endswith("/adapters/node_modules/.bin/" + binary)
        ):
            raise UpdateError("custom_adapter_requires_manual_upgrade")
        target = release / "adapters/node_modules/.bin" / binaries[harness]
        if not target.is_file():
            raise UpdateError("adapter_missing")
        data.setdefault("commands", {})[harness] = [str(target)]
    data["instruction_profiles"] = {
        name: {"file": str(release / "rendered" / (name + ".md"))} for name in owner.profiles
    }
    # Automatic generation updates supersede the old ticket handoff for this installation.
    data.pop("self_upgrade", None)
    atomic_write(release / "runner.yaml", yaml.safe_dump(data, sort_keys=False))
    Config.load(release / "runner.yaml")


async def stage(archive: Path, manifest: Manifest, owner: Enrollment) -> Path:
    root = Path(owner.root)
    release = generation_path(root, manifest.sha256)
    await prerequisites(owner, manifest)
    if release.is_symlink():
        raise UpdateError("generation_path_escape")
    if release.exists():
        metadata = release / "generation.json"
        if (
            metadata.exists()
            and json.loads(metadata.read_text())["authority"] == owner.authority_hash()
        ):
            saved_manifest = Manifest.parse(json.loads((release / "manifest.json").read_text()))
            ignored = {"sequence", "expires_at", "url", "next_keys", "revoked_keys"}
            previous_contract = {
                k: v for k, v in asdict(saved_manifest).items() if k not in ignored
            }
            next_contract = {k: v for k, v in asdict(manifest).items() if k not in ignored}
            if previous_contract == next_contract:
                verify_generation(release, owner)
                return release
            raise UpdateError("staged_manifest_mismatch")
        if metadata.exists():
            raise UpdateError("staged_authority_mismatch")
        # Only an incomplete, never-current generation can be removed by the caller's lock.
        if (root / "current.json").exists() and current(root) == manifest.sha256:
            raise UpdateError("active_generation_incomplete")
        # TEMPORARY: drop timer-recovery.json together with retire_override.
        for name in ("bootstrap.json", "timer-recovery.json"):
            reference = root / name
            if (
                reference.exists()
                and json.loads(reference.read_text())["release"] == manifest.sha256
            ):
                raise UpdateError("retained_generation_incomplete")
        shutil.rmtree(release)
    required = sum(entry.size for entry in manifest.files.values()) * 2 + manifest.size
    if shutil.disk_usage(root).free < required:
        raise UpdateError("insufficient_disk_space")
    release.mkdir(parents=True, mode=0o700)
    extract(archive, release, manifest)
    if json.loads((release / "source.json").read_text()).get("revision") != manifest.revision:
        raise UpdateError("source_revision_mismatch")
    hashes = render(release, owner)
    await command(
        [owner.uv, "venv", "--no-config", "--python", owner.python, str(release / ".venv")], 120
    )
    await command(
        [
            owner.uv,
            "pip",
            "sync",
            "--python",
            str(release / ".venv/bin/python"),
            "--no-config",
            "--offline",
            "--no-index",
            "--require-hashes",
            "--no-build",
            "--find-links",
            str(release / "wheels"),
            str(release / "requirements-runtime.txt"),
        ],
        300,
    )
    await command(
        [owner.uv, "pip", "check", "--no-config", "--python", str(release / ".venv/bin/python")]
    )
    generation_config(release, owner)
    (release / "node-bin").mkdir(mode=0o700)
    (release / "node-bin/node").symlink_to(owner.node)
    await command(
        [str(release / ".venv/bin/python"), "-c", "import runner.updates.cli, runner.daemon"],
        cwd=release,
    )
    atomic_write(release / "manifest.json", json.dumps(asdict(manifest)))
    seal_hash = seal(release)
    sync_tree(release)
    # Publish completion only after the entire environment and directory tree are durable.
    atomic_write(
        release / "generation.json",
        json.dumps(
            {
                "release": manifest.sha256,
                "revision": manifest.revision,
                "authority": owner.authority_hash(),
                "policy_hashes": hashes,
                "policy_version": manifest.policy_version,
                "state_format": manifest.state_write,
                "seal_sha256": seal_hash,
            }
        ),
    )
    return release


def sync_tree(root: Path) -> None:
    """Flush the prepared tree before it can become a boot target."""
    directories = []
    for directory, _, files in os.walk(root, followlinks=False):
        base = Path(directory)
        directories.append(base)
        for name in files:
            path = base / name
            if path.is_symlink():
                continue
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
    for directory in reversed(directories):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
