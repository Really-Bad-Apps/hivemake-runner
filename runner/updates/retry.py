"""Durable retry policy and bounded, credential-free scheduling visibility."""

import json
import logging
import secrets
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Mapping

import aiohttp

from .models import Enrollment, Receipt, Schedule, UpdateError
from .state import emit, public_status, save, schedule


class RetryableError(UpdateError):
    def __init__(self, reason: str, retry_after: int = 0) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


def retry_after(headers: Mapping[str, str]) -> int:
    now = int(time.time())
    delays = [0]
    value = headers.get("Retry-After", "")
    try:
        delays.append(
            int(value) if value.isdigit() else int(parsedate_to_datetime(value).timestamp()) - now
        )
    except (ValueError, TypeError, OverflowError):
        pass
    if headers.get("X-RateLimit-Remaining") == "0":
        try:
            delays.append(int(headers.get("X-RateLimit-Reset", "0")) - now)
        except ValueError:
            pass
    return max(delays)


def transient_delay(failures: int) -> int:
    base = min(300 * 2 ** min(max(failures - 1, 0), 4), 3300)
    return base + secrets.randbelow(min(base // 5, 300) + 1)


@dataclass
class RetryStatus:
    blocked: str = ""
    observed_at: int = 0
    last_event: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.blocked, str) or type(self.observed_at) is not int:
            raise UpdateError("retry_status_invalid")


def load(root: Path) -> RetryStatus:
    path = root / "retry-status.json"
    if not path.exists():
        return RetryStatus()
    return RetryStatus(**json.loads(path.read_text()))


def observe(owner: Enrollment, state: Schedule, event: str) -> None:
    root = Path(owner.root)
    status = load(root)
    now = int(time.time())
    if event == "waiting" and now - status.observed_at < 3600:
        return
    logging.getLogger(__name__).info(
        "update_schedule",
        extra={
            "runner_id": owner.runner_id,
            "event": event,
            "next_attempt": 0 if status.blocked or not owner.enabled else state.next_check,
            "failures": state.failures,
            "reason": status.blocked or public_status(root).get("reason", ""),
            "enabled": owner.enabled,
        },
    )
    status.observed_at = now
    status.last_event = event
    save(root / "retry-status.json", status)


def failed(owner: Enrollment, release_id: str, exc: Exception) -> None:
    root = Path(owner.root)
    state = schedule(root)
    state.failures += 1
    reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
    transient = isinstance(
        exc,
        (
            TimeoutError,
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            RetryableError,
        ),
    )
    transient = transient and not isinstance(
        exc, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)
    )
    if transient:
        delay = transient_delay(state.failures)
        if isinstance(exc, RetryableError):
            if exc.retry_after > delay:
                delay = exc.retry_after + secrets.randbelow(61)
        state.next_check = int(time.time()) + delay
    else:
        retry_status = load(root)
        retry_status.blocked = reason
        save(root / "retry-status.json", retry_status)
    save(root / "schedule.json", state)
    phase = "deferred" if transient and state.failures < 3 else "blocked"
    capabilities = exc.capabilities if isinstance(exc, UpdateError) else []
    emit(
        owner,
        Receipt(
            owner.runner_id,
            release_id,
            phase,
            reason,
            int(time.time()),
            required_capabilities=capabilities,
        ),
    )
    observe(owner, state, "retry_scheduled" if transient else "blocked")
