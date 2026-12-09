import json
from dataclasses import FrozenInstanceError

import pytest

from runner.build_info import capture_running_build


def payload(path, revision, sequence):
    path.mkdir()
    (path / "source.json").write_text(json.dumps({"revision": revision}))
    (path / "manifest.json").write_text(
        json.dumps(
            {
                "revision": revision,
                "sequence": sequence,
                "sha256": str(sequence) * 64,
                "platform": "linux-x86_64",
                "channel": "stable",
            }
        )
    )
    return path


def test_startup_snapshot_staging_activation_and_rollback(tmp_path):
    old = payload(tmp_path / "old", "a" * 40, 1)
    current = capture_running_build(old)
    new = payload(tmp_path / "staged", "b" * 40, 2)
    assert current.source_sha == "a" * 40
    assert capture_running_build(new).release_sequence == 2
    assert capture_running_build(old) == current  # rollback starts old payload
    (old / "source.json").write_text(json.dumps({"revision": "c" * 40}))
    assert current.source_sha == "a" * 40  # disk changes do not rewrite process snapshot
    assert capture_running_build(old) is None  # inconsistent metadata on next boot
    with pytest.raises(FrozenInstanceError):
        current.source_sha = "c" * 40


def test_unknown_checkout_and_source_only_payload(tmp_path):
    assert capture_running_build(tmp_path) is None
    (tmp_path / "source.json").write_text(json.dumps({"revision": "a" * 40}))
    result = capture_running_build(tmp_path)
    assert result.source_sha == "a" * 40
    assert result.release_sequence is None


@pytest.mark.parametrize("content", ["null", "[]", "{}", "{", '{"revision": "bad"}'])
def test_bad_metadata_is_unknown(tmp_path, content):
    (tmp_path / "source.json").write_text(content)
    assert capture_running_build(tmp_path) is None
