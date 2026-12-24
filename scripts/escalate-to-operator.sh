#!/usr/bin/env bash
# Credential-less escalation bridge for an isolated public Cryochamber.
# Writes an audit ticket under state/escalations/ and queues a private operator DM
# under messages/operator_dm/ for the privileged connector to forward to OPERATOR_OPEN_ID.
#
# Usage:
#   scripts/escalate-to-operator.sh "<P0|P1|P2>" "<short title>" "<details>"
#   printf '%s\n' "$details" | scripts/escalate-to-operator.sh "P1" "Bug report"
set -euo pipefail
umask 077

SEV="${1:-P2}"
TITLE="${2:-Participant escalation}"
BODY="${3:-}"
if [ -z "$BODY" ] && [ ! -t 0 ]; then
  BODY="$(cat)"
fi
if [ -z "$BODY" ]; then
  echo "usage: scripts/escalate-to-operator.sh <P0|P1|P2> <title> [body]" >&2
  exit 2
fi

ROOT="${PUBLIC_CHAMBER_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
mkdir -p "$ROOT/state/escalations" "$ROOT/messages/operator_dm"

TS="$(date +%Y%m%d-%H%M%S)"
TICKET_ID="ESC-${TS}-$$"
TICKET_FILE="$ROOT/state/escalations/${TICKET_ID}.md"

cat > "$TICKET_FILE" <<EOF
# ${TICKET_ID} [${SEV}] ${TITLE}

- Timestamp: $(date -Iseconds)
- Source: isolated public chamber

${BODY}
EOF

DM_TMP="$ROOT/messages/operator_dm/.tmp_${TICKET_ID}.md"
DM_FINAL="$ROOT/messages/operator_dm/${TICKET_ID}.md"
cat > "$DM_TMP" <<EOF
---
from: public-chamber
ticket_id: ${TICKET_ID}
severity: ${SEV}
subject: ${TITLE}
---

[Escalation ${TICKET_ID} | ${SEV}] ${TITLE}

${BODY}
EOF
mv "$DM_TMP" "$DM_FINAL"
echo "escalated ticket=${TICKET_ID} queued_dm=$(basename "$DM_FINAL")"
