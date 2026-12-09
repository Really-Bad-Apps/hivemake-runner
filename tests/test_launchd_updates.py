"""Linux fixtures only: no launchctl execution or native compatibility claim."""

import json
import os
import plistlib
import re
import sys
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_auto_updates import OLD
from test_auto_updates import owner as owner

from runner.updates import bundle, cli, launchd
from runner.updates.enroll import units
from runner.updates.models import UpdateError, canonical, digest
from runner.updates.pack import validate_native_check
from runner.updates.state import save


@pytest.fixture
def mac(owner, tmp_path, monkeypatch):
    def darwin() -> str:
        return "Darwin"

    monkeypatch.setattr(launchd.platform, "system", darwin)
    return replace(
        owner,
        supervisor="launchd",
        service="ai.hivemake.runner",
        launchd_plist=str(tmp_path / "runner.plist"),
    )


def test_existing_authority_hash_unchanged(owner):
    data = asdict(owner)
    for key in (
        "supervisor",
        "launchd_plist",
        "trust",
        "enabled",
        "pin",
        "feed",
        "channel",
        "keys",
        "github_token_env",
    ):
        data.pop(key)
    assert owner.authority_hash() == digest(canonical(data))


def test_units_and_literal_environment(mac, tmp_path, monkeypatch):
    root = Path(mac.root)
    units(mac, root / "releases" / OLD)
    runner = plistlib.loads((root / "units/ai.hivemake.runner.plist").read_bytes())
    worker = plistlib.loads(
        (root / "units" / ("ai.hivemake.update." + mac.runner_id + ".plist")).read_bytes()
    )
    assert runner["ProgramArguments"][5] == "launch"
    assert worker["ProgramArguments"][5] == "tick"
    assert worker["StartInterval"] == 60
    assert "KeepAlive" not in worker
    env = tmp_path / "runner.env"
    env.write_text("HM_LITERAL=$(touch /tmp/never-run)\n")
    monkeypatch.delenv("HM_LITERAL", raising=False)
    launchd.load_environment(replace(mac, environment=str(env)))
    assert os.environ["HM_LITERAL"] == "$(touch /tmp/never-run)"
    env.write_text("NOT_AN_ASSIGNMENT\n")
    with pytest.raises(UpdateError, match="invalid_environment_file"):
        launchd.load_environment(replace(mac, environment=str(env)))


@pytest.mark.asyncio
async def test_binding_pid_and_tamper(mac, monkeypatch):
    root = Path(mac.root)
    (root / "bootstrap.json").write_text(json.dumps({"release": OLD}))
    expected = launchd.definition(mac, root / "releases" / OLD, "launch")
    path = Path(mac.launchd_plist)
    path.write_bytes(plistlib.dumps(expected))
    path.chmod(0o600)

    async def command(argv, timeout):
        assert "-x" not in argv
        if argv[1] == "print" and argv[2].endswith("/" + mac.service):
            return print_fixture(mac, expected)
        if argv[1] == "list":
            return "PID Status Label\n123 0 ai.hivemake.runner"
        return ""

    monkeypatch.setattr(launchd, "command", command)
    supervisor = launchd.LaunchdSupervisor(mac)
    await supervisor.binding()
    assert await supervisor.pid() == "123"
    legacy = dict(expected)
    legacy.pop("StandardOutPath")
    legacy.pop("StandardErrorPath")
    path.write_bytes(plistlib.dumps(legacy))
    await supervisor.binding()
    path.write_bytes(plistlib.dumps(expected))
    expected["ProgramArguments"] = ["/bin/false"]
    with pytest.raises(UpdateError, match="service_binding_changed"):
        await supervisor.binding()


@pytest.mark.asyncio
async def test_recovery_stop_absent_and_start(mac, monkeypatch):
    supervisor = launchd.LaunchdSupervisor(mac)
    supervisor.binding = AsyncMock()
    supervisor.jobs = AsyncMock(return_value={})
    command = AsyncMock(return_value="")
    monkeypatch.setattr(launchd, "command", command)
    await supervisor.service("stop")
    command.assert_not_called()
    await supervisor.service("start")
    command.assert_awaited_once_with(
        ["/bin/launchctl", "bootstrap", f"gui/{mac.uid}", mac.launchd_plist], 40
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["nonsense", "1 0 repeated\n2 0 repeated"])
async def test_unknown_or_ambiguous_job_output_fails_closed(mac, monkeypatch, output):
    monkeypatch.setattr(launchd, "command", AsyncMock(return_value=output))
    with pytest.raises(UpdateError, match="launchd_"):
        await launchd.LaunchdSupervisor(mac).pid()


def test_native_gate_binds_runtime_and_bytes(tmp_path):
    manifest = SimpleNamespace(platform="darwin-arm64", python="3.13", node_major=26, files={})
    validate_native_check(None, manifest)
    path = tmp_path / "native.json"
    evidence = {"platform": "darwin-arm64", "python": "3.13", "node_major": 26, "files": {}}
    path.write_text(json.dumps(evidence))
    validate_native_check(path, manifest)
    for key, value in [("python", "3.12"), ("node_major", 24), ("files", {"changed": "hash"})]:
        bad = dict(evidence)
        bad[key] = value
        path.write_text(json.dumps(bad))
        with pytest.raises(UpdateError, match="native_validation_mismatch"):
            validate_native_check(path, manifest)


def test_linux_enrollment_preserves_old_reader_schema(owner, tmp_path):
    path = tmp_path / "enrollment.json"
    save(path, owner)
    data = json.loads(path.read_text())
    assert "supervisor" not in data
    assert "launchd_plist" not in data


def test_private_log_destinations(mac):
    root = Path(mac.root)
    launchd.prepare_units(mac, root / "releases" / OLD)
    assert (root / "logs").stat().st_mode & 0o777 == 0o700
    for action in ("launch", "tick"):
        definition = launchd.definition(mac, root / "releases" / OLD, action)
        for key in ("StandardOutPath", "StandardErrorPath"):
            path = Path(definition[key])
            assert path.parent == root / "logs"
            assert path.stat().st_mode & 0o777 == 0o600


def test_log_directory_symlink_rejected(mac, tmp_path):
    (Path(mac.root) / "logs").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(UpdateError, match="invalid_log_directory"):
        launchd.prepare_units(mac, Path(mac.root) / "releases" / OLD)


def test_published_bootstrap_checksums():
    guide = (Path(__file__).parents[1] / "docs/AUTO_UPDATES.md").read_text()
    hashes = re.findall(r"^    (?:MANIFEST|BUNDLE)_SHA=(\S+)$", guide, re.MULTILINE)
    # GitHub release asset API digests independently verified 2026-12-08.
    assert hashes == [
        "56af7ad29c981df9441f0722aa5de1066121b69fb09c1ce0ef97889bf6ace887",
        "bf89836c60305d2f669002d1de62e6c91e7e527058c461ba0b57ca0b75f33d85",
        "e758423211ea407829a1a339d0aacd2125424374e1ababd2c16ba14288daee6b",
        "d461300c373ea6402bc1916a39f3e8c28a49f614304d4bb0606b08afdc379e47",
    ]


@pytest.mark.asyncio
async def test_stop_waits_for_label_teardown(mac, monkeypatch):
    supervisor = launchd.LaunchdSupervisor(mac)
    supervisor.binding = AsyncMock()
    supervisor.jobs = AsyncMock(side_effect=[{mac.service: "-"}, {mac.service: "-"}, {}])
    command = AsyncMock(return_value="")
    sleep = AsyncMock()
    monkeypatch.setattr(launchd, "command", command)
    monkeypatch.setattr(launchd.asyncio, "sleep", sleep)
    await supervisor.service("stop")
    assert supervisor.jobs.await_count == 3
    sleep.assert_awaited_once_with(0.2)


def print_fixture(mac, expected) -> str:
    args = "\n".join("\t\t" + arg for arg in expected["ProgramArguments"])
    return (
        f"gui/{mac.uid}/{mac.service} = {{\n"
        f"\tpath = {mac.launchd_plist}\n"
        f"\tprogram = {expected['ProgramArguments'][0]}\n"
        f"\targuments = {{\n{args}\n\t}}\n"
        f"\tworking directory = {expected['WorkingDirectory']}\n"
        "\tenvironment = {\n\t\tprogram = ignored-secret\n\t}\n}"
    )


@pytest.mark.parametrize(
    "change", ["target", "missing", "duplicate", "nested", "truncated", "extra"]
)
def test_loaded_binding_rejects_ambiguous_formats(mac, change):
    expected = launchd.definition(mac, Path(mac.root) / "releases" / OLD, "launch")
    output = print_fixture(mac, expected)
    if change == "target":
        output = output.replace("gui/", "user/", 1)
    elif change == "missing":
        output = output.replace("working directory =", "unknown =")
    elif change == "duplicate":
        output = output.replace("\tpath =", "\tprogram = /bin/false\n\tpath =")
    elif change == "nested":
        output = output.replace("\targuments = {", "\targuments = {\n\t\tnested = {")
    elif change == "truncated":
        output = output[:-1]
    else:
        output += "\nother = {}"
    with pytest.raises(UpdateError, match="launchd_binding_output_unrecognized"):
        launchd.loaded_binding(output, f"gui/{mac.uid}/{mac.service}")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["path", "program", "working directory", "arguments"])
async def test_loaded_binding_drift_rejected_even_with_valid_disk_plist(mac, monkeypatch, field):
    root = Path(mac.root)
    (root / "bootstrap.json").write_text(json.dumps({"release": OLD}))
    expected = launchd.definition(mac, root / "releases" / OLD, "launch")
    Path(mac.launchd_plist).write_bytes(plistlib.dumps(expected))
    Path(mac.launchd_plist).chmod(0o600)
    output = print_fixture(mac, expected)
    if field == "arguments":
        output = output.replace("\t\t-B", "\t\t-I")
    else:
        output = output.replace(field + " = ", field + " = wrong-")
    command = AsyncMock(side_effect=["", "123 0 ai.hivemake.runner", output])
    monkeypatch.setattr(launchd, "command", command)
    with pytest.raises(UpdateError, match="service_binding_changed"):
        await launchd.LaunchdSupervisor(mac).binding()
    assert not any(c.args[0][1] in {"bootout", "bootstrap"} for c in command.call_args_list)


@pytest.mark.asyncio
async def test_command_failure_bounded_and_secret_safe():
    secret = "sensitive-do-not-log"
    with pytest.raises(UpdateError) as error:
        await bundle.command(
            [sys.executable, "-c", f"import sys;sys.stderr.write({secret!r}*100000);sys.exit(113)"]
        )
    assert "exit=113" in str(error.value)
    assert secret not in str(error.value)
    assert len(str(error.value)) < 150
    message = bundle.command_failure(
        ["/bin/launchctl", "print", secret], 113, b'Could not find service "secret"'
    )
    assert message == "command_failed:launchctl:print:exit=113:stderr=service_not_found"


@pytest.mark.parametrize("action", ["tick", "repair-launchd"])
def test_owner_repair_uses_fixed_worker_without_delegating(mac, monkeypatch, action):
    path = Path(mac.root) / "enrollment.json"
    save(path, mac)
    argv = ["cli", action, "--enrollment", str(path), "--now"]
    if action == "repair-launchd":
        argv.append("--acknowledge-owner-recovery")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "validate_owner", Mock())
    monkeypatch.setattr(cli, "load_environment", Mock())
    monkeypatch.setattr(cli, "setup_logging", Mock())
    monkeypatch.setattr(cli, "flush_logging", Mock())
    delegate = Mock()
    tick = AsyncMock()
    monkeypatch.setattr(cli, "delegate_worker", delegate)
    monkeypatch.setattr(cli, "tick", tick)
    monkeypatch.setattr(
        cli, "prepare_recovery_unit", Mock(return_value=Path(mac.root) / "unit.plist")
    )
    cli.main()
    assert delegate.call_count == (1 if action == "tick" else 0)
    tick.assert_awaited_once_with(path, True)


@pytest.mark.parametrize("ack,supervisor", [(False, "launchd"), (True, "systemd")])
def test_repair_requires_owner_ack_and_launchd(mac, ack, supervisor):
    path = Path(mac.root) / "enrollment.json"
    save(
        path,
        replace(
            mac,
            supervisor=supervisor,
            service=mac.service if supervisor == "launchd" else "runner.service",
            launchd_plist=mac.launchd_plist if supervisor == "launchd" else None,
        ),
    )
    args = SimpleNamespace(enrollment=path, acknowledge_owner_recovery=ack)
    with pytest.raises(UpdateError):
        cli.validate_repair(args)


def test_recovery_unit_anchor_requires_activated_verified_tooling(mac, tmp_path, monkeypatch):
    root = Path(mac.root)
    tooling = tmp_path / "tooling"
    tooling.mkdir()
    (tooling / "source.json").write_text(json.dumps({"revision": "f" * 40}))
    monkeypatch.setattr(launchd, "__file__", str(tooling / "runner/updates/launchd.py"))
    verify = Mock(return_value={"revision": "a" * 40})
    monkeypatch.setattr(launchd, "verify_generation", verify)
    (root / "units").mkdir()
    with pytest.raises(UpdateError, match="repair_not_activated"):
        launchd.prepare_recovery_unit(mac)
    assert list((root / "units").iterdir()) == []
    verify.return_value = {"revision": "f" * 40}
    before = (root / "current.json").read_bytes()
    unit = launchd.prepare_recovery_unit(mac)
    data = plistlib.loads(unit.read_bytes())
    assert data["ProgramArguments"][5] == "tick"
    assert data["ProgramArguments"][0] == str(root / "releases" / OLD / ".venv/bin/python")
    assert (root / "current.json").read_bytes() == before
    assert not Path(mac.launchd_plist).exists()  # preparation never installs host units


@pytest.mark.asyncio
async def test_owner_repair_busy_is_not_success(mac, monkeypatch):
    monkeypatch.setattr(cli, "tick", AsyncMock(side_effect=BlockingIOError()))
    prepare = Mock()
    monkeypatch.setattr(cli, "prepare_recovery_unit", prepare)
    with pytest.raises(UpdateError, match="repair_installation_busy"):
        await cli.execute(
            SimpleNamespace(
                action="repair-launchd", enrollment=Path(mac.root) / "enrollment.json", now=True
            )
        )
    prepare.assert_not_called()
