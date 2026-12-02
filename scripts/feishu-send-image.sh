#!/usr/bin/env bash
# Upload a diagnostic image (e.g., Blender 4-view QC or Isaac render) and send/reply in Feishu.
#
# Usage:
#   scripts/feishu-send-image.sh --reply <feishu_chat_id> <feishu_message_id> <image_path> [caption]
#   scripts/feishu-send-image.sh --user <open_id> <image_path> [caption]
#   scripts/feishu-send-image.sh --chat <chat_id> <image_path> [caption]
#
# Env: LARK_CLI, LARK_CLI_PROFILE, LARK_CLI_NO_PROXY=1, DRY_RUN=1.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

MODE="${1:-}"
shift || true

CHAT_ID=""
MSG_ID=""
USER_ID=""
IMG_PATH=""
CAPTION=""

case "$MODE" in
  --reply)
    CHAT_ID="${1:-}"; MSG_ID="${2:-}"; IMG_PATH="${3:-}"; CAPTION="${4:-}"
    if ! [[ "$CHAT_ID" =~ ^oc_[A-Za-z0-9]+$ ]] || ! [[ "$MSG_ID" =~ ^om_[A-Za-z0-9]+$ ]]; then
      echo "error: --reply requires valid oc_... chat_id and om_... message_id" >&2
      exit 2
    fi
    ;;
  --user)
    USER_ID="${1:-}"; IMG_PATH="${2:-}"; CAPTION="${3:-}"
    if ! [[ "$USER_ID" =~ ^ou_[A-Za-z0-9]+$ ]]; then
      echo "error: --user requires valid ou_... open_id" >&2
      exit 2
    fi
    ;;
  --chat)
    CHAT_ID="${1:-}"; IMG_PATH="${2:-}"; CAPTION="${3:-}"
    if ! [[ "$CHAT_ID" =~ ^oc_[A-Za-z0-9]+$ ]]; then
      echo "error: --chat requires valid oc_... chat_id" >&2
      exit 2
    fi
    ;;
  *)
    echo "usage: scripts/feishu-send-image.sh --reply <chat_id> <msg_id> <img_path> [caption] | --user <open_id> <img_path> [caption] | --chat <chat_id> <img_path> [caption]" >&2
    exit 2
    ;;
esac

if [ -z "$IMG_PATH" ] || [ ! -f "$IMG_PATH" ]; then
  echo "error: image file not found: ${IMG_PATH:-<empty>}" >&2
  exit 2
fi

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: feishu-send-image mode=${MODE} file=$(basename "$IMG_PATH") caption_chars=${#CAPTION}"
  exit 0
fi

LARK_CMD=("${LARK_CLI:-lark-cli}")
if [ -n "${LARK_CLI_PROFILE:-}" ]; then
  LARK_CMD+=(--profile "$LARK_CLI_PROFILE")
fi
export LARK_CLI_NO_PROXY="${LARK_CLI_NO_PROXY:-1}"

if [ -n "$CAPTION" ]; then
  if [ "$MODE" = "--reply" ]; then
    printf '%s\n' "$CAPTION" | "$ROOT/scripts/feishu-reply.sh" "$CHAT_ID" "$MSG_ID" --stdin >/dev/null
  elif [ "$MODE" = "--user" ]; then
    printf '%s\n' "$CAPTION" | "$ROOT/scripts/proactive-post.sh" --user "$USER_ID" --stdin >/dev/null
  else
    printf '%s\n' "$CAPTION" | "$ROOT/scripts/proactive-post.sh" --chat "$CHAT_ID" --stdin >/dev/null
  fi
fi

if [ "$MODE" = "--reply" ]; then
  exec "${LARK_CMD[@]}" im +messages-reply --as bot --message-id "$MSG_ID" --image "$IMG_PATH" --format json
elif [ "$MODE" = "--user" ]; then
  exec "${LARK_CMD[@]}" im +messages-send --as bot --user-id "$USER_ID" --image "$IMG_PATH" --format json
else
  exec "${LARK_CMD[@]}" im +messages-send --as bot --chat-id "$CHAT_ID" --image "$IMG_PATH" --format json
fi
