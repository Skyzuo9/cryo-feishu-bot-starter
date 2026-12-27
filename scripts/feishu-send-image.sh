#!/usr/bin/env bash
# Upload a diagnostic image (e.g., Blender 4-view QC or Isaac render) and send/reply in Feishu.
#
# Usage:
#   scripts/feishu-send-image.sh --reply <feishu_chat_id> <feishu_message_id> <image_path> [caption]
#   scripts/feishu-send-image.sh --card-reply <feishu_chat_id> <feishu_message_id> <image_path> <card_markdown>
#   scripts/feishu-send-image.sh --user <open_id> <image_path> [caption]
#   scripts/feishu-send-image.sh --chat <chat_id> <image_path> [caption]
#
# Env: LARK_CLI, LARK_CLI_PROFILE, LARK_CLI_NO_PROXY=1, DRY_RUN=1.
set -euo pipefail
umask 077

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
  --reply|--card-reply)
    CHAT_ID="${1:-}"; MSG_ID="${2:-}"; IMG_PATH="${3:-}"; CAPTION="${4:-}"
    if ! [[ "$CHAT_ID" =~ ^oc_[A-Za-z0-9]+$ ]] || ! [[ "$MSG_ID" =~ ^om_[A-Za-z0-9]+$ ]]; then
      echo "error: ${MODE} requires valid oc_... chat_id and om_... message_id" >&2
      exit 2
    fi
    if [ "$MODE" = "--card-reply" ] && [ -z "$CAPTION" ]; then
      echo "error: --card-reply requires non-empty card markdown text" >&2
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
  echo "error: image file not found" >&2
  exit 2
fi

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: feishu-send-image mode=${MODE} caption_chars=${#CAPTION}"
  exit 0
fi

LARK_CMD=("${LARK_CLI:-lark-cli}")
if [ -n "${LARK_CLI_PROFILE:-}" ]; then
  LARK_CMD+=(--profile "$LARK_CLI_PROFILE")
fi
export LARK_CLI_NO_PROXY="${LARK_CLI_NO_PROXY:-1}"

if [ "$MODE" = "--card-reply" ]; then
  # Send preview image first, then send review card directly so caller receives BOTH exact message IDs.
  img_json="$("${LARK_CMD[@]}" im +messages-reply --as bot --message-id "$MSG_ID" --image "$IMG_PATH" --format json)"
  card_json="$("${LARK_CMD[@]}" im +messages-reply --as bot --message-id "$MSG_ID" --markdown "$CAPTION" --format json)"
  python3 - "$img_json" "$card_json" <<'PY'
import json, sys

def extract_mid(raw):
    for line in reversed((raw or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            mid = data.get("message_id") if isinstance(data, dict) else None
            if isinstance(mid, str) and mid.startswith("om_"):
                return mid
    return None

img_mid = extract_mid(sys.argv[1])
card_mid = extract_mid(sys.argv[2])
print(json.dumps({
    "preview_image_message_id": img_mid,
    "review_card_message_id": card_mid,
    "message_id": card_mid,
}, ensure_ascii=False))
PY
  exit 0
fi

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
