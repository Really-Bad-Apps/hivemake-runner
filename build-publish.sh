#!/usr/bin/env bash
# GitHub release packaging (no signing key required); publication requires explicit --publish.
set -euo pipefail
cd "$(dirname "$0")"
if [[ -f .venv/bin/activate ]]; then
  source .venv/bin/activate
else
  source bin/activate
fi
# Default is local packaging. --publish explicitly authorizes release upload/promotion.
exec python -m runner.updates.pack "$@"
