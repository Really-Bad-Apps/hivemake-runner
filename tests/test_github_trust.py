"""Repository trust regression tests; no network or credentials."""

import json
import sys
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest
from test_auto_updates import manifest as manifest_fixture
from test_auto_updates import owner as owner_fixture

from runner.updates import enroll, pack
from runner.updates.github import GitHub, Release, asset_names
from runner.updates.manifest import accept, parse_github, verify
from runner.updates.models import Enrollment, Schedule, UpdateError, canonical, digest
from runner.updates.state import save

owner = owner_fixture
manifest = manifest_fixture


def github_owner(owner):
    return replace(owner, feed="github://org/repo", keys={}, trust=None)


def test_keyless_config_and_legacy_serialization(owner, tmp_path):
    path = tmp_path / "owner.json"
    save(path, owner)
    assert "trust" not in json.loads(path.read_bytes())
    assert Enrollment.load(path).trust == "signed"
    data = json.loads(path.read_bytes())
    data.pop("keys")
    data["feed"] = "github://org/repo"
    path.write_text(json.dumps(data))
    enrolled = Enrollment.load(path)
    assert enrolled.trust == "github" and enrolled.keys == {}
    assert (
        replace(enrolled, feed="github://org/other").authority_hash() != enrolled.authority_hash()
    )
    save(path, Schedule())
    assert "source" not in json.loads(path.read_bytes())


@pytest.mark.parametrize("feed", ["https://example.com/feed", "github://../repo"])
def test_keyless_arbitrary_feed_rejected(owner, feed):
    with pytest.raises(UpdateError):
        replace(owner, feed=feed, keys={}, trust=None)


def test_signed_mode_cannot_silently_drop_keys(owner):
    with pytest.raises(UpdateError, match="signature_keys_required"):
        replace(owner, keys={})


def test_repository_floor_and_mode_are_durable(owner, manifest):
    enrolled = github_owner(owner)
    state = Schedule()
    accept(manifest, enrolled, state)
    assert state.source == enrolled.feed
    accept(manifest, enrolled, state)
    with pytest.raises(UpdateError, match="manifest_replay"):
        accept(replace(manifest, revision="b" * 40), enrolled, state)
    with pytest.raises(UpdateError, match="trust_migration"):
        accept(manifest, replace(enrolled, feed="github://org/other"), state)
    with pytest.raises(UpdateError, match="trust_migration"):
        accept(manifest, owner, state)
    legacy = replace(state, source="")
    with pytest.raises(UpdateError, match="trust_migration"):
        accept(manifest, enrolled, legacy)


@pytest.mark.parametrize("fault", ["none", "digest", "size", "bundle", "source", "sequence", "url"])
async def test_repository_metadata_binding(owner, manifest, tmp_path, monkeypatch, fault):
    enrolled = github_owner(owner)
    client = GitHub(enrolled)
    names = asset_names(manifest.channel, manifest.platform)
    tag = f"runner-stable-1-{manifest.platform}"
    url = f"https://github.com/org/repo/releases/download/{tag}/{names[1]}"
    contract = replace(manifest, url=url)
    content = canonical(asdict(contract))
    path = tmp_path / "manifest"
    path.write_bytes(content)
    release = Release(
        tag,
        1,
        2,
        url,
        contract.sequence,
        contract.size,
        len(content),
        "sha256:" + digest(content),
        "sha256:" + contract.sha256,
    )
    if fault == "digest":
        release = replace(release, manifest_digest=None)
    elif fault == "size":
        release = replace(release, manifest_size=1)
    elif fault == "bundle":
        release = replace(release, bundle_digest="sha256:" + "0" * 64)
    elif fault == "sequence":
        release = replace(release, sequence=2)
    elif fault == "url":
        release = replace(release, bundle_url="https://evil.example/bundle")

    async def fetch(url, destination, limit):
        assert url == f"https://api.github.com/repos/org/repo/commits/{tag}"
        destination.write_text(
            json.dumps({"sha": "b" * 40 if fault == "source" else contract.revision})
        )

    monkeypatch.setattr(client, "fetch", fetch)
    if fault == "none":
        assert await client.metadata(release, path) == contract
    else:
        with pytest.raises(UpdateError):
            await client.metadata(release, path)
    assert not path.with_suffix(".commit").exists()


def test_unsigned_metadata_never_counts_as_signature(manifest):
    content = canonical(asdict(manifest))
    assert parse_github(content) == manifest
    with pytest.raises(UpdateError):
        verify(content, {})
    with pytest.raises(UpdateError, match="noncanonical"):
        parse_github(content + b"\n")
    with pytest.raises(UpdateError, match="rotation"):
        parse_github(canonical(asdict(replace(manifest, revoked_keys=["old"]))))


def test_pack_and_resume_without_key(manifest, tmp_path, monkeypatch):
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "source.json").write_text(json.dumps({"revision": manifest.revision}))
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps(asdict(manifest)))
    output = tmp_path / "output"

    def archive_fixture(payload, target):
        target.write_bytes(b"offline archive")
        return manifest.files

    publish = Mock()
    monkeypatch.setattr(pack, "archive_payload", archive_fixture)
    monkeypatch.setattr(pack, "publish", publish)
    monkeypatch.setattr(
        sys,
        "argv",
        ["pack", "--payload", str(payload), "--metadata", str(metadata), "--output", str(output)],
    )
    pack.main()
    path = output / asset_names(manifest.channel, manifest.platform)[0]
    assert parse_github(path.read_bytes()).sha256 == digest(b"offline archive")
    publish.assert_not_called()
    monkeypatch.setattr(
        sys, "argv", ["pack", "--output", str(output), "--resume-manifest", str(path), "--publish"]
    )
    pack.main()
    publish.assert_called_once()


@pytest.mark.parametrize(
    "content", [b"null", b"[]", b"42", b"{}", b'{"files":null}', b'{"files":[]}']
)
def test_malformed_github_manifest_has_safe_reason(content):
    with pytest.raises(UpdateError, match="invalid_github_manifest"):
        parse_github(content)


@pytest.mark.parametrize("change", ["feed", "enabled", "trust"])
async def test_enrollment_input_race_never_persists_changed_grant(
    owner, manifest, tmp_path, monkeypatch, change
):
    enrolled = replace(github_owner(owner), root=str(tmp_path / "new-enrollment"))
    path = tmp_path / "input.json"
    save(path, enrolled)
    monkeypatch.setattr(enroll, "validate_owner", Mock())

    async def baseline(owner, archive, local_manifest):
        return enroll.Baseline(manifest, tmp_path / "bundle")

    async def stage(archive, contract, owner):
        data = json.loads(path.read_text())
        data[change] = {"feed": "github://org/other", "enabled": False, "trust": "invalid"}[change]
        path.write_text(json.dumps(data))
        return tmp_path / "generation"

    monkeypatch.setattr(enroll, "github_baseline", baseline)
    monkeypatch.setattr(enroll, "stage", stage)
    units = Mock()
    monkeypatch.setattr(enroll, "units", units)
    with pytest.raises(UpdateError):
        await enroll.prepare(path, None, None)
    assert not (tmp_path / "new-enrollment/enrollment.json").exists()
    assert not (tmp_path / "new-enrollment/current.json").exists()
    units.assert_not_called()


def test_legacy_authority_hash_is_byte_compatible(owner):
    data = asdict(owner)
    for key in (
        "enabled",
        "pin",
        "feed",
        "channel",
        "keys",
        "github_token_env",
        "trust",
        "supervisor",
        "launchd_plist",
    ):
        data.pop(key)
    assert owner.authority_hash() == digest(canonical(data))
