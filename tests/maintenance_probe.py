"""One foreground command launched by the fixture ACP adapter."""

import json
import time
from pathlib import Path

import httpx

if __name__ == "__main__":
    spec = json.loads(Path("probe.json").read_text())
    transport = httpx.HTTPTransport(uds=spec["socket"])
    with httpx.Client(transport=transport, base_url="http://runner") as client:
        for step in range(2):
            response = client.post(spec["path"], json=spec["body"])
            result = [response.status_code, response.json()]
            Path("result.tmp").write_text(json.dumps(result))
            Path("result.tmp").rename(f"result-{step}")
            deadline = time.monotonic() + 6
            while not Path(f"continue-{step}").exists():
                if time.monotonic() > deadline:
                    raise TimeoutError
                time.sleep(0.02)
