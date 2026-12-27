#!/usr/bin/env bash
# Launch a tracked background worker that validates RESULT.md freshness on exit
# and immediately queues an exact-ID Feishu notification (no waiting for 20-min wake).
# Usage: scripts/run-worker.sh --task-id <id> --chat <oc_...> --message <om_...> [--title "..."] -- <cmd...>
set -euo pipefail
# shellcheck disable=SC1091
. "$(cd "$(dirname "$0")" && pwd)/lib/env-loader.sh"
exec python3 "$BOT_ROOT/scripts/worker-complete.py" "$@"
