#!/usr/bin/env bash
# Record a field-tested lesson learned into a local markdown knowledge log
# (tagged status=candidate for operator review) and optionally notify the operator.
#
# Usage:
#   printf '%s\n' "Root cause and verified fix" | scripts/record-lesson.sh \
#     --category ops|routing|tooling \
#     --title "Short lesson title" \
#     [--source "field-feedback"] [--notify-operator] --stdin
#
# Env: LESSONS_FILE_OVERRIDE, OPERATOR_OPEN_ID, DRY_RUN=1.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

CATEGORY="general"
TITLE=""
SOURCE="field-feedback"
NOTIFY=0
USE_STDIN=0
BODY=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --category) CATEGORY="${2:-general}"; shift 2 ;;
    --title) TITLE="${2:-}"; shift 2 ;;
    --source) SOURCE="${2:-field-feedback}"; shift 2 ;;
    --notify-operator) NOTIFY=1; shift ;;
    --stdin) USE_STDIN=1; shift ;;
    *) echo "error: unknown arg $1" >&2; exit 2 ;;
  esac
done

if [ "$USE_STDIN" = "1" ]; then
  if [ -t 0 ]; then
    echo "error: --stdin requires piped or heredoc input" >&2
    exit 2
  fi
  BODY="$(cat)"
elif [ ! -t 0 ]; then
  BODY="$(cat)"
fi

if [ -z "$TITLE" ] || [ -z "$BODY" ]; then
  echo "usage: printf '%s\n' \"detail\" | scripts/record-lesson.sh --category <cat> --title <title> [--source <src>] [--notify-operator] --stdin" >&2
  exit 2
fi

LESSONS_FILE="${LESSONS_FILE_OVERRIDE:-$ROOT/docs/lessons-learned.md}"
DATE_STR="$(date +%Y-%m-%d)"
LESSON_ID="LESSON-$(date +%Y%m%d-%H%M%S)"

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: record-lesson id=${LESSON_ID} category=${CATEGORY} file=$(basename "$LESSONS_FILE")"
  exit 0
fi

mkdir -p "$(dirname "$LESSONS_FILE")"
if [ ! -f "$LESSONS_FILE" ]; then
  printf '# Lessons Learned\n\nField-tested lessons recorded by the bot (new entries start as `candidate` until operator review).\n' > "$LESSONS_FILE"
fi

{
  echo
  echo "## ${DATE_STR} | ${LESSON_ID} (candidate)"
  echo
  echo "- **[candidate][${CATEGORY}][${SOURCE}] ${TITLE}**: ${BODY}"
} >> "$LESSONS_FILE"

if [ "$NOTIFY" = "1" ] && [ -n "${OPERATOR_OPEN_ID:-}" ] && [[ "$OPERATOR_OPEN_ID" != *REPLACE_WITH* ]]; then
  printf '%s\n' "**[New Lesson Candidate]** \`${LESSON_ID}\` (${CATEGORY} / ${SOURCE})
- **Title**: ${TITLE}
- **Details**: ${BODY}
- Recorded in \`$(basename "$LESSONS_FILE")\` as \`candidate\`; review to promote to \`verified\`." \
    | "$ROOT/scripts/proactive-post.sh" --user "$OPERATOR_OPEN_ID" --stdin
fi

echo "recorded lesson=${LESSON_ID} file=$(basename "$LESSONS_FILE")"
