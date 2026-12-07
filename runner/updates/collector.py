"""Owner-side receipt collection using the runner's existing private listener boundary."""

import ipaddress
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp

from ..upgrade_state import atomic_write
from .models import Receipt, UpdateError
from .reports import ReleaseReport, publish_local


@dataclass(frozen=True)
class Source:
    runner_id: str
    url: str

    def __post_init__(self) -> None:
        UUID(self.runner_id)
        parsed = urlsplit(self.url)
        private = False
        try:
            address = ipaddress.ip_address(parsed.hostname or "")
            private = address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            pass
        if (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and private)
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise UpdateError("invalid_receipt_source")


async def collect(sources: list[Source], destination: Path) -> list[ReleaseReport]:
    cache_path = destination.with_suffix(".receipts.json")
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    allowed = {source.runner_id for source in sources}
    cache = {key: value for key, value in cache.items() if value["runner_id"] in allowed}
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
        for source in sources:  # keep concurrency low; offline hosts don't generate escalations
            try:
                async with client.get(
                    source.url.rstrip("/") + "/updates", allow_redirects=False
                ) as response:
                    if response.status != 200:
                        continue
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        raw.extend(chunk)
                        if len(raw) > 65536:
                            break
                    if len(raw) > 65536:
                        continue
                    for value in json.loads(raw)["receipts"]:
                        try:
                            receipt = Receipt(**value)
                        except (ValueError, TypeError, AttributeError):
                            continue
                        if receipt.runner_id == source.runner_id:
                            cache[source.runner_id + ":" + receipt.release] = asdict(receipt)
            except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError):
                continue  # cached evidence remains; normal online/offline status is separate
    atomic_write(cache_path, json.dumps(cache, sort_keys=True) + "\n")
    return publish_local([Receipt(**value) for value in cache.values()], destination)
