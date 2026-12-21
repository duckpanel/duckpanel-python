#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
uv run --with pip-audit pip-audit
