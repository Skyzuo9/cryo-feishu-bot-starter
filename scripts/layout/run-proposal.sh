#!/usr/bin/env bash
# Stateless Layout Engine wrapper — delegates geometry/layout computation off the LLM.
# Usage: scripts/layout/run-proposal.sh --chat oc_... --input payload.json [--message om_...] [--dry-run|--send]
set -euo pipefail
# shellcheck disable=SC1091
. "$(cd "$(dirname "$0")/.." && pwd)/lib/env-loader.sh"
exec python3 "$BOT_ROOT/scripts/layout/proposal_cli.py" "$@"
