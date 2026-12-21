#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
contract=${DUCKPANEL_CONTRACT:-$(./scripts/contract.sh)}

# Keep uv outside the adapter so the runner sends SIGKILL directly to Python.
uv run node "$contract/dist/cli.js" --adapter "python conformance/adapter.py"
exec uv run node "$contract/dist/cli.js" --adapter "python conformance/server_adapter.py"
