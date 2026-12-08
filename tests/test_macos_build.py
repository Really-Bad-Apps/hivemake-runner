"""Local checks for manual-only native build tooling; no CI or release activity."""

import json
import sys
from pathlib import Path

import pytest
import yaml

from dev_scripts import build_macos_bundle as build


def test_workflow_is_manual_readonly_and_pinned():
    workflow = yaml.load(
        Path(".github/workflows/build-macos-bundle.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["build"]
    assert job["runs-on"] == "macos-15"
    for step in job["steps"]:
        if "uses" in step:
            assert len(step["uses"].split("@")[1]) == 40
        assert "--publish" not in step.get("run", "")
    checkouts = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkouts[1]["with"]["ref"] == build.REVISION
    assert all(step["with"]["persist-credentials"] == "false" for step in checkouts)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{"result": {"protocolVersion": 1}}, {"error": {"code": -1}}])
async def test_adapter_initialize_check(tmp_path, result):
    executable = tmp_path / "adapter"
    response = json.dumps({"id": 1, **result})
    executable.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.readline()\nprint({response!r}, flush=True)\n"
    )
    executable.chmod(0o700)
    if "error" in result:
        with pytest.raises(RuntimeError, match="initialize failed"):
            await build.adapter_check(executable)
    else:
        await build.adapter_check(executable)
