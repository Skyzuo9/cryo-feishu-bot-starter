#!/usr/bin/env bash
# Exact-quote confirmation handler with 8-gate CAS lock.
# Usage: scripts/layout/confirm-proposal.sh --chat oc_... --sender ou_... --text "confirm <8hex>" \
#          --quoted-proposal-id <8hex> --current-base-sha <sha256>
set -euo pipefail
# shellcheck disable=SC1091
. "$(cd "$(dirname "$0")/.." && pwd)/lib/env-loader.sh"
exec python3 "$BOT_ROOT/scripts/layout/confirm-proposal.py" "$@"
