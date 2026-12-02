#!/usr/bin/env bash
# Generic Cryochamber Codex CLI wrapper with:
# - Configurable model tier & reasoning effort (e.g. primary fast/balanced model vs escalated strong model)
# - Split proxy routing: optional HTTP/HTTPS proxy for LLM API while bypassing proxy for Feishu/Lark API
# - Safe argument forwarding (strips --full-auto when running under an OS/systemd sandbox)
#
# Usage in cryo.toml:
#   agent = "REPLACE_WITH_ABSOLUTE_CHAMBER_PATH/scripts/codex-cryo-wrapper.sh"
#
# Optional .env overrides:
#   CRYO_CODEX_MODEL=gpt-5.4                # primary model (or escalated tier)
#   CRYO_CODEX_EFFORT=high                  # low | medium | high | xhigh
#   CRYO_CODEX_SANDBOX=workspace-write      # read-only | workspace-write | danger-full-access
#   LLM_HTTP_PROXY=http://127.0.0.1:7897    # optional proxy for LLM API only
#   LLM_NO_PROXY=localhost,127.0.0.1,.feishu.cn,.feishucdn.com,.larkoffice.com
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

# Split proxy routing: LLM API may use a local proxy, while Feishu/Lark stays direct.
if [ -n "${LLM_HTTP_PROXY:-}" ]; then
  export HTTP_PROXY="$LLM_HTTP_PROXY"
  export HTTPS_PROXY="${LLM_HTTPS_PROXY:-$LLM_HTTP_PROXY}"
fi
export NO_PROXY="${LLM_NO_PROXY:-localhost,127.0.0.1,.feishu.cn,.feishucdn.com,.larkoffice.com}"
export LARK_CLI_NO_PROXY="${LARK_CLI_NO_PROXY:-1}"

CODEX_BIN="${CODEX_BIN:-codex}"
MODEL="${CRYO_CODEX_MODEL:-gpt-5.4}"
EFFORT="${CRYO_CODEX_EFFORT:-high}"
SANDBOX="${CRYO_CODEX_SANDBOX:-workspace-write}"

ARGS=()
for arg in "$@"; do
  if [ "$arg" = "--full-auto" ]; then
    continue
  fi
  ARGS+=("$arg")
done

if [ "$SANDBOX" = "danger-full-access" ]; then
  # Only use when the process is already confined by an outer systemd/container mount namespace.
  exec "$CODEX_BIN" exec \
    -m "$MODEL" \
    -c "model_reasoning_effort=\"${EFFORT}\"" \
    --dangerously-bypass-approvals-and-sandbox \
    --skip-git-repo-check \
    "${ARGS[@]}"
else
  exec "$CODEX_BIN" exec \
    -m "$MODEL" \
    -c "model_reasoning_effort=\"${EFFORT}\"" \
    --sandbox "$SANDBOX" \
    --skip-git-repo-check \
    "${ARGS[@]}"
fi
