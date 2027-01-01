"""Loopback fixture for the server integration test. No host config or credentials."""

import asyncio
import json
import os
import sys
from pathlib import Path

from aiohttp import web

from runner.build_info import RunningBuild  # HM_ROLLOUT_ONLY
from runner.config import Config
from runner.daemon import create_control_app
from runner.manager import Manager
from runner.registration import register_once
from runner.store import Store
from runner.updates.control import load_generation, load_policy
from tests.admin_fixture import RELEASE, fake_identity
from tests.policy_fixture import override, prepare


def interrupt_commit(statement: str) -> None:
    if statement == "COMMIT":
        os._exit(77)


class RegistrationReply:
    store: Store
    status = 200
    interrupt = False

    def post(self, url: str, **kwargs: object) -> "RegistrationReply":
        assert url == "https://fixture.invalid/api/runners/register"
        assert not kwargs["allow_redirects"]
        if not (Path(sys.argv[1]) / "automatic").exists():
            assert kwargs["json"]["signed_dispatch"]
        print(json.dumps(kwargs["json"]), flush=True)
        self.data = json.loads(sys.stdin.readline())
        if self.interrupt:
            self.store.db.set_trace_callback(interrupt_commit)
        self.status = self.data.pop("fixture_http_status", 200)
        return self

    async def __aenter__(self) -> "RegistrationReply":
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    async def json(self) -> dict:
        return self.data


async def main() -> None:
    runner_id = sys.stdin.readline().strip()
    fixture = Path(sys.argv[1])
    if len(sys.argv) > 2:
        profile, mode = sys.argv[2:]
        state = fixture / "state"
        state.mkdir(mode=0o700)
        commands = {
            harness: (sys.executable, str(Path(__file__).with_name("fake_agent.py").resolve()))
            for harness in ("codex", "claude")
        }
        config = Config(
            (fixture / "project",),
            fixture / "local.sock",
            state,
            commands,
            startup_timeout=5,
            run_timeout=1800 if mode == "assignments" else 15,
        )
        prepare(
            config,
            runner_id,
            profile,
            assignments=mode == "assignments",
            signed=mode != "automatic",
        )
        if mode == "delegated":
            override(fixture / "updates", profile)
    path = fixture / "updates/releases" / RELEASE / "runner.yaml"
    fake_identity()
    config = Config.load(path)
    store = Store(
        (config.state_dir if (fixture / "automatic").exists() else fixture) / "runs.sqlite3"
    )
    RegistrationReply.store = store
    manager = Manager(config, store)
    # HM_ROLLOUT_ONLY — TEMPORARY. Synthetic version only.
    if (fixture / "rollout-build").exists():
        manager.running_build = RunningBuild(
            "a" * 40, "b" * 64, int((fixture / "rollout-build").read_text()), "linux", "stable"
        )
    manager.runner_id = runner_id
    manager.config_path = path
    manager.generation = load_generation(path)
    load_policy(manager)
    automatic = (fixture / "automatic").exists()
    for _ in range(1 if automatic else 2):
        status = await register_once(
            RegistrationReply(), config, manager, runner_id, "Fixture", "hm_owner_fixture"
        )
        assert status == 200
    app = web.AppRunner(create_control_app(manager), access_log=None)
    await app.setup()
    try:
        await web.TCPSite(app, "127.0.0.1", 0).start()
        print(app.addresses[0][1], flush=True)
        while True:
            command = (await asyncio.to_thread(sys.stdin.readline)).strip()
            if not automatic or command not in ("heartbeat", "interrupt-commit"):
                break
            if command == "interrupt-commit":
                # Install only after constructing the proof, when the server
                # reply arrives. Stop inside the actual SQLite transition.
                RegistrationReply.interrupt = True
            if (fixture / "rescan").exists():
                await manager.refresh_async()
            await register_once(
                RegistrationReply(), config, manager, runner_id, "Fixture", "hm_owner_fixture"
            )
            print("ok", flush=True)
    finally:
        await app.cleanup()
        await manager.shutdown()
        store.close()


if __name__ == "__main__":
    asyncio.run(main())
