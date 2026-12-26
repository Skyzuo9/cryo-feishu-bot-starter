#!/usr/bin/env bash
# Install in each chamber's scripts/ directory. Supply model/proxy settings
# via its service environment. Do not source the connector's .env in a worker.
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
cd "$ROOT"
export CHAMBER_DIR="$ROOT"
export FEISHU_OUTBOX_DIR="$ROOT/messages/outbox"

MODEL="${CRYO_CODEX_MODEL:-}"
EFFORT="${CRYO_CODEX_EFFORT:-high}"
case "${CRYO_ROUTE:-internal}" in
  internal) ;;
  public)
    MODEL="${PUBLIC_CODEX_MODEL:-$MODEL}"
    EFFORT="${PUBLIC_CODEX_EFFORT:-$EFFORT}" ;;
  project)
    MODEL="${PROJECT_CODEX_MODEL:-$MODEL}"
    EFFORT="${PROJECT_CODEX_EFFORT:-$EFFORT}" ;;
  *) echo 'invalid CRYO_ROUTE' >&2; exit 2 ;;
esac

SANDBOX="${CRYO_CODEX_SANDBOX:-workspace-write}"
case "$SANDBOX" in
  workspace-write|read-only) ;;
  *) echo 'unsupported sandbox' >&2; exit 2 ;;
esac
if ! [[ "$EFFORT" =~ ^[a-z]+$ ]]; then
  echo 'invalid reasoning effort' >&2; exit 2
fi

# An unreachable proxy must not silently switch the model to a direct connection.
if [ -n "${LLM_HTTP_PROXY:-}" ] || [ -n "${LLM_HTTPS_PROXY:-}" ]; then
  if [ -n "${LLM_HTTP_PROXY:-}" ]; then
    export HTTP_PROXY="$LLM_HTTP_PROXY" http_proxy="$LLM_HTTP_PROXY"
  fi
  export HTTPS_PROXY="${LLM_HTTPS_PROXY:-${LLM_HTTP_PROXY:-}}"
  export https_proxy="$HTTPS_PROXY"
fi
export NO_PROXY="${LLM_NO_PROXY:-localhost,127.0.0.1,.feishu.cn,.feishucdn.com,.larkoffice.com}"
export no_proxy="$NO_PROXY" LARK_CLI_NO_PROXY=1

args=(exec --sandbox "$SANDBOX" --skip-git-repo-check -c "model_reasoning_effort=\"$EFFORT\"")
if [ -n "$MODEL" ]; then args+=(-m "$MODEL"); fi
for arg in "$@"; do
  case "$arg" in
    --full-auto) continue ;;
    --dangerously-*|--yolo|--sandbox*|-s*|--config*|-c*)
      echo 'refusing sandbox or config override' >&2; exit 2 ;;
    *) args+=("$arg") ;;
  esac
done
exec "${CODEX_BIN:-codex}" "${args[@]}"
