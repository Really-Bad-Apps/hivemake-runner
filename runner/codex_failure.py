"""Name the reason a Codex run failed instead of returning its error text as an answer."""

import json
import re

from acp.exceptions import RequestError

MAX_DETAIL = 300
TURN_FAILED = "Codex turn failed."
MODEL_UNSUPPORTED = "codex_model_unsupported"
AUTHENTICATION = "codex_authentication_required"
USAGE_LIMIT = "codex_usage_limit"
PROVIDER_ERROR = "codex_provider_error"
VERSION_UNSUPPORTED = "codex_version_unsupported"
SANDBOX_UNAVAILABLE = "codex_sandbox_unavailable"
SUMMARIES = {
    MODEL_UNSUPPORTED: "The configured model is not supported by this Codex or account",
    AUTHENTICATION: "Codex needs a new login",
    USAGE_LIMIT: "The Codex usage limit was reached",
    PROVIDER_ERROR: "The Codex provider rejected the request",
    VERSION_UNSUPPORTED: "This Codex cannot keep unattended commands inside its sandbox",
    SANDBOX_UNAVAILABLE: "The Codex sandbox could not be used, so nothing was run",
}
ERROR_INFO = {
    "modelNotFound": MODEL_UNSUPPORTED,
    "unauthorized": AUTHENTICATION,
    "usageLimitExceeded": USAGE_LIMIT,
    "projectSpendLimitExceeded": USAGE_LIMIT,
}
# Codex ACP uses these JSON-RPC codes for the same two conditions.
ERROR_CODES = {-32000: AUTHENTICATION, -32003: USAGE_LIMIT}
SECRET = re.compile(r"(?i)\bbearer\s+\S+|\b(?:sk|hm|ghp|gho|github_pat)[-_]\S+|\beyJ\S{16,}")


class CodexFailure(Exception):
    def __init__(self, code: str, provider_message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.provider_message = provider_message

    def detail(self, version: str, *, include_message: bool) -> str:
        text = f"{SUMMARIES[self.code]} (Codex {version})"
        if include_message and self.provider_message:
            text += f": {self.provider_message}"
        return text


def sanitized(message: object) -> str:
    if not isinstance(message, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in message)
    return SECRET.sub("[redacted]", " ".join(printable.split()))[:MAX_DETAIL]


def provider_error(text: str) -> dict | None:
    """Decode text that is exactly one provider error envelope, nothing else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("type") != "error"
        or type(value.get("status")) is not int
        or value["status"] < 400
        or not isinstance(value.get("error"), dict)
    ):
        return None
    return value


def from_completed(text: str) -> CodexFailure | None:
    """Older adapters end a failed turn normally with only the error as the answer.

    Require the whole answer to be Codex warnings followed by one error envelope. An
    answer that quotes an error has other text around it and stays an answer.
    """
    lines = text.strip().splitlines()
    while lines and (not lines[0].strip() or lines[0].startswith("Warning: ")):
        lines.pop(0)
    envelope = provider_error("\n".join(lines))
    if envelope is None:
        return None
    error = envelope["error"]
    code = PROVIDER_ERROR
    if error.get("code") == "model_not_found":
        code = MODEL_UNSUPPORTED
    elif envelope["status"] == 401:
        code = AUTHENTICATION
    return CodexFailure(code, sanitized(error.get("message")))


def from_request_error(exc: RequestError, text: str) -> CodexFailure | None:
    """Current adapters reject a failed turn; the text before it holds the provider's message."""
    data = exc.data if isinstance(exc.data, dict) else {}
    info = data.get("codexErrorInfo")
    if isinstance(info, str) and info in ERROR_INFO:
        code = ERROR_INFO[info]
    elif exc.code in ERROR_CODES:
        code = ERROR_CODES[exc.code]
    elif data.get("message") == TURN_FAILED:
        code = PROVIDER_ERROR
    else:
        return None
    return CodexFailure(code, rejected_message(text) if data.get("message") == TURN_FAILED else "")


def rejected_message(text: str) -> str:
    """Codex ACP sends the provider's message as the last text before "Codex turn failed."."""
    lines = text.strip().splitlines()
    if not lines:
        return ""
    envelope = provider_error(lines[-1])
    return sanitized(envelope["error"].get("message") if envelope else lines[-1])
