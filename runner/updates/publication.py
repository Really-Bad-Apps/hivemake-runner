"""Explicit publisher actions; resume only byte-identical assets, never overwrite."""

import json
import os
import re
import subprocess
import time
from pathlib import Path

from .bundle import file_hash
from .github import asset_names, repository
from .models import Manifest, UpdateError


def gh(arguments: list[str]) -> str:
    try:
        result = subprocess.run(
            ["gh", *arguments],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise UpdateError("github_publication_failed") from None
    if result.returncode:
        raise UpdateError("github_publication_failed")
    return result.stdout.strip()


def ensure_tag(repo: str, manifest: Manifest, tag: str) -> None:
    refs = json.loads(gh(["api", f"repos/{repo}/git/matching-refs/tags/{tag}"]))
    exact = [r for r in refs if r["ref"] == f"refs/tags/{tag}"]
    if not exact:
        gh(
            [
                "api",
                f"repos/{repo}/git/refs",
                "-f",
                f"ref=refs/tags/{tag}",
                "-f",
                f"sha={manifest.revision}",
            ]
        )
    actual = gh(["api", f"repos/{repo}/commits/{tag}", "--jq", ".sha"])
    if actual != manifest.revision:
        raise UpdateError("github_tag_revision_mismatch")


def assets_match(remote: dict, output: Path, names: tuple[str, str]) -> list[str]:
    assets = remote.get("assets")
    if (
        not isinstance(assets, list)
        or not all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in assets)
        or len({a["name"] for a in assets}) != len(assets)
    ):
        raise UpdateError("github_publication_assets_invalid")
    if any(a["name"] not in names for a in assets):
        raise UpdateError("github_publication_assets_invalid")
    missing = []
    for name in names:
        matches = [a for a in assets if a["name"] == name]
        if not matches:
            missing.append(name)
            continue
        asset = matches[0]
        path = output / name
        if (
            asset.get("state") != "uploaded"
            or asset.get("size") != path.stat().st_size
            or asset.get("digest") != "sha256:" + file_hash(path)
        ):
            raise UpdateError("github_publication_asset_mismatch")
    return missing


def release_url(repo: str, tag: str) -> str:
    # The REST by-tag endpoint only returns published releases. Resolve drafts
    # through gh's release lookup, then pin both verification reads to one ID.
    url = gh(["release", "view", tag, "--repo", repo, "--json", "apiUrl", "--jq", ".apiUrl"])
    pattern = r"https://api\.github\.com/repos/" + re.escape(repo) + r"/releases/[1-9][0-9]*"
    if not re.fullmatch(pattern, url):
        raise UpdateError("github_publication_release_url_invalid")
    return url


def publish(repo: str, manifest: Manifest, output: Path, *, resume: bool = False) -> None:
    repository("github://" + repo)
    tag = f"runner-{manifest.channel}-{manifest.sequence}-{manifest.platform}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", tag) or not 0 < manifest.sequence < 10**19:
        raise UpdateError("invalid_github_tag")
    if manifest.expires_at <= int(time.time()):
        raise UpdateError("expired_manifest")
    names = asset_names(manifest.channel, manifest.platform)
    if manifest.url != f"https://github.com/{repo}/releases/download/{tag}/{names[1]}":
        raise UpdateError("github_bundle_binding_mismatch")
    archive = output / names[1]
    if archive.stat().st_size != manifest.size or file_hash(archive) != manifest.sha256:
        raise UpdateError("bundle_checksum_mismatch")
    ensure_tag(repo, manifest, tag)
    if not resume:
        gh(
            [
                "release",
                "create",
                tag,
                "--repo",
                repo,
                "--verify-tag",
                "--title",
                tag,
                "--notes",
                "HiveMake runtime, adapters and policies.",
                "--draft",
                str(output / names[0]),
                str(archive),
            ]
        )
    url = release_url(repo, tag)
    remote = json.loads(gh(["api", url]))
    if (
        not isinstance(remote, dict)
        or remote.get("tag_name") != tag
        or remote.get("prerelease") is not False
        or type(remote.get("draft")) is not bool
    ):
        raise UpdateError("github_publication_release_mismatch")
    missing = assets_match(remote, output, names)
    if not remote["draft"]:
        if missing:
            raise UpdateError("github_published_release_incomplete")
        return  # Ambiguous publish succeeded. Do not alter published/immutable releases.
    if missing:
        gh(["release", "upload", tag, "--repo", repo, *[str(output / name) for name in missing]])
    checked = json.loads(gh(["api", url]))
    if (
        not isinstance(checked, dict)
        or checked.get("tag_name") != tag
        or assets_match(checked, output, names)
        or checked.get("draft") is not True
        or checked.get("prerelease") is not False
    ):
        raise UpdateError("github_publication_release_changed")
    gh(["release", "edit", tag, "--repo", repo, "--draft=false", "--latest"])
