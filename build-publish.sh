#!/usr/bin/env bash
# Offline release packaging entry point. Publication is a separately authorized operation.
set -euo pipefail
cd "$(dirname "$0")"
if [[ -f .venv/bin/activate ]]; then
  source .venv/bin/activate
else
  source bin/activate
fi
# No key generation, network access, uploads, tags, commits or host mutations.
exec python -m runner.updates.pack "$@"
