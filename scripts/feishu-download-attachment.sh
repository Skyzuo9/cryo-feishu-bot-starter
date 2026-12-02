#!/usr/bin/env bash
# Download a Feishu message attachment (file or image) directly via lark-cli
# bypassing local proxies, and compute SHA-256 (with optional candidate comparison).
#
# Usage:
#   scripts/feishu-download-attachment.sh \
#     --message-id om_xxx --file-key file_xxx [--type file|image] \
#     [--output work/attachments/out.bin] [--compare /path/to/local_candidate]
#
# Env: LARK_CLI, LARK_CLI_PROFILE, DRY_RUN=1.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

MSG_ID=""
FILE_KEY=""
RES_TYPE="file"
OUT_PATH=""
COMPARE_PATH=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --message-id) MSG_ID="${2:-}"; shift 2 ;;
    --file-key) FILE_KEY="${2:-}"; shift 2 ;;
    --type) RES_TYPE="${2:-file}"; shift 2 ;;
    --output) OUT_PATH="${2:-}"; shift 2 ;;
    --compare) COMPARE_PATH="${2:-}"; shift 2 ;;
    *) echo "error: unknown arg $1" >&2; exit 2 ;;
  esac
done

if ! [[ "$MSG_ID" =~ ^om_[A-Za-z0-9]+$ ]]; then
  echo "error: --message-id must match om_..." >&2
  exit 2
fi
if [ -z "$FILE_KEY" ]; then
  echo "error: --file-key is required (e.g. file_... or img_...)" >&2
  exit 2
fi
case "$RES_TYPE" in
  file|image) ;;
  *) echo "error: --type must be 'file' or 'image'" >&2; exit 2 ;;
esac

cd "$ROOT"
mkdir -p "$ROOT/work/attachments"
if [ -z "$OUT_PATH" ]; then
  OUT_PATH="work/attachments/${FILE_KEY}"
fi

if [ "${DRY_RUN:-0}" = "1" ]; then
  echo "dry-run: feishu-download-attachment msg=${MSG_ID:0:8}... type=${RES_TYPE} output=${OUT_PATH} proxy=bypassed"
  exit 0
fi

# Strictly bypass local proxies so Feishu API & CDN connect directly.
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
export LARK_CLI_NO_PROXY=1

LARK_CMD=("${LARK_CLI:-lark-cli}")
if [ -n "${LARK_CLI_PROFILE:-}" ]; then
  LARK_CMD+=(--profile "$LARK_CLI_PROFILE")
fi

DL_JSON="$("${LARK_CMD[@]}" im +messages-resources-download \
  --as bot \
  --message-id "$MSG_ID" \
  --file-key "$FILE_KEY" \
  --type "$RES_TYPE" \
  --output "$OUT_PATH" \
  --format json)"

python3 - "$OUT_PATH" "$COMPARE_PATH" "$DL_JSON" <<'PY'
import hashlib, json, os, sys

out_path, compare_path, dl_raw = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    dl_meta = json.loads(dl_raw)
except ValueError:
    dl_meta = {"raw": dl_raw[:300]}

# lark-cli may infer extension when output has none; check exact path or returned saved path.
actual = out_path
if isinstance(dl_meta, dict):
    for k in ("path", "file_path", "output", "saved_path"):
        cand = dl_meta.get(k) or (dl_meta.get("data") or {}).get(k) if isinstance(dl_meta.get("data"), dict) else dl_meta.get(k)
        if cand and os.path.isfile(cand):
            actual = cand
            break

if not os.path.isfile(actual):
    print(json.dumps({"ok": False, "error": "Downloaded file not found", "expected": out_path, "lark_response": dl_meta}, ensure_ascii=False, indent=2))
    sys.exit(1)

def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

dl_sha = sha256_file(actual)
res = {
    "schema": "feishu-attachment-download/v1",
    "ok": True,
    "saved_path": actual,
    "size_bytes": os.path.getsize(actual),
    "sha256": dl_sha,
}
if compare_path:
    if os.path.isfile(compare_path):
        cand_sha = sha256_file(compare_path)
        res["compare_path"] = compare_path
        res["compare_sha256"] = cand_sha
        res["sha256_match"] = (dl_sha == cand_sha)
    else:
        res["compare_error"] = f"Compare candidate not found: {compare_path}"

print(json.dumps(res, ensure_ascii=False, indent=2))
PY
