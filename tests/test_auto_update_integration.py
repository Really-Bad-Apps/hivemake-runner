"""Offline real venv/bundle/daemon integration; all services belong to this test."""

import asyncio
import base64
import json
import os
import platform
import shutil
import sys
import time
import zipfile
from dataclasses import replace
from importlib.metadata import distributions
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from runner.updates import bundle, cli, github, worker
from runner.updates.bundle import file_hash, stage
from runner.updates.engine import Engine, Supervisor
from runner.updates.manifest import sign, verify
from runner.updates.models import Enrollment, Manifest, ProfileGrant, Schedule, digest
from runner.updates.pack import archive_payload
from runner.updates.state import current, save, switch, transaction

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def offline_wheels(tmp_path_factory):
    """Repackage already installed distributions for a network-free staging fixture.

    These ephemeral fixtures are not publisher artifacts and leave this test tree
    only when installed into its own temporary virtual environments.
    """
    root = tmp_path_factory.mktemp("offline-wheels")
    requirements = []
    for distribution in distributions():
        name = distribution.metadata["Name"]
        if name.lower() in {"ruff", "pip"}:
            continue
        wheel_metadata = distribution.read_text("WHEEL")
        if not wheel_metadata:
            continue
        tag = next(
            line.removeprefix("Tag: ")
            for line in wheel_metadata.splitlines()
            if line.startswith("Tag: ")
        )
        filename = name.replace("-", "_") + "-" + distribution.version + "-" + tag + ".whl"
        target = root / filename
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in distribution.files or []:
                if (
                    ".." in relative.parts
                    or "__pycache__" in relative.parts
                    or str(relative).endswith(".pyc")
                ):
                    continue
                source = Path(distribution.locate_file(relative))
                if source.is_file():
                    archive.write(source, str(relative))
        requirements.append(f"{name}=={distribution.version} --hash=sha256:{file_hash(target)}")
    (root / "requirements-runtime.txt").write_text("\n".join(requirements) + "\n")
    return root


def payload_at(root, wheels, policy_text):
    root.mkdir()
    (root / "source.json").write_text(json.dumps({"revision": "a" * 40}))
    shutil.copytree(REPO / "runner", root / "runner", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("requirements.txt", "git-overrides.txt"):
        shutil.copyfile(REPO / name, root / name)
    shutil.copytree(wheels, root / "wheels")
    shutil.copyfile(wheels / "requirements-runtime.txt", root / "requirements-runtime.txt")
    (root / "wheels/requirements-runtime.txt").unlink()
    adapters = root / "adapters"
    adapters.mkdir()
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(REPO / "adapters" / name, adapters / name)
    binary = adapters / "node_modules/.bin/codex-acp"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    policies = root / "policies"
    policies.mkdir()
    (policies / "read.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "required": ["inspect"],
                "sections": [{"requires": ["inspect"], "text": policy_text}],
            }
        )
    )
    return root


def signed_bundle(payload, key, sequence):
    (payload / "source.json").write_text(json.dumps({"revision": str(sequence) * 40}))
    archive = payload.parent / f"bundle-{sequence}.tar.gz"
    files = archive_payload(payload, archive)
    manifest = Manifest(
        sequence,
        int(time.time()) + 86400,
        "stable",
        str(sequence) * 40,
        f"{platform.system().lower()}-{platform.machine()}",
        f"{sys.version_info.major}.{sys.version_info.minor}",
        22,
        "https://example.invalid/bundle",
        file_hash(archive),
        archive.stat().st_size,
        files,
        str(sequence),
        state_read=[1],
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    keys = {"fixture": base64.b64encode(public).decode()}
    return archive, verify(sign(manifest, key, "fixture"), keys), keys


class LocalSupervisor(Supervisor):
    """Real daemon subprocesses; no systemctl, no host unit modification."""

    def __init__(self, owner):
        super().__init__(owner)
        self.process = None
        self.output = None

    async def binding(self):
        pass  # Fixture owns subprocesses directly; no host service manager.

    async def pid(self):
        return str(self.process.pid) if self.process else "0"

    async def service(self, action):
        if action == "stop":
            if self.process and self.process.returncode is None:
                self.process.terminate()
                await asyncio.wait_for(self.process.wait(), 10)
            if self.output:
                self.output.close()
            self.process = None
        elif action == "start":
            root = Path(self.owner.root)
            release = root / "releases" / current(root)
            self.output = (root / "daemon.log").open("ab")
            self.process = await asyncio.create_subprocess_exec(
                str(release / ".venv/bin/python"),
                "-m",
                "runner.updates.cli",
                "launch",
                "--enrollment",
                str(root / "enrollment.json"),
                cwd=release,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(root),
                    "DEBUG_LOCAL": "true",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                stdout=self.output,
                stderr=self.output,
            )
        return ""


@pytest.mark.parametrize("source", ["legacy", "github"])
async def test_signed_bundle_real_offline_venv_daemon_and_policy_switch(
    tmp_path, offline_wheels, monkeypatch, source
):
    # Stage and run actual daemon code in fresh offline environments. Node startup
    # prerequisite is fixture-controlled; no provider adapter sessions are launched.
    real_command = bundle.command

    async def local_prerequisites(argv, timeout=120, *, cwd=None):
        if argv == ["/fixture/node", "--version"]:
            return "v22.0.0"
        return await real_command(argv, timeout, cwd=cwd)

    monkeypatch.setattr(bundle, "command", local_prerequisites)
    state = tmp_path / "state"
    state.mkdir()
    identity = str(uuid4())
    (state / "identity.json").write_text(json.dumps({"id": identity}))
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "agent.yaml").write_text(
        "version: 1\nid: demo\nharness: codex\nrunner:\n  instruction_profile: read\n"
    )
    root = tmp_path / "updates"
    root.mkdir()
    config_path = tmp_path / "runner.yaml"
    original_profile = tmp_path / "profile.md"
    original_profile.write_text("Original owner profile")
    config_path.write_text(
        yaml.safe_dump(
            {
                "roots": [str(projects)],
                "socket": str(tmp_path / "run/socket"),
                "state_dir": str(state),
                "commands": {"codex": ["codex-acp"]},
                "auto_update": str(root),
                "instruction_profiles": {"read": {"file": str(original_profile)}},
            }
        )
    )
    key = Ed25519PrivateKey.generate()
    archive1, manifest1, keys = signed_bundle(
        payload_at(tmp_path / "payload1", offline_wheels, "Inspect only."), key, 1
    )
    owner = Enrollment(
        identity,
        str(root),
        str(config_path),
        digest(config_path.read_bytes()),
        str(state),
        str(tmp_path / "run/socket"),
        "fixture.service",
        os.getuid(),
        "https://example.invalid/feed",
        "stable",
        keys,
        {"read": ProfileGrant(["inspect"], {}, "Never change services or production data.")},
        str(Path(sys.executable).resolve()),
        str(Path(shutil.which("uv")).resolve()),
        "/fixture/node",
        enabled=True,
        same_account_trust_acknowledged=True,
    )
    if source == "github":
        owner = replace(owner, feed="github://org/repo")
    save(root / "enrollment.json", owner)
    save(root / "schedule.json", Schedule())
    await stage(archive1, manifest1, owner)
    switch(root, manifest1.sha256)
    supervisor = LocalSupervisor(owner)
    try:
        await supervisor.service("start")
        async with asyncio.timeout(15):
            while True:
                try:
                    before = await supervisor.status()
                    break
                except (OSError, Exception):
                    if supervisor.process.returncode is not None:
                        pytest.fail((root / "daemon.log").read_text())
                    await asyncio.sleep(0.05)
        assert before["runner_id"] == identity and before["agents"]["agents"][0]["ready"]
        archive2, manifest2, _ = signed_bundle(
            payload_at(
                tmp_path / "payload2",
                offline_wheels,
                "Inspect only. Include concise evidence in reports.",
            ),
            key,
            2,
        )

        async def local_download(url, destination, limit):
            content = (
                sign(manifest2, key, "fixture") if url == owner.feed else archive2.read_bytes()
            )
            assert len(content) <= limit
            destination.write_bytes(content)

        def local_engine(enrollment):
            return Engine(enrollment, supervisor)

        if source == "github":
            names = github.asset_names("stable", manifest2.platform)
            manifest2 = replace(
                manifest2,
                url=f"https://github.com/org/repo/releases/download/runner-stable-2-{manifest2.platform}/{names[1]}",
            )

            async def local_github_fetch(client, url, destination, limit, *, binary=False):
                if "/releases?" in url:
                    content = json.dumps(
                        [
                            {
                                "draft": False,
                                "prerelease": False,
                                "tag_name": f"runner-stable-2-{manifest2.platform}",
                                "assets": [
                                    {
                                        "id": i + 1,
                                        "name": name,
                                        "state": "uploaded",
                                        "size": len(sign(manifest2, key, "fixture"))
                                        if i == 0
                                        else manifest2.size,
                                    }
                                    for i, name in enumerate(names)
                                ],
                            }
                        ]
                    ).encode()
                elif url.endswith("/assets/1"):
                    content = sign(manifest2, key, "fixture")
                elif url.endswith("/assets/2"):
                    content = archive2.read_bytes()
                else:
                    pytest.fail("Unexpected GitHub URL")
                assert len(content) <= limit
                destination.write_bytes(content)

            monkeypatch.setattr(github.GitHub, "fetch", local_github_fetch)
        monkeypatch.setattr(worker, "download", local_download)
        monkeypatch.setattr(worker, "Engine", local_engine)
        await worker.tick(root / "enrollment.json")
        assert transaction(root).phase == "committed", (root / "daemon.log").read_text()
        after = await supervisor.status()
        assert after["boot_id"] != before["boot_id"]
        assert after["runner_id"] == identity
        assert after["generation"]["policy_hashes"] != before["generation"]["policy_hashes"]
        assert not after["maintenance"]
        assert (
            "Never change services"
            in (root / "releases" / manifest2.sha256 / "rendered/read.md").read_text()
        )
        assert original_profile.read_text() == "Original owner profile"
        # Same engine can perform explicit compatible rollback without rewinding SQLite.
        monkeypatch.setattr(cli, "Engine", local_engine)
        await cli.rollback(root / "enrollment.json")
        assert transaction(root).phase == "committed" and current(root) == manifest1.sha256
        assert Enrollment.load(root / "enrollment.json").pin == manifest1.sha256
    finally:
        await supervisor.service("stop")
