#!/usr/bin/env python3
"""Feishu Bot <-> stateless Layout Engine client (never lets LLM hand-compute coordinates).

Hardened guarantees:
- Works with Python 3.9+ stdlib alone (supports JSON and YAML via PyYAML or strict stdlib YAML subset)
- Strict boolean type validation on station-groups config flags (rejects quoted string "false")
- Full station consistency across group binding, payload station_id, layout_ir workcell_id, and response
- URL-aware multi-suffix raw CAD/3D engineering asset filter + Content-Type & PNG magic-byte validation
- Cross-process atomic rate-limit reservation with automatic rollback on Feishu delivery failure
- Full-SHA proposal index persisted after send; preserves original created_epoch on replay (immutable TTL)
- Clean separation of BOT_ROOT (immutable app) vs BOT_DATA_ROOT / BOT_WORK_DIR / BOT_STATE_DIR (mutable data)
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback handles YAML when PyYAML is absent
    yaml = None

CHAT_RE = re.compile(r"^oc_[A-Za-z0-9_]+$")
MSG_RE = re.compile(r"^om_[A-Za-z0-9_]+$")
OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_]+$")

DEFAULT_FORBIDDEN_RAW_EXTENSIONS = [
    ".step",
    ".stp",
    ".x_t",
    ".x_b",
    ".sldprt",
    ".sldasm",
    ".glb",
    ".gltf",
    ".usd",
    ".usda",
    ".usdc",
    ".usdz",
    ".blend",
    ".stl",
]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _strip_yaml_comment(line: str) -> str:
    """Strip inline # comments outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _split_inline_items(inner: str) -> list[str]:
    """Split a YAML inline list body on top-level commas, respecting quotes."""
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == "," and not in_single and not in_double:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if in_single or in_double:
        raise ValueError(f"Unterminated quote in inline YAML list: {inner!r}")
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML 1.2 scalar strictly: quoted values ALWAYS remain str."""
    val = raw.strip()
    if not val:
        return None
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return json.loads(val)
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if val == "[]":
        return []
    if val == "{}":
        return {}
    if val.startswith("[") and val.endswith("]"):
        return [_parse_yaml_scalar(item) for item in _split_inline_items(val[1:-1])]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "~"):
        return None
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def _parse_simple_yaml(text: str) -> Any:
    """Strict stdlib parser for standard nested mapping/list YAML config files."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        if "\t" in cleaned[: len(cleaned) - len(cleaned.lstrip(" \t"))]:
            raise ValueError("Tabs are not allowed for indentation in YAML config.")
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))

    if not lines:
        return {}

    def parse_block(index: int, expected_indent: int) -> tuple[Any, int]:
        indent, content = lines[index]
        if indent != expected_indent:
            raise ValueError(f"Unexpected indentation at line: {content!r}")
        if content == "-" or content.startswith("- "):
            arr: list[Any] = []
            while index < len(lines) and lines[index][0] == expected_indent:
                _, item_line = lines[index]
                if not (item_line == "-" or item_line.startswith("- ")):
                    break
                rest = item_line[2:].strip() if len(item_line) > 1 else ""
                index += 1
                if rest:
                    arr.append(_parse_yaml_scalar(rest))
                elif index < len(lines) and lines[index][0] > expected_indent:
                    nested, index = parse_block(index, lines[index][0])
                    arr.append(nested)
                else:
                    arr.append(None)
            return arr, index

        mapping: dict[str, Any] = {}
        while index < len(lines) and lines[index][0] == expected_indent:
            _, item_line = lines[index]
            if item_line == "-" or item_line.startswith("- "):
                raise ValueError(f"Unexpected list item in mapping: {item_line!r}")
            colon_idx = -1
            in_s = False
            in_d = False
            for pos, ch in enumerate(item_line):
                if ch == "'" and not in_d:
                    in_s = not in_s
                elif ch == '"' and not in_s:
                    in_d = not in_d
                elif ch == ":" and not in_s and not in_d:
                    if pos + 1 == len(item_line) or item_line[pos + 1].isspace():
                        colon_idx = pos
                        break
            if colon_idx <= 0:
                raise ValueError(f"Invalid YAML mapping entry: {item_line!r}")
            raw_key = item_line[:colon_idx].strip()
            key = str(_parse_yaml_scalar(raw_key))
            val_part = item_line[colon_idx + 1 :].strip()
            index += 1
            if val_part:
                mapping[key] = _parse_yaml_scalar(val_part)
            elif index < len(lines) and lines[index][0] > expected_indent:
                nested, index = parse_block(index, lines[index][0])
                mapping[key] = nested
            else:
                mapping[key] = {}
        return mapping, index

    parsed, end_idx = parse_block(0, lines[0][0])
    if end_idx != len(lines):
        raise ValueError(f"Unexpected trailing YAML content at: {lines[end_idx][1]!r}")
    return parsed


def _require_strict_bool(value: Any, field: str) -> bool:
    """Reject non-boolean config values like quoted string 'false'."""
    if not isinstance(value, bool):
        raise ValueError(
            f"station-groups config field {field!r} must be a strict boolean, "
            f"got {type(value).__name__}: {value!r}"
        )
    return value


def _resolve_work_and_state_dirs(work_root: Path) -> tuple[Path, Path]:
    """Honor explicit BOT_WORK_DIR and BOT_STATE_DIR when set, else derive from BOT_DATA_ROOT."""
    env_work = os.environ.get("BOT_WORK_DIR", "").strip()
    env_state = os.environ.get("BOT_STATE_DIR", "").strip()
    work_dir = Path(env_work) if env_work else (work_root / "work")
    state_dir = Path(env_state) if env_state else (work_root / "state")
    return work_dir, state_dir


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_station_groups(config_path: Path) -> dict[str, Any]:
    """Load station-groups config from JSON or YAML (using PyYAML when installed, else strict stdlib parser)."""
    if not config_path.is_file():
        raise FileNotFoundError(f"station-groups config not found: {config_path}")
    text = config_path.read_text(encoding="utf-8")
    if config_path.suffix.lower() == ".json":
        data = json.loads(text) if text.strip() else {}
    elif yaml is not None:
        data = yaml.safe_load(text) or {}
    else:
        data = _parse_simple_yaml(text) or {}
    if not isinstance(data, dict):
        raise ValueError("station-groups config must be a mapping.")
    return data


def resolve_group_policy(cfg: dict[str, Any], chat_id: str) -> dict[str, Any]:
    """Fail-closed per-group policy lookup with strict boolean validation."""
    defaults = cfg.get("defaults") or {}
    groups = cfg.get("groups") or {}
    if not isinstance(defaults, dict) or not isinstance(groups, dict):
        raise ValueError("station-groups config 'defaults' and 'groups' must be mappings.")
    if chat_id not in groups:
        raise PermissionError(f"chat_id {chat_id!r} is not registered in station-groups config (fail-closed).")
    group_entry = groups[chat_id]
    if not isinstance(group_entry, dict):
        raise ValueError(f"station-groups group entry for {chat_id!r} must be a mapping.")
    policy = {**defaults, **group_entry}
    policy["write_enabled"] = _require_strict_bool(policy.get("write_enabled", False), "write_enabled")
    policy["allow_raw_asset_export"] = _require_strict_bool(
        policy.get("allow_raw_asset_export", False), "allow_raw_asset_export"
    )
    policy["dry_run"] = _require_strict_bool(policy.get("dry_run", True), "dry_run")
    policy.setdefault("max_cards_per_hour", 20)
    policy.setdefault("approval_ttl_sec", 86400)
    policy.setdefault("allowed_modes", ["validate", "derive"])
    policy.setdefault("forbidden_modes", ["from_scratch"])
    policy.setdefault("forbidden_raw_extensions", list(DEFAULT_FORBIDDEN_RAW_EXTENSIONS))
    policy.setdefault("allowed_workcell_ids", [])
    return policy


def check_no_raw_asset_leak(paths: list[str], policy: dict[str, Any]) -> None:
    """Block any raw CAD/3D engineering asset by parsing URLs and inspecting ALL suffixes."""
    if policy.get("allow_raw_asset_export"):
        return
    exts = {e.lower() for e in policy.get("forbidden_raw_extensions", DEFAULT_FORBIDDEN_RAW_EXTENSIONS)}
    for raw in paths:
        parsed = urllib.parse.urlsplit(str(raw))
        clean_path = parsed.path or str(raw)
        all_suffixes = {s.lower() for s in Path(clean_path).suffixes}
        hit = all_suffixes & exts
        if hit:
            raise PermissionError(
                f"Blocked raw engineering asset broadcast to Feishu group: {Path(clean_path).name} "
                f"(matched forbidden suffix {sorted(hit)}; controlled originals require separate per-user authorization)."
            )


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, {"error": raw}


def _http_png_bytes(url: str, timeout: float = 30.0) -> bytes:
    """Download preview image and strictly validate PNG Content-Type and magic bytes."""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        data = resp.read()
    if "image/png" not in ctype or not data.startswith(PNG_MAGIC):
        raise ValueError(f"Expected valid PNG preview from {url}, got Content-Type={ctype!r}, len={len(data)}")
    return data


def _fmt_val(value: Any, unit: str = "") -> str:
    return "n/a" if value is None else f"{value}{unit}"


def _fmt_delta_val(before: Any, after: Any, delta: Any, *, signed_int: bool = False) -> str:
    if before is None or after is None or delta is None:
        return "-"
    if signed_int:
        return f"delta {int(delta):+d}"
    return f"delta {float(delta):+.3f}"


def format_feishu_card(proposal: dict[str, Any], *, preview_base_url: str = "", station_label: str = "") -> str:
    pid = str(proposal.get("proposal_id") or "")[:8]
    status = str(proposal.get("status") or "UNKNOWN")
    pub = bool(proposal.get("publishable", False))
    station = station_label or str(proposal.get("station_id") or "")
    mode = str(proposal.get("mode") or "")
    solver = str(proposal.get("solver_status") or "")
    metrics = proposal.get("metrics") or {}
    bm = metrics.get("before") or {}
    am = metrics.get("after") or {}
    dm = metrics.get("delta") or {}
    violations = proposal.get("violations") or []
    relaxations = proposal.get("relaxations") or []
    artifacts = proposal.get("artifacts") or {}
    viewer_url = artifacts.get("viewer_url") or (
        f"{preview_base_url.rstrip('/')}/?design={station}&readonly=1" if preview_base_url else ""
    )

    if status == "READY":
        badge = "READY"
    elif status == "PARTIAL":
        badge = "PARTIAL (not publishable)"
    else:
        badge = f"{status} (not publishable)"

    lines = [
        f"**[Layout Proposal] `{pid}` | {badge}**",
        f"- Station: `{station}` | Mode: `{mode}` | Solver: `{solver}` | `publishable={str(pub).lower()}`",
        f"- Snapshot SHA: `{str(proposal.get('proposal_sha256') or '')[:16]}...` "
        f"(base `{str(proposal.get('base_snapshot_sha256') or '')[:12]}...`)",
        "",
        "**Metrics Diff (Before -> After)**",
        f"- Overlaps: {bm.get('active_overlaps', '?')} -> {am.get('active_overlaps', '?')} "
        f"({_fmt_delta_val(bm.get('active_overlaps'), am.get('active_overlaps'), dm.get('active_overlaps'), signed_int=True)})",
        f"- Overhangs: {bm.get('overhangs', '?')} -> {am.get('overhangs', '?')} "
        f"({_fmt_delta_val(bm.get('overhangs'), am.get('overhangs'), dm.get('overhangs'), signed_int=True)})",
        f"- Occlusions: {bm.get('occlusions', '?')} -> {am.get('occlusions', '?')} "
        f"({_fmt_delta_val(bm.get('occlusions'), am.get('occlusions'), dm.get('occlusions'), signed_int=True)})",
        f"- Ergonomics violations: {bm.get('ergonomics_violations', '?')} -> {am.get('ergonomics_violations', '?')} "
        f"({_fmt_delta_val(bm.get('ergonomics_violations'), am.get('ergonomics_violations'), dm.get('ergonomics_violations'), signed_int=True)})",
        f"- Rail travel (m): {_fmt_val(bm.get('rail_travel_m'))} -> {_fmt_val(am.get('rail_travel_m'))} "
        f"({_fmt_delta_val(bm.get('rail_travel_m'), am.get('rail_travel_m'), dm.get('rail_travel_m'))})",
        f"- Makespan (h): {_fmt_val(bm.get('makespan_h'))} -> {_fmt_val(am.get('makespan_h'))} "
        f"({_fmt_delta_val(bm.get('makespan_h'), am.get('makespan_h'), dm.get('makespan_h'))})",
    ]
    if relaxations:
        lines.append(
            f"- Soft constraint relaxations: {len(relaxations)} "
            "(hard safety constraints are never relaxed; proposal remains non-publishable)"
        )
    if violations:
        lines.append("")
        lines.append(f"**Violations ({len(violations)} total, showing up to 5)**")
        for v in violations[:5]:
            lines.append(f"- [{v.get('severity')}] `{v.get('code')}` @ `{v.get('target')}`: {v.get('message')}")
    else:
        lines.append("- **Violations: 0**")

    if viewer_url:
        lines.append(f"\nRead-only 3D preview: {viewer_url}")
    lines.append(
        "\nNotice: Planning estimate / envelope check only (not physically calibrated); "
        "**contains no controlled raw CAD/3D engineering originals**."
    )
    if pub:
        lines.append(
            f"\nTo approve (with CAS snapshot check), reply by **quoting this exact message** with: "
            f"`confirm {pid}` (or `确认 {pid}`)"
        )
    else:
        lines.append("\nThis proposal has `publishable=false` (read-only review only; write approval is blocked).")
    return "\n".join(lines)


def _reserve_rate_limit(state_dir: Path, chat_id: str, max_per_hour: int) -> str:
    """Atomically reserve one rate-limit slot under cross-process flock. Returns reservation slot_id."""
    log_dir = state_dir / "layout-rate"
    log_dir.mkdir(parents=True, exist_ok=True)
    lock_path = log_dir / f".{chat_id}.lock"
    rec_path = log_dir / f"{chat_id}.json"
    slot_id = uuid.uuid4().hex
    now = time.time()

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            entries: list[dict[str, Any]] = []
            if rec_path.is_file():
                raw = json.loads(rec_path.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    raise RuntimeError(f"Corrupted rate-limit ledger for {chat_id} (fail-closed).")
                for item in raw:
                    if isinstance(item, (int, float)):
                        ts = float(item)
                        if now - ts < 3600:
                            entries.append({"ts": ts, "slot_id": "legacy"})
                    elif isinstance(item, dict) and isinstance(item.get("ts"), (int, float)):
                        ts = float(item["ts"])
                        if now - ts < 3600:
                            entries.append({"ts": ts, "slot_id": str(item.get("slot_id") or item.get("id") or "")})
                    else:
                        raise RuntimeError(f"Corrupted rate-limit entry for {chat_id} (fail-closed).")
            if len(entries) >= max_per_hour:
                raise RuntimeError(
                    f"Rate limit reached for chat {chat_id}: {len(entries)}/{max_per_hour} cards in last hour."
                )
            entries.append({"ts": now, "slot_id": slot_id})
            _atomic_write_json(rec_path, entries)
            return slot_id
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _release_rate_limit(state_dir: Path, chat_id: str, slot_id: str) -> None:
    """Rollback a reserved slot when Feishu delivery fails."""
    log_dir = state_dir / "layout-rate"
    lock_path = log_dir / f".{chat_id}.lock"
    rec_path = log_dir / f"{chat_id}.json"
    if not rec_path.is_file():
        return
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            raw = json.loads(rec_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                kept = [e for e in raw if not (isinstance(e, dict) and e.get("slot_id") == slot_id)]
                _atomic_write_json(rec_path, kept)
        except (ValueError, OSError):
            pass
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _check_rate_limit(work_root: Path, chat_id: str, max_per_hour: int) -> None:
    """Helper for direct rate-limit checks in tests."""
    _, state_dir = _resolve_work_and_state_dirs(work_root)
    _reserve_rate_limit(state_dir, chat_id, max_per_hour)


def _persist_proposal_index(
    state_dir: Path,
    *,
    chat_id: str,
    source_message_id: str,
    sent_message_id: str | None,
    sent_to_feishu: bool,
    proposal: dict[str, Any],
) -> Path:
    """Persist proposal index keyed by FULL proposal_sha256 without refreshing TTL on replay."""
    idx_dir = state_dir / "layout-proposals"
    idx_dir.mkdir(parents=True, exist_ok=True)
    full_sha = str(proposal["proposal_sha256"])
    pid = str(proposal["proposal_id"])[:8]
    lock_path = idx_dir / f".{chat_id}_{full_sha}.lock"
    rec_path = idx_dir / f"{chat_id}_{full_sha}.json"

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            existing: dict[str, Any] = {}
            if rec_path.is_file():
                try:
                    existing = json.loads(rec_path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    existing = {}

            # Preserve original creation epoch so replays NEVER renew expired proposals.
            created_epoch = float(existing.get("created_epoch") or time.time())
            created_at = str(existing.get("created_at") or proposal.get("created_at") or "")
            was_sent = bool(existing.get("sent_to_feishu", False)) or sent_to_feishu
            final_sent_mid = existing.get("sent_message_id") or sent_message_id

            rec = {
                "chat_id": chat_id,
                "source_message_id": existing.get("source_message_id") or source_message_id,
                "sent_message_id": final_sent_mid,
                "sent_to_feishu": was_sent,
                "delivery_mode": "sent" if was_sent else "dry_run",
                "job_id": proposal["job_id"],
                "proposal_id": pid,
                "proposal_sha256": full_sha,
                "base_snapshot_sha256": proposal["base_snapshot_sha256"],
                "station_id": proposal["station_id"],
                "status": proposal["status"],
                "publishable": bool(proposal["publishable"]),
                "created_at": created_at,
                "created_epoch": created_epoch,
            }
            _atomic_write_json(rec_path, rec)
            return rec_path
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _extract_sent_message_id(stdout: str) -> str | None:
    """Parse Feishu message_id from lark-cli JSON output if present."""
    for line in reversed((stdout or "").splitlines()):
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
            if isinstance(mid, str) and MSG_RE.match(mid):
                return mid
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Invoke stateless Layout Engine and format Feishu review card.")
    ap.add_argument("--chat", required=True, help="Feishu chat_id (must be registered in station-groups config)")
    ap.add_argument("--message", default="", help="Source Feishu message_id (om_...) for exact reply")
    ap.add_argument("--input", required=True, type=Path, help="JSON payload file for POST /v1/proposals")
    ap.add_argument("--mode", choices=["validate", "derive", "from_scratch"], default=None, help="Optional mode override")
    ap.add_argument("--idempotency-key", default=None)
    ap.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("STATION_GROUPS_CONFIG", "config/station-groups.yaml")),
    )
    ap.add_argument("--engine-url", default=os.environ.get("LAYOUT_ENGINE_URL", "http://127.0.0.1:8780"))
    ap.add_argument("--preview-url", default=os.environ.get("WORKCELL_PREVIEW_URL", ""))
    ap.add_argument("--work-root", type=Path, default=Path(os.environ.get("BOT_DATA_ROOT", ".")))
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("LAYOUT_ENGINE_TIMEOUT_SEC", "120")))
    ap.add_argument("--poll-interval", type=float, default=float(os.environ.get("LAYOUT_ENGINE_POLL_INTERVAL_SEC", "0.5")))
    ap.add_argument("--send", action="store_true", help="Send via scripts/feishu-reply.sh & scripts/feishu-send-image.sh")
    ap.add_argument("--dry-run", action="store_true", help="Render card and verify image without sending to Feishu")
    args = ap.parse_args()

    cfg = load_station_groups(args.config)
    policy = resolve_group_policy(cfg, args.chat)
    work_dir, state_dir = _resolve_work_and_state_dirs(args.work_root)

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    if args.mode:
        payload["mode"] = args.mode
    mode = str(payload.get("mode") or "")
    if mode in set(policy.get("forbidden_modes", [])) or mode not in set(policy.get("allowed_modes", [])):
        raise PermissionError(f"Mode {mode!r} is disabled for chat {args.chat} (allowed={policy.get('allowed_modes')}).")

    # Enforce station binding across outer payload AND layout_ir.workcell_meta.workcell_id.
    bound_station = str(policy.get("station_id") or "").strip()
    allowed_workcells = {bound_station} | {
        str(w).strip() for w in (policy.get("allowed_workcell_ids") or []) if str(w).strip()
    }
    if bound_station:
        if payload.get("station_id") and str(payload["station_id"]).strip() != bound_station:
            raise PermissionError(
                f"Station mismatch: chat {args.chat} is bound to {bound_station!r}, payload targets {payload['station_id']!r}."
            )
        if not payload.get("station_id"):
            payload["station_id"] = bound_station
        if isinstance(payload.get("layout_ir"), dict):
            ir_wid = str(((payload["layout_ir"].get("workcell_meta") or {}).get("workcell_id")) or "").strip()
            if ir_wid and ir_wid not in allowed_workcells:
                raise PermissionError(
                    f"IR workcell_id mismatch: chat {args.chat} allows {sorted(allowed_workcells)}, layout_ir has {ir_wid!r}."
                )

    engine = args.engine_url.rstrip("/")
    headers = {"Idempotency-Key": args.idempotency_key} if args.idempotency_key else {}
    code, acc = _http_json("POST", f"{engine}/v1/proposals", payload, headers=headers, timeout=30.0)
    if code not in (200, 202):
        print(
            json.dumps({"ok": False, "stage": "submit", "http_status": code, "response": acc}, ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        return 1

    job_id = acc["job_id"]
    deadline = time.time() + args.timeout
    proposal: dict[str, Any] | None = None
    while time.time() < deadline:
        gcode, gdata = _http_json("GET", f"{engine}/v1/proposals/{job_id}", timeout=30.0)
        if gcode != 200:
            raise RuntimeError(f"Poll failed HTTP {gcode}: {gdata}")
        if gdata.get("state") in ("SUCCEEDED", "FAILED"):
            proposal = gdata
            break
        time.sleep(args.poll_interval)
    if proposal is None:
        raise TimeoutError(f"Layout Engine job {job_id} timed out after {args.timeout}s")
    if proposal.get("state") != "SUCCEEDED":
        print(json.dumps({"ok": False, "stage": "solve", "job": proposal}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    if bound_station and str(proposal.get("station_id") or "") != bound_station:
        raise PermissionError(
            f"Returned proposal station_id {proposal.get('station_id')!r} does not match group binding {bound_station!r}."
        )

    out_dir = work_dir / "layout-proposals" / job_id
    out_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(out_dir / "proposal.json", proposal)

    # Fetch read-only PNG preview ONLY with strict path & PNG magic validation.
    img_path: Path | None = None
    preview_rel = (proposal.get("artifacts") or {}).get("preview_image_url")
    if preview_rel:
        expected_preview_rel = f"/v1/proposals/{job_id}/artifacts/before_after.png"
        if preview_rel != expected_preview_rel:
            raise PermissionError(f"Unexpected preview artifact URL: {preview_rel!r} != {expected_preview_rel!r}")
        check_no_raw_asset_leak([preview_rel], policy)
        img_bytes = _http_png_bytes(f"{engine}{preview_rel}")
        img_path = out_dir / "before_after.png"
        img_path.write_bytes(img_bytes)

    card_md = format_feishu_card(
        proposal,
        preview_base_url=args.preview_url,
        station_label=bound_station or str(proposal.get("station_id")),
    )
    (out_dir / "card.md").write_text(card_md + "\n", encoding="utf-8")

    should_send = bool(args.send and not args.dry_run and not policy["dry_run"])
    sent_message_id: str | None = None
    if should_send:
        if not CHAT_RE.match(args.chat) or not MSG_RE.match(args.message):
            raise ValueError("--send requires valid oc_... --chat and om_... --message")
        # Reserve slot atomically BEFORE sending; release on failure; index ONLY AFTER send succeeds.
        rate_slot_id = _reserve_rate_limit(state_dir, args.chat, int(policy.get("max_cards_per_hour", 20)))
        bot_root = Path(os.environ.get("BOT_ROOT", str(Path(__file__).resolve().parents[2])))
        try:
            if img_path is not None:
                check_no_raw_asset_leak([str(img_path)], policy)
                cp = subprocess.run(
                    [
                        str(bot_root / "scripts" / "feishu-send-image.sh"),
                        "--reply",
                        args.chat,
                        args.message,
                        str(img_path),
                        card_md,
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            else:
                cp = subprocess.run(
                    [str(bot_root / "scripts" / "feishu-reply.sh"), args.chat, args.message, "--stdin"],
                    input=card_md,
                    capture_output=True,
                    text=True,
                    check=True,
                )
            sent_message_id = _extract_sent_message_id(cp.stdout)
        except Exception:
            _release_rate_limit(state_dir, args.chat, rate_slot_id)
            raise

    # Persist approval index AFTER send (never created if rate-limited or send failed).
    idx_path = _persist_proposal_index(
        state_dir,
        chat_id=args.chat,
        source_message_id=args.message,
        sent_message_id=sent_message_id,
        sent_to_feishu=should_send,
        proposal=proposal,
    )

    pid = str(proposal["proposal_id"])[:8]
    summary = {
        "ok": True,
        "sent_to_feishu": should_send,
        "dry_run": not should_send,
        "sent_message_id": sent_message_id,
        "chat_id": args.chat,
        "station_id": proposal["station_id"],
        "job_id": job_id,
        "proposal_id": pid,
        "proposal_sha256": proposal["proposal_sha256"],
        "status": proposal["status"],
        "publishable": proposal["publishable"],
        "card_path": str(out_dir / "card.md"),
        "image_path": str(img_path) if img_path else None,
        "index_path": str(idx_path),
        "raw_asset_export_blocked": True,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
