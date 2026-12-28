"""Loopback fixture for the server integration test. No host config or credentials."""

import asyncio
import json
import sys
from pathlib import Path

from aiohttp import web

from runner.config import Config
from runner.daemon import create_control_app
from runner.manager import Manager
from runner.registration import register_once
from runner.store import Store
from runner.updates.control import load_generation
from tests.admin_fixture import RELEASE, fake_identity


class RegistrationReply:
    status = 200

    def post(self, url: str, **kwargs: object) -> "RegistrationReply":
        assert url == "https://fixture.invalid/api/runners/register"
        assert not kwargs["allow_redirects"]
        assert kwargs["json"]["signed_dispatch"]
        print(json.dumps(kwargs["json"]), flush=True)
        self.data = json.loads(sys.stdin.readline())
        return self

    async def __aenter__(self) -> "RegistrationReply":
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    async def json(self) -> dict:
        return self.data


async def main() -> None:
    runner_id = sys.stdin.readline().strip()
    root = Path.cwd()
    fixture = Path(sys.argv[1])
    commands = {
        harness: (sys.executable, str(root / "tests/fake_agent.py"))
        for harness in ("codex", "claude")
    }
    config = Config(
        (fixture / "project",),
        fixture / "local.sock",
        fixture,
        commands,
        authenticated_dispatch=True,
        hivemake_url="https://fixture.invalid",
        listen_host="100.64.0.10",
        startup_timeout=5,
        run_timeout=15,
    )
    path = fixture / "updates/releases" / RELEASE / "runner.yaml"
    if path.exists():
        fake_identity()
        config = Config.load(path)
    store = Store(fixture / "runs.sqlite3")
    manager = Manager(config, store)
    manager.runner_id = runner_id
    if path.exists():
        manager.config_path = path
        manager.generation = load_generation(path)
    for _ in range(2):
        status = await register_once(
            RegistrationReply(), config, manager, runner_id, "Fixture", "hm_owner_fixture"
        )
        assert status == 200
    app = web.AppRunner(create_control_app(manager), access_log=None)
    await app.setup()
    try:
        await web.TCPSite(app, "127.0.0.1", 0).start()
        print(app.addresses[0][1], flush=True)
        await asyncio.to_thread(sys.stdin.readline)
    finally:
        await app.cleanup()
        await manager.shutdown()
        store.close()


if __name__ == "__main__":
    asyncio.run(main())
