"""Failed Codex turns are recorded as failures; answers that quote errors are not."""

import json

import pytest
from acp.exceptions import RequestError
from test_runner import finished

from runner import codex_failure
from runner.codex_failure import from_completed, from_request_error

WARNING = "Warning: Model metadata for `gpt-x` not found. Defaulting to fallback metadata.\n\n"
ERROR = json.dumps({
    "type": "error", "status": 400,
    "error": {"type": "invalid_request_error", "code": "model_not_found",
              "message": "The 'gpt-x' model is not supported when using Codex."},
})
ANSWER = '{"outcome":"resolve","message":"Done."}'


@pytest.mark.parametrize("text", [ERROR, WARNING + ERROR, WARNING + ERROR + "\n\n"])
def test_error_only_answer_is_a_failure(text):
    failure = from_completed(text)
    assert failure.code == codex_failure.MODEL_UNSUPPORTED
    assert "gpt-x" in failure.provider_message


@pytest.mark.parametrize("text", [
    "", "ok", ANSWER, WARNING + ANSWER, "The log says:\n" + ERROR, ERROR + "\n" + ANSWER,
    json.dumps({"outcome": "resolve", "message": ERROR}), f"```json\n{ERROR}\n```",
    '{"type":"error"}', '{"type":"error","status":200,"error":{}}', "[" * 5000,
])
def test_answers_that_quote_errors_stay_answers(text):
    assert from_completed(text) is None


@pytest.mark.parametrize("code,data,expected", [
    (-32603, {"message": "Codex turn failed.", "codexErrorInfo": "modelNotFound"},
     codex_failure.MODEL_UNSUPPORTED),
    (-32603, {"message": "Codex turn failed.", "codexErrorInfo": "serverOverloaded"},
     codex_failure.PROVIDER_ERROR),
    (-32603, {"message": "Codex turn failed.", "codexErrorInfo": {"other": {}}},
     codex_failure.PROVIDER_ERROR),
    (-32003, None, codex_failure.USAGE_LIMIT),
    (-32000, None, codex_failure.AUTHENTICATION),
])
def test_rejected_turn_is_named(code, data, expected):
    failure = from_request_error(RequestError(code, "Internal error", data), WARNING + ERROR)
    assert failure.code == expected


@pytest.mark.parametrize("text,expected", [
    ("Working on it.\n\nThe model is not supported.\n\n", "The model is not supported."),
    (WARNING + ERROR, "The 'gpt-x' model is not supported when using Codex."),
    ("", ""),
])
def test_rejected_turn_keeps_the_provider_message(text, expected):
    exc = RequestError(-32603, "Internal error", {"message": "Codex turn failed."})
    assert from_request_error(exc, text).provider_message == expected


def test_quota_rejection_does_not_quote_the_agent():
    assert from_request_error(RequestError(-32003, "Quota", None), "My notes").provider_message == ""


def test_other_adapter_errors_keep_the_generic_reason():
    assert from_request_error(RequestError(-32603, "Internal error", {"details": "x"}), "") is None


def test_provider_message_is_bounded_and_redacted():
    text = codex_failure.sanitized("bad\x1b[0m\nBearer abc.def sk-secret123 " + "x" * 900)
    assert len(text) <= codex_failure.MAX_DETAIL
    assert "abc.def" not in text and "secret123" not in text and "\x1b" not in text


@pytest.mark.parametrize("prompt", ["raw:" + WARNING + ERROR, "raw:LOCAL_REJECTED_TURN\n" + ERROR])
async def test_run_records_reason_and_expires_session(manager, prompt):
    session = manager.new_session("demo")
    result = await finished(manager, manager.submit(session["id"], prompt)["id"])
    assert (result["status"], result["error"]) == ("failed", "codex_model_unsupported")
    assert "version unknown" in result["error_detail"]
    assert "gpt-x" in result["error_detail"]
    assert manager.get_session(session["id"])["status"] == "expired"
    assert not manager.busy


async def test_same_text_from_claude_is_unchanged(manager, config):
    (config.roots[0] / "agent.yaml").write_text(
        "version: 1\nid: demo\nname: Demo\nharness: claude\n"
    )
    manager.refresh()
    session = manager.new_session("demo")
    result = await finished(manager, manager.submit(session["id"], "raw:" + ERROR)["id"])
    assert (result["status"], result["error"]) == ("completed", None)
    assert "error_detail" not in result
