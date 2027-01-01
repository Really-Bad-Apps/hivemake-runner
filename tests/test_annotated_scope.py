"""Synthetic fixed host declarations and private-group ancestry."""

import os
import pwd
import socket
from pathlib import Path

import pytest

from runner import compose_scope as scope
from runner import policy_setup


def test_private_parent(tmp_path: Path) -> None:
    path = tmp_path / "settings"
    path.write_bytes(b"sealed")
    path.chmod(0o600)
    tmp_path.chmod(0o775)
    assert scope.read_owned(path, private=True) == b"sealed"


def check(values: dict[str, str]) -> None:
    text = (
        "## Installed host scope\n\n"
        f"- Host: {values['HOSTNAME']}\n"
        f"- Execution OS user: {values['OS_USER']}\n"
        f"- Compose file and project: {values['COMPOSE_PROJECT']}\n"
        f"{scope.OWNED}{values['OWNED_SERVICES']}\n\n"
        "Owner restrictions (remain binding):\nPrivate fixture."
    )
    scope.verify_fixed(text, values)


@pytest.fixture
def fields() -> dict[str, str]:
    return dict(
        HOSTNAME=socket.gethostname(),
        OS_USER=pwd.getpwuid(os.geteuid()).pw_name,
        COMPOSE_PROJECT="/demo/app.yml demo",
        OWNED_SERVICES="api, worker",
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HOSTNAME", socket.gethostname() + " (primary)"),
        ("OS_USER", pwd.getpwuid(os.geteuid()).pw_name + " (owner)"),
        ("COMPOSE_PROJECT", "file `/demo/app.yml`, project `demo`"),
        ("COMPOSE_PROJECT", "/demo/app.yml, compose project `demo` (local)"),
        ("COMPOSE_PROJECT", "/demo/app.yml (compose project `demo`, example)"),
        ("OWNED_SERVICES", "api, worker. Excluded (protected): db (local)."),
        (
            "OWNED_SERVICES",
            "every service in /demo/app.yml EXCEPT db; api and worker are restricted ONLY under the local deployment policy",
        ),
        (
            "OWNED_SERVICES",
            "api, worker, and any additional app service subject to review NOT including: db, cache",
        ),
    ],
)
def test_fixed_fields(fields: dict[str, str], key: str, value: str) -> None:
    check(dict(fields, **{key: value}))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HOSTNAME", "unrelated.invalid (primary)"),
        ("HOSTNAME", socket.gethostname() + " or other"),
        ("OS_USER", "unrelated (operator)"),
        ("COMPOSE_PROJECT", "/one, project `first`; project `second`"),
        ("COMPOSE_PROJECT", "file `/one`, project `demo` or `second`"),
        ("COMPOSE_PROJECT", "/one, project `none`"),
        ("OWNED_SERVICES", "every service in /other except db; worker only under conditions"),
        ("OWNED_SERVICES", "api, api. Excluded (protected): db (local)."),
        ("OWNED_SERVICES", "api, and any service"),
        ("OWNED_SERVICES", "api, worker or cache"),
        (
            "OWNED_SERVICES",
            "every service in /demo/App.yml EXCEPT db; worker ONLY under conditions",
        ),
        (
            "OWNED_SERVICES",
            "every service in /demo/app.yml EXCEPT NONE; worker ONLY under conditions",
        ),
    ],
)
def test_ambiguous_fields(fields: dict[str, str], key: str, value: str) -> None:
    with pytest.raises(scope.ScopeError):
        check(dict(fields, **{key: value}))


def test_unsafe_parent_or_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings"
    path.write_bytes(b"sealed")
    path.chmod(0o600)
    tmp_path.chmod(0o777)
    with pytest.raises(scope.ScopeError, match="unsafe_parent"):
        scope.read_owned(path)
    tmp_path.chmod(0o775)
    monkeypatch.setattr(scope, "private_group", shared)
    with pytest.raises(scope.ScopeError, match="unsafe_parent"):
        scope.read_owned(path)
    tmp_path.chmod(0o700)
    path.chmod(0o660)
    with pytest.raises(scope.ScopeError, match="unsafe_file"):
        scope.read_owned(path)
    with pytest.raises(scope.ScopeError, match="unsafe_file"):
        scope.read_owned(path, private=True)


def shared(gid: int) -> bool:
    return False


def test_log_reason_only(caplog: pytest.LogCaptureFixture) -> None:
    policy_setup.log_failure(scope.ScopeError("ambiguous_compose_project"))
    policy_setup.log_failure(ValueError("fixture owner text"))
    assert "ambiguous_compose_project" in caplog.text
    assert "fixture owner text" not in caplog.text
