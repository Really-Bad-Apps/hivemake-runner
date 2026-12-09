"""GitHub release discovery; transport credentials never cross the API origin."""

import asyncio
import json
import os
import platform
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from .manifest import MAX_MANIFEST, parse_github
from .models import GITHUB_REPOSITORY, Enrollment, Manifest, UpdateError, digest, https_url
from .retry import RetryableError, retry_after

REPOSITORY = GITHUB_REPOSITORY


def repository(feed: str) -> str:
    value = feed.removeprefix("github://")
    if not feed.startswith("github://") or not REPOSITORY.fullmatch(value):
        raise UpdateError("invalid_github_repository")
    return value


def asset_names(channel: str, target: str) -> tuple[str, str]:
    prefix = f"hivemake-{channel}-{target}"
    return prefix + ".manifest.json", prefix + ".tar.gz"


@dataclass(frozen=True)
class Release:
    tag: str
    manifest_id: int
    bundle_id: int
    bundle_url: str
    sequence: int = 0
    bundle_size: int = 0
    manifest_size: int = 0
    manifest_digest: str | None = None
    bundle_digest: str | None = None


class GitHub:
    def __init__(self, owner: Enrollment) -> None:
        self.repo = repository(owner.feed)
        self.token = None
        if owner.github_token_env:
            self.token = os.environ.get(owner.github_token_env)
            if not self.token or any(c.isspace() for c in self.token):
                raise UpdateError("github_credential_unavailable")

    def headers(self, url: str, binary: bool) -> dict[str, str]:
        result = {
            "Accept": "application/octet-stream" if binary else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if urlsplit(url).netloc == "api.github.com" and self.token:
            result["Authorization"] = "Bearer " + self.token
        return result

    async def fetch(self, url: str, destination: Path, limit: int, *, binary: bool = False) -> None:
        total = 1800 if binary and limit > MAX_MANIFEST else 300
        timeout = aiohttp.ClientTimeout(total=total, connect=15, sock_read=30)
        try:
            async with (
                asyncio.timeout(total),
                aiohttp.ClientSession(
                    timeout=timeout,
                    trust_env=False,
                    auto_decompress=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    headers={"Accept-Encoding": "identity"},
                ) as client,
            ):
                for attempt in range(4):
                    parsed = urlsplit(https_url(url))
                    if parsed.netloc not in {
                        "api.github.com",
                        "release-assets.githubusercontent.com",
                        "objects.githubusercontent.com",
                    }:
                        raise UpdateError("github_redirect_rejected")
                    # Redirects carry no credentials, even if redirected back to the API.
                    headers = self.headers(url, binary) if attempt == 0 else {}
                    async with client.get(url, headers=headers, allow_redirects=False) as response:
                        if binary and response.status in {301, 302, 303, 307, 308}:
                            url = response.headers.get("Location", "")
                            continue
                        if response.status in {401, 404}:
                            raise UpdateError("github_access_unavailable")
                        if response.status == 429 or (
                            response.status == 403
                            and (
                                response.headers.get("X-RateLimit-Remaining") == "0"
                                or "Retry-After" in response.headers
                            )
                        ):
                            raise RetryableError(
                                "github_rate_limited", retry_after(response.headers)
                            )
                        if response.status == 403:
                            raise UpdateError("github_access_denied")
                        if response.status >= 500 or response.status == 408:
                            raise RetryableError(
                                "download_unavailable", retry_after(response.headers)
                            )
                        if response.status != 200:
                            raise UpdateError("github_http_rejected")
                        size = 0
                        with destination.open("xb") as output:
                            async for chunk in response.content.iter_chunked(65536):
                                size += len(chunk)
                                if size > limit:
                                    raise UpdateError("download_too_large")
                                output.write(chunk)
                            output.flush()
                            os.fsync(output.fileno())
                        return
                raise UpdateError("github_redirect_limit")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise

    async def asset(self, identity: int, destination: Path, limit: int) -> None:
        if type(identity) is not int or identity <= 0:
            raise UpdateError("invalid_github_asset")
        await self.fetch(
            f"https://api.github.com/repos/{self.repo}/releases/assets/{identity}",
            destination,
            limit,
            binary=True,
        )

    async def discover(self, owner: Enrollment, destination: Path) -> Release | None:
        names = asset_names(owner.channel, f"{platform.system().lower()}-{platform.machine()}")
        listing = destination.with_suffix(".listing")
        selected = None
        selected_sequence = 0
        pattern = re.compile(
            r"runner-"
            + re.escape(owner.channel)
            + r"-([1-9][0-9]{0,18})-"
            + re.escape(f"{platform.system().lower()}-{platform.machine()}")
        )
        try:
            for page in range(1, 11):
                listing.unlink(missing_ok=True)
                await self.fetch(
                    f"https://api.github.com/repos/{self.repo}/releases?per_page=100&page={page}",
                    listing,
                    MAX_MANIFEST,
                )
                rows = json.loads(listing.read_bytes())
                if not isinstance(rows, list):
                    raise UpdateError("invalid_github_listing")
                for row in rows:
                    if not isinstance(row, dict):
                        raise UpdateError("invalid_github_listing")
                    if row.get("draft") is not False or row.get("prerelease") is not False:
                        continue
                    if not isinstance(row.get("tag_name"), str):
                        raise UpdateError("invalid_github_tag")
                    match = pattern.fullmatch(row["tag_name"])
                    if not match:
                        continue
                    sequence = int(match[1])
                    if selected is None or sequence > selected_sequence:
                        selected, selected_sequence = row, sequence
                if len(rows) < 100:
                    if selected:
                        release = self.release(selected, names, selected_sequence)
                        await self.asset(release.manifest_id, destination, MAX_MANIFEST)
                        return release
                    return None
            raise UpdateError("github_discovery_limit")
        finally:
            listing.unlink(missing_ok=True)

    def release(self, row: dict, names: tuple[str, str], sequence: int) -> Release:
        assets = row.get("assets")
        if not isinstance(assets, list) or not all(isinstance(a, dict) for a in assets):
            raise UpdateError("invalid_github_assets")
        matching = [a for a in assets if a.get("name") in names]
        if len(matching) != 2 or {a["name"] for a in matching} != set(names):
            raise UpdateError("incomplete_github_release")
        mapped = {a["name"]: a for a in matching}
        for asset in matching:
            if (
                type(asset.get("id")) is not int
                or asset["id"] <= 0
                or type(asset.get("size")) is not int
                or asset["size"] <= 0
                or asset.get("state") != "uploaded"
            ):
                raise UpdateError("invalid_github_asset")
        if mapped[names[0]]["size"] > MAX_MANIFEST or mapped[names[1]]["size"] > 2 * 1024**3:
            raise UpdateError("download_too_large")
        tag = row["tag_name"]
        return Release(
            tag,
            mapped[names[0]]["id"],
            mapped[names[1]]["id"],
            f"https://github.com/{self.repo}/releases/download/{tag}/{names[1]}",
            sequence,
            mapped[names[1]]["size"],
            mapped[names[0]]["size"],
            mapped[names[0]].get("digest"),
            mapped[names[1]].get("digest"),
        )

    async def metadata(self, release: Release, path: Path) -> Manifest:
        content = path.read_bytes()
        if release.manifest_size != len(content) or release.manifest_digest != "sha256:" + digest(
            content
        ):
            raise UpdateError("github_manifest_integrity_failed")
        manifest = parse_github(content)
        if (
            manifest.url != release.bundle_url
            or manifest.sequence != release.sequence
            or manifest.size != release.bundle_size
            or release.bundle_digest != "sha256:" + manifest.sha256
        ):
            raise UpdateError("github_metadata_mismatch")
        commit_path = path.with_suffix(".commit")
        try:
            commit_path.unlink(missing_ok=True)
            await self.fetch(
                f"https://api.github.com/repos/{self.repo}/commits/{release.tag}",
                commit_path,
                MAX_MANIFEST,
            )
            commit = json.loads(commit_path.read_bytes())
            if not isinstance(commit, dict) or commit.get("sha") != manifest.revision:
                raise UpdateError("github_tag_revision_mismatch")
        finally:
            commit_path.unlink(missing_ok=True)
        return manifest
