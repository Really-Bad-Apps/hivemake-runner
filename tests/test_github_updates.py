"""GitHub source tests use fake HTTP transports only; never publish or contact GitHub."""

import asyncio
import base64
import json
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_auto_updates import FakeSupervisor, key_map
from test_auto_updates import manifest as manifest_fixture
from test_auto_updates import owner as owner_fixture

from runner.updates import github, pack, publication, worker
from runner.updates.engine import Engine
from runner.updates.github import GitHub, asset_names
from runner.updates.manifest import sign, verify
from runner.updates.models import UpdateError, digest
from runner.updates.state import public_status, save, schedule

owner = owner_fixture
manifest = manifest_fixture


def release_row(target, *, draft=False, prerelease=False):
    names = asset_names("stable", target)
    return {
        "draft": draft,
        "prerelease": prerelease,
        "tag_name": f"runner-stable-1-{target}",
        "assets": [
            {"id": i + 1, "name": name, "state": "uploaded", "size": 1}
            for i, name in enumerate(names)
        ],
    }


async def test_discovery_skips_draft_prerelease_and_other_platform(owner, tmp_path, monkeypatch):
    client = GitHub(replace(owner, feed="github://Really-Bad-Apps/hivemake-runner"))
    target = f"{github.platform.system().lower()}-{github.platform.machine()}"
    rows = [
        release_row(target, draft=True),
        release_row(target, prerelease=True),
        release_row("other"),
        release_row(target),
    ]

    async def listing(url, destination, limit):
        destination.write_text(json.dumps(rows))

    monkeypatch.setattr(client, "fetch", listing)
    asset = AsyncMock()
    monkeypatch.setattr(client, "asset", asset)
    result = await client.discover(owner, tmp_path / "manifest")
    assert result.tag == f"runner-stable-1-{target}" and result.bundle_id == 2
    asset.assert_awaited_once()


def test_auth_is_explicit_api_only_and_missing_token_fails(owner, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "broad-token-fixture")
    owner = replace(owner, feed="github://Really-Bad-Apps/hivemake-runner")
    assert "Authorization" not in GitHub(owner).headers("https://api.github.com/x", False)
    with pytest.raises(UpdateError, match="credential_unavailable"):
        GitHub(replace(owner, github_token_env="RUNNER_RELEASE_TOKEN"))
    monkeypatch.setenv("RUNNER_RELEASE_TOKEN", "scoped-token-fixture")
    client = GitHub(replace(owner, github_token_env="RUNNER_RELEASE_TOKEN"))
    assert (
        client.headers("https://api.github.com/x", True)["Authorization"]
        == "Bearer scoped-token-fixture"
    )
    assert "Authorization" not in client.headers(
        "https://release-assets.githubusercontent.com/x", True
    )


class Response:
    def __init__(self, status, location=None, data=b"asset"):
        self.status = status
        self.headers = {"Location": location} if location else {}
        self.content = self
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield self.data


class Client:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return next(self.responses)


async def test_redirect_strips_auth_and_bounds_content(owner, monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TOKEN", "fixture-secret")
    client = GitHub(replace(owner, feed="github://org/repo", github_token_env="RUNNER_TOKEN"))
    transport = Client(
        [Response(302, "https://release-assets.githubusercontent.com/file"), Response(200)]
    )
    monkeypatch.setattr(github.aiohttp, "ClientSession", Mock(return_value=transport))
    path = tmp_path / "asset"
    await client.asset(1, path, 10)
    assert path.read_bytes() == b"asset"
    assert "Authorization" in transport.requests[0][1]["headers"]
    assert transport.requests[1][1]["headers"] == {}
    path.unlink()
    transport = Client([Response(200, data=b"oversized")])
    monkeypatch.setattr(github.aiohttp, "ClientSession", Mock(return_value=transport))
    with pytest.raises(UpdateError, match="too_large"):
        await client.asset(1, path, 2)
    assert not path.exists()


@pytest.mark.parametrize(
    "location",
    [
        "http://api.github.com/file",
        "https://evil.example/file",
        "https://api.github.com@evil.example/file",
    ],
)
async def test_unsafe_redirect_never_requested(owner, monkeypatch, tmp_path, location):
    transport = Client([Response(302, location)])
    monkeypatch.setattr(github.aiohttp, "ClientSession", Mock(return_value=transport))
    client = GitHub(replace(owner, feed="github://org/repo"))
    with pytest.raises(UpdateError):
        await client.asset(1, tmp_path / "asset", 100)
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "status,reason",
    [
        (401, "access_unavailable"),
        (404, "access_unavailable"),
        (403, "access_denied"),
        (429, "rate_limit"),
        (500, "download_unavailable"),
    ],
)
async def test_api_errors_are_safe_and_leave_no_partial_file(
    owner, monkeypatch, tmp_path, status, reason
):
    transport = Client([Response(status, data=b"private-token-in-error")])
    monkeypatch.setattr(github.aiohttp, "ClientSession", Mock(return_value=transport))
    client = GitHub(replace(owner, feed="github://org/repo"))
    with pytest.raises(UpdateError, match=reason) as caught:
        await client.asset(1, tmp_path / "asset", 100)
    assert "private-token" not in str(caught.value)
    assert not (tmp_path / "asset").exists()


async def test_redirect_loop_is_bounded(owner, monkeypatch, tmp_path):
    transport = Client([Response(302, "https://api.github.com/loop") for _ in range(4)])
    monkeypatch.setattr(github.aiohttp, "ClientSession", Mock(return_value=transport))
    with pytest.raises(UpdateError, match="redirect_limit"):
        await GitHub(replace(owner, feed="github://org/repo")).asset(1, tmp_path / "asset", 100)
    assert len(transport.requests) == 4


async def test_discovery_no_release_and_pagination(owner, monkeypatch, tmp_path):
    client = GitHub(replace(owner, feed="github://org/repo"))
    calls = []

    async def listing(url, destination, limit):
        calls.append(url)
        destination.write_text(json.dumps([{"draft": True}] * 100 if len(calls) == 1 else []))

    monkeypatch.setattr(client, "fetch", listing)
    assert await client.discover(owner, tmp_path / "manifest") is None
    assert len(calls) == 2 and "page=2" in calls[-1]
    assert not (tmp_path / "manifest.listing").exists()


def test_pack_default_signs_github_assets_without_publication(manifest, monkeypatch, tmp_path):

    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "key"
    key_path.write_bytes(
        base64.b64encode(
            key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
        )
    )
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "source.json").write_text(json.dumps({"revision": manifest.revision}))
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps(asdict(manifest)))
    output = tmp_path / "output"

    def archive_fixture(payload, target):
        target.write_bytes(b"local archive fixture")
        return manifest.files

    publish = Mock(side_effect=AssertionError("Publication without flag"))
    monkeypatch.setattr(pack, "archive_payload", archive_fixture)
    monkeypatch.setattr(pack, "publish", publish)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pack",
            "--payload",
            str(payload),
            "--metadata",
            str(metadata),
            "--key",
            str(key_path),
            "--key-id",
            "test",
            "--output",
            str(output),
        ],
    )
    pack.main()
    names = asset_names(manifest.channel, manifest.platform)
    public = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    signed = verify((output / names[0]).read_bytes(), {"test": public})
    assert (
        signed.url
        == f"https://github.com/Really-Bad-Apps/hivemake-runner/releases/download/runner-stable-1-{manifest.platform}/{names[1]}"
    )
    assert (output / names[1]).exists()
    publish.assert_not_called()


async def test_worker_rejects_manifest_pointing_outside_selected_release(
    owner, manifest, monkeypatch
):

    key = Ed25519PrivateKey.generate()
    owner = replace(owner, feed="github://org/repo", keys=key_map(key))
    root = Path(owner.root)
    save(root / "enrollment.json", owner)
    supervisor = FakeSupervisor(owner)

    def local_engine(enrollment):
        return Engine(enrollment, supervisor)

    async def discover(client, enrollment, destination):
        destination.write_bytes(sign(manifest, key, "test"))
        return github.Release(
            "v1", 1, 2, "https://github.com/org/repo/releases/download/v1/bundle.tar.gz"
        )

    asset = AsyncMock()
    monkeypatch.setattr(worker, "Engine", local_engine)
    monkeypatch.setattr(GitHub, "discover", discover)
    monkeypatch.setattr(GitHub, "asset", asset)
    await worker.tick(root / "enrollment.json")
    assert public_status(root)["reason"] == "github_bundle_binding_mismatch"
    assert not supervisor.actions
    asset.assert_not_called()


async def test_discovery_uses_highest_sequence_across_pages(owner, tmp_path, monkeypatch):
    client = GitHub(replace(owner, feed="github://org/repo"))
    target = f"{github.platform.system().lower()}-{github.platform.machine()}"
    older = release_row(target)
    newer = {**older, "tag_name": f"runner-stable-9-{target}"}

    async def listing(url, destination, limit):
        rows = [older] + [{"draft": True}] * 99 if url.endswith("&page=1") else [newer]
        destination.write_text(json.dumps(rows))

    monkeypatch.setattr(client, "fetch", listing)
    monkeypatch.setattr(client, "asset", AsyncMock())
    assert (await client.discover(owner, tmp_path / "manifest")).sequence == 9


@pytest.mark.parametrize(
    "mutation", ["missing", "duplicate", "bad_id", "bad_size", "pending", "not_list"]
)
async def test_selected_release_malformed_assets_fail_closed(
    owner, tmp_path, monkeypatch, mutation
):
    target = f"{github.platform.system().lower()}-{github.platform.machine()}"
    row = release_row(target)
    if mutation == "missing":
        row["assets"].pop()
    elif mutation == "duplicate":
        row["assets"].append(row["assets"][0])
    elif mutation == "bad_id":
        row["assets"][0]["id"] = True
    elif mutation == "bad_size":
        row["assets"][0]["size"] = -1
    elif mutation == "pending":
        row["assets"][0]["state"] = "starter"
    else:
        row["assets"] = {}
    client = GitHub(replace(owner, feed="github://org/repo"))

    async def listing(url, destination, limit):
        destination.write_text(json.dumps([row]))

    monkeypatch.setattr(client, "fetch", listing)
    asset = AsyncMock()
    monkeypatch.setattr(client, "asset", asset)
    with pytest.raises(UpdateError):
        await client.discover(owner, tmp_path / "manifest")
    asset.assert_not_called()


@pytest.mark.parametrize("feed", ["github://../repo", "github://org/..", "github://org/."])
def test_repository_dot_segments_rejected(owner, feed):
    with pytest.raises(UpdateError, match="repository"):
        replace(owner, feed=feed)


def publication_fixture(manifest, tmp_path):
    names = asset_names(manifest.channel, manifest.platform)
    archive = b"offline publication fixture"
    (tmp_path / names[0]).write_bytes(b"signed fixture")
    (tmp_path / names[1]).write_bytes(archive)
    tag = f"runner-{manifest.channel}-{manifest.sequence}-{manifest.platform}"
    contract = replace(
        manifest,
        sha256=digest(archive),
        size=len(archive),
        url=f"https://github.com/org/repo/releases/download/{tag}/{names[1]}",
    )
    assets = [
        {
            "name": name,
            "state": "uploaded",
            "size": (tmp_path / name).stat().st_size,
            "digest": "sha256:" + digest((tmp_path / name).read_bytes()),
        }
        for name in names
    ]
    return contract, {"tag_name": tag, "prerelease": False, "draft": True, "assets": assets}


def test_publish_verifies_assets_and_tag_before_promotion(manifest, tmp_path, monkeypatch):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    commands = []

    def fake_gh(argv):
        commands.append(argv)
        if "matching-refs" in argv[1]:
            return "[]"
        if "--jq" in argv:
            return contract.revision
        if "/releases/" in argv[1]:
            return json.dumps(remote)
        return ""

    monkeypatch.setattr(publication, "gh", fake_gh)
    publication.publish("org/repo", contract, tmp_path)
    assert commands[-1][-2:] == ["--draft=false", "--latest"]
    assert any("--verify-tag" in c for c in commands)


@pytest.mark.parametrize("published", [False, True])
def test_resume_identical_assets_is_idempotent(manifest, tmp_path, monkeypatch, published):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    remote["draft"] = not published
    commands = []

    def fake_gh(argv):
        commands.append(argv)
        return json.dumps(remote)

    monkeypatch.setattr(publication, "ensure_tag", Mock())
    monkeypatch.setattr(publication, "gh", fake_gh)
    publication.publish("org/repo", contract, tmp_path, resume=True)
    assert not any("upload" in c or "create" in c for c in commands)
    assert any("edit" in c for c in commands) is not published


def test_resume_missing_asset_uploads_only_missing_then_verifies(manifest, tmp_path, monkeypatch):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    missing = remote["assets"].pop()
    commands = []

    def fake_gh(argv):
        commands.append(argv)
        if "upload" in argv:
            remote["assets"].append(missing)
        return json.dumps(remote)

    monkeypatch.setattr(publication, "ensure_tag", Mock())
    monkeypatch.setattr(publication, "gh", fake_gh)
    publication.publish("org/repo", contract, tmp_path, resume=True)
    upload = next(c for c in commands if "upload" in c)
    assert upload[-1] == str(tmp_path / missing["name"])
    assert "--clobber" not in upload


@pytest.mark.parametrize("fault", ["digest", "size", "state"])
def test_resume_never_overwrites_conflicting_remote_assets(manifest, tmp_path, monkeypatch, fault):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    remote["assets"][0][fault] = "wrong"
    monkeypatch.setattr(publication, "ensure_tag", Mock())
    api = Mock(return_value=json.dumps(remote))
    monkeypatch.setattr(publication, "gh", api)
    with pytest.raises(UpdateError, match="asset_mismatch"):
        publication.publish("org/repo", contract, tmp_path, resume=True)
    assert api.call_count == 1


def test_existing_wrong_tag_blocks_publication(manifest, monkeypatch):
    api = Mock(side_effect=[json.dumps([{"ref": "refs/tags/example"}]), "b" * 40])
    monkeypatch.setattr(publication, "gh", api)
    with pytest.raises(UpdateError, match="tag_revision_mismatch"):
        publication.ensure_tag("org/repo", manifest, "example")
    assert api.call_count == 2


async def test_redirect_timeout_is_one_outer_budget(owner, monkeypatch, tmp_path):
    original_timeout = asyncio.timeout

    def short_budget(seconds):
        return original_timeout(0.02)

    class SlowResponse(Response):
        async def __aenter__(self):
            await asyncio.sleep(0.015)
            return self

    transport = Client(
        [SlowResponse(302, "https://objects.githubusercontent.com/a"), SlowResponse(200)]
    )
    monkeypatch.setattr(github.asyncio, "timeout", short_budget)
    session = Mock(return_value=transport)
    monkeypatch.setattr(github.aiohttp, "ClientSession", session)
    with pytest.raises(TimeoutError):
        await GitHub(replace(owner, feed="github://org/repo")).asset(1, tmp_path / "asset", 100)
    assert not (tmp_path / "asset").exists()
    assert session.call_args.kwargs["auto_decompress"] is False
    assert session.call_args.kwargs["headers"] == {"Accept-Encoding": "identity"}


async def test_rate_limit_defers_then_reports_one_persistent_blocker(owner, monkeypatch):
    owner = replace(owner, feed="github://org/repo")
    root = Path(owner.root)
    save(root / "enrollment.json", owner)

    def local_engine(enrollment):
        return Engine(enrollment, FakeSupervisor(enrollment))

    monkeypatch.setattr(worker, "Engine", local_engine)
    monkeypatch.setattr(
        GitHub, "discover", AsyncMock(side_effect=github.RetryableError("github_rate_limited"))
    )
    for attempt in range(1, 4):
        await worker.tick(root / "enrollment.json", force=True)
        assert schedule(root).failures == attempt
        assert public_status(root)["phase"] == ("blocked" if attempt == 3 else "deferred")


@pytest.mark.parametrize("fault", ["sequence", "size", "replay"])
async def test_github_metadata_or_replay_never_reaches_download(
    owner, manifest, monkeypatch, fault
):
    key = Ed25519PrivateKey.generate()
    owner = replace(owner, feed="github://org/repo", keys=key_map(key))
    root = Path(owner.root)
    save(root / "enrollment.json", owner)
    manifest = replace(manifest, url="https://github.com/org/repo/releases/download/v1/bundle")
    if fault == "replay":
        state = schedule(root)
        state.sequence, state.sequence_digest = 2, "a" * 64
        save(root / "schedule.json", state)
    before = schedule(root).sequence

    def local_engine(enrollment):
        return Engine(enrollment, FakeSupervisor(enrollment))

    async def discover(client, enrollment, destination):
        destination.write_bytes(sign(manifest, key, "test"))
        return github.Release(
            "v1",
            1,
            2,
            manifest.url,
            manifest.sequence + (fault == "sequence"),
            manifest.size + (fault == "size"),
        )

    download = AsyncMock()
    monkeypatch.setattr(worker, "Engine", local_engine)
    monkeypatch.setattr(GitHub, "discover", discover)
    monkeypatch.setattr(GitHub, "asset", download)
    await worker.tick(root / "enrollment.json")
    assert public_status(root)["reason"] == (
        "manifest_replay" if fault == "replay" else "github_metadata_mismatch"
    )
    assert schedule(root).sequence == before
    download.assert_not_called()


def test_failed_upload_never_promotes_draft(manifest, tmp_path, monkeypatch):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    monkeypatch.setattr(publication, "ensure_tag", Mock())
    commands = []

    def fail(argv):
        commands.append(argv)
        raise UpdateError("github_publication_failed")

    monkeypatch.setattr(publication, "gh", fail)
    with pytest.raises(UpdateError, match="publication_failed"):
        publication.publish("org/repo", contract, tmp_path)
    assert len(commands) == 1 and "--draft" in commands[0]


@pytest.mark.parametrize("mode", ["--resume-manifest", "--publish-manifest"])
def test_resume_cli_verifies_signature_and_reuses_existing_bytes(manifest, tmp_path, monkeypatch, mode):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "key"
    key_path.write_bytes(
        base64.b64encode(
            key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
        )
        + b"\n"
    )
    signed = tmp_path / asset_names(contract.channel, contract.platform)[0]
    signed.write_bytes(sign(contract, key, "test"))
    before = signed.read_bytes()
    argv = [
        "pack",
        "--output",
        str(tmp_path),
        "--key",
        str(key_path),
        "--github-repo",
        "org/repo",
        mode,
        str(signed),
        "--publish",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    publish = Mock()
    monkeypatch.setattr(pack, "publish", publish)
    pack.main()
    assert publish.call_args.kwargs == {"resume": mode == "--resume-manifest"}
    assert signed.read_bytes() == before
    signed.write_bytes(b"invalid signed manifest")
    with pytest.raises(ValueError):
        pack.main()
    assert publish.call_count == 1


def test_build_publish_script_wires_real_pack_cli():
    script = Path(__file__).resolve().parents[1] / "build-publish.sh"
    result = subprocess.run([str(script), "--help"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    assert "--publish" in result.stdout and "--resume-manifest" in result.stdout


@pytest.mark.parametrize("assets", [None, [None], [{}], [{"name": []}]])
def test_publication_malformed_assets_fail_with_safe_reason(tmp_path, assets):
    with pytest.raises(UpdateError, match="github_publication_assets_invalid"):
        publication.assets_match({"assets": assets}, tmp_path, ("manifest", "bundle"))


def test_publication_rechecks_tag_before_final_promotion(manifest, tmp_path, monkeypatch):
    contract, remote = publication_fixture(manifest, tmp_path)
    monkeypatch.setattr(publication, "release_url", Mock(return_value="repos/org/repo/releases/1"))
    changed = {**remote, "tag_name": "another-release"}
    api = Mock(side_effect=[json.dumps(remote), json.dumps(changed)])
    monkeypatch.setattr(publication, "ensure_tag", Mock())
    monkeypatch.setattr(publication, "gh", api)
    with pytest.raises(UpdateError, match="github_publication_release_changed"):
        publication.publish("org/repo", contract, tmp_path, resume=True)
    assert api.call_count == 2


@pytest.mark.parametrize("resume", [False, True])
def test_publish_draft_uses_numeric_id_when_tag_endpoint_is_unavailable(
    manifest, tmp_path, monkeypatch, resume
):
    contract, remote = publication_fixture(manifest, tmp_path)
    commands = []
    url = "https://api.github.com/repos/org/repo/releases/123"

    def fake_gh(argv):
        commands.append(argv)
        if argv[:2] == ["release", "view"]:
            assert argv[2] == remote["tag_name"]
            return url
        if argv[0] == "api":
            assert argv[1] == url, "Draft by-tag reads return 404"
            return json.dumps(remote)
        return ""

    monkeypatch.setattr(publication, "ensure_tag", Mock())
    monkeypatch.setattr(publication, "gh", fake_gh)
    publication.publish("org/repo", contract, tmp_path, resume=resume)
    assert commands[-1][-2:] == ["--draft=false", "--latest"]
    assert sum(c == ["api", url] for c in commands) == 2
    assert not any("upload" in c for c in commands)
    assert any("create" in c for c in commands) is not resume


@pytest.mark.parametrize(
    "url",
    [
        "https://api.github.com/repos/other/repo/releases/1",
        "https://evil.example/releases/1",
        "https://api.github.com/repos/org/repo/releases/1?token=secret",
        "https://api.github.com/repos/org/repo/releases/tags/tag",
    ],
)
def test_draft_lookup_rejects_unbound_api_url(monkeypatch, url):
    monkeypatch.setattr(publication, "gh", Mock(return_value=url))
    with pytest.raises(UpdateError, match="github_publication_release_url_invalid"):
        publication.release_url("org/repo", "tag")


async def test_large_bundle_budget_and_server_retry_after(owner, monkeypatch, tmp_path):
    response = Response(429)
    response.headers["Retry-After"] = "1200"
    session = Mock(return_value=Client([response]))
    monkeypatch.setattr(github.aiohttp, "ClientSession", session)
    with pytest.raises(github.RetryableError) as error:
        await GitHub(replace(owner, feed="github://org/repo")).asset(
            1, tmp_path / "asset", 247263598
        )
    assert error.value.retry_after == 1200
    timeout = session.call_args.kwargs["timeout"]
    assert (timeout.total, timeout.connect, timeout.sock_read) == (1800, 15, 30)
    assert not (tmp_path / "asset").exists()
