#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

DUCKPANEL_CONTRACT=${DUCKPANEL_CONTRACT:-$(./scripts/contract.sh)}
export DUCKPANEL_CONTRACT
./scripts/format-check.sh
./scripts/lint.sh
./scripts/test.sh
./scripts/audit.sh
./scripts/conformance.sh
