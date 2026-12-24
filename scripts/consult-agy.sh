#!/usr/bin/env bash
# Bounded collaboration bridge allowing a primary Codex chamber to consult
# Antigravity CLI (`agy`) for architecture design, multimodal vision QC,
# independent code/result review, or structured multi-round debate.
#
# Safety guarantees:
#   1. Single-writer by default (`agy -p --mode plan`, read-only analysis).
#   2. Bounded rounds (`--round` must be <= `--max-rounds`, default 3).
#   3. Full audit trail appended to `work/<task-id>/COLLAB.md`.
#
# Usage:
#   printf '%s\n' "Review this diff and check edge cases..." | scripts/consult-agy.sh \
#     --task-id fix-auth-01 --mode review --round 1 --stdin
#
# Env: AGY_BIN, AGY_EFFORT (default medium), AGY_MODE (default plan),
#      AGY_MODEL, AGY_TIMEOUT (default 180s), LLM_HTTP_PROXY, DRY_RUN=1.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

TASK_ID=""
MODE="design"
ROUND=1
MAX_ROUNDS=3
EFFORT="${AGY_EFFORT:-medium}"
AGY_EXEC_MODE="${AGY_MODE:-plan}"
MODEL="${AGY_MODEL:-}"
CONV_ID=""
TIMEOUT="${AGY_TIMEOUT:-180s}"
USE_STDIN=0
PROMPT=""
ADD_DIRS=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --task-id) TASK_ID="${2:-}"; shift 2 ;;
    --mode) MODE="${2:-design}"; shift 2 ;;
    --round) ROUND="${2:-1}"; shift 2 ;;
    --max-rounds) MAX_ROUNDS="${2:-3}"; shift 2 ;;
    --effort) EFFORT="${2:-medium}"; shift 2 ;;
    --exec-mode) AGY_EXEC_MODE="${2:-plan}"; shift 2 ;;
    --model) MODEL="${2:-}"; shift 2 ;;
    --conversation) CONV_ID="${2:-}"; shift 2 ;;
    --add-dir) ADD_DIRS+=("${2:-}"); shift 2 ;;
    --timeout) TIMEOUT="${2:-180s}"; shift 2 ;;
    --stdin) USE_STDIN=1; shift ;;
    *) echo "error: unknown arg $1" >&2; exit 2 ;;
  esac
done

if [ "$USE_STDIN" = "1" ]; then
  if [ -t 0 ]; then
    echo "error: --stdin requires piped or heredoc input" >&2
    exit 2
  fi
  PROMPT="$(cat)"
elif [ ! -t 0 ]; then
  PROMPT="$(cat)"
fi

if [ -z "$TASK_ID" ] || [ -z "$PROMPT" ]; then
  echo "usage: printf '%s\n' \"prompt\" | scripts/consult-agy.sh --task-id <id> [--mode design|review|vision|debate] [--round 1] [--max-rounds 3] --stdin" >&2
  exit 2
fi

if ! [[ "$TASK_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "error: --task-id must start with a letter or number and contain only letters, digits, dots, underscores or hyphens" >&2
  exit 2
fi

case "$MODE" in
  design|review|vision|debate) ;;
  *) echo "error: --mode must be design, review, vision, or debate" >&2; exit 2 ;;
esac

if ! [[ "$ROUND" =~ ^[0-9]+$ ]] || ! [[ "$MAX_ROUNDS" =~ ^[0-9]+$ ]] || [ "$ROUND" -lt 1 ]; then
  echo "error: --round and --max-rounds must be positive integers" >&2
  exit 2
fi

if [ "$ROUND" -gt "$MAX_ROUNDS" ]; then
  echo "error: round ${ROUND} exceeds max_rounds ${MAX_ROUNDS}; stop debating and escalate or finalize." >&2
  exit 3
fi

case "$MODE" in
  design)
    ROLE_HEADER="Role: Architecture & Design Advisor (read-only). Evaluate trade-offs, identify hidden risks, and propose a crisp implementation plan. Do not edit files."
    ;;
  review)
    ROLE_HEADER="Role: Independent Code & Evidence Reviewer (read-only). Audit the provided diff, test output, or claims. End with an explicit verdict: APPROVE or CHANGES_REQUESTED, plus concrete blockers if any."
    ;;
  vision)
    ROLE_HEADER="Role: Multimodal Visual QC Inspector (read-only). Inspect the referenced images/renders/screenshots for defects, alignment issues, or UI bugs and report concrete findings."
    ;;
  debate)
    ROLE_HEADER="Role: Constructive Technical Debater (read-only, Round ${ROUND}/${MAX_ROUNDS}). Challenge weak assumptions directly, acknowledge valid points, and converge toward a single actionable decision."
    ;;
esac

COLLAB_DIR="$ROOT/work/$TASK_ID"
COLLAB_FILE="$COLLAB_DIR/COLLAB.md"

FULL_PROMPT="[Codex <-> Antigravity Collaboration | task=${TASK_ID} | mode=${MODE} | round=${ROUND}/${MAX_ROUNDS}]
${ROLE_HEADER}

${PROMPT}"

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: consult-agy task=${TASK_ID} mode=${MODE} round=${ROUND}/${MAX_ROUNDS} exec_mode=${AGY_EXEC_MODE} effort=${EFFORT} prompt_chars=${#PROMPT}"
  exit 0
fi

# Resolve agy binary (check explicit override, PATH, and standard ~/.local/bin/agy)
AGY="${AGY_BIN:-}"
if [ -z "$AGY" ]; then
  if command -v agy >/dev/null 2>&1; then
    AGY="$(command -v agy)"
  elif [ -x "${HOME:-/root}/.local/bin/agy" ]; then
    AGY="${HOME:-/root}/.local/bin/agy"
  else
    echo "error: agy CLI not found. Install via: curl -fsSL https://antigravity.google/cli/install.sh | bash" >&2
    exit 127
  fi
fi

# Split proxy routing: allow LLM proxy while keeping local/Feishu direct.
if [ -n "${AGY_HTTP_PROXY:-${LLM_HTTP_PROXY:-}}" ]; then
  PROXY_VAL="${AGY_HTTP_PROXY:-$LLM_HTTP_PROXY}"
  export HTTP_PROXY="$PROXY_VAL"
  export HTTPS_PROXY="${AGY_HTTPS_PROXY:-${LLM_HTTPS_PROXY:-$PROXY_VAL}}"
fi

CMD=("$AGY" --mode "$AGY_EXEC_MODE" --effort "$EFFORT" --print-timeout "$TIMEOUT")
if [ -n "$MODEL" ]; then
  CMD+=(--model "$MODEL")
fi
if [ -n "$CONV_ID" ]; then
  CMD+=(-r "$CONV_ID")
fi
if [ "${#ADD_DIRS[@]}" -gt 0 ]; then
  for d in "${ADD_DIRS[@]}"; do
    if [ -n "$d" ]; then
      CMD+=(--add-dir "$d")
    fi
  done
fi
CMD+=(-p "$FULL_PROMPT")

mkdir -p "$COLLAB_DIR"
if [ ! -f "$COLLAB_FILE" ]; then
  cat > "$COLLAB_FILE" <<EOF
# Collaboration Log: ${TASK_ID}

- Primary Executor: Codex chamber
- Collaborator: Antigravity CLI (\`agy\`)
- Max Rounds: ${MAX_ROUNDS}
EOF
fi

RESPONSE="$("${CMD[@]}")"
TS="$(date -Iseconds)"

{
  echo
  echo "## Round ${ROUND}/${MAX_ROUNDS} — ${MODE} (${TS})"
  echo
  echo "### Prompt (from Codex)"
  echo
  printf '%s\n' "$PROMPT"
  echo
  echo "### Response (from Antigravity)"
  echo
  printf '%s\n' "$RESPONSE"
} >> "$COLLAB_FILE"

printf '%s\n' "$RESPONSE"
