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
    return "未计算" if value is None else f"{value}{unit}"


def _fmt_delta_val(before: Any, after: Any, delta: Any, *, signed_int: bool = False) -> str:
    if before is None or after is None or delta is None:
        return "—"
    if signed_int:
        return f"{int(delta):+d}"
    return f"{float(delta):+.2f}"


def _safe_station_slug(station_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", str(station_id or "default")).strip("_")
    return slug or "default"


def assign_or_lookup_version_label(state_dir: Path, station_id: str, full_sha: str) -> str:
    """Assign a monotonic human-friendly label (V1, V2, V3...) per station, idempotent per SHA."""
    ver_dir = state_dir / "layout-versions"
    ver_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_station_slug(station_id)
    lock_path = ver_dir / f".{slug}.lock"
    rec_path = ver_dir / f"{slug}.json"
    sha_key = str(full_sha or "").lower()

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data: dict[str, Any] = {"next": 1, "by_sha": {}}
            if rec_path.is_file():
                try:
                    loaded = json.loads(rec_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("by_sha"), dict):
                        data = loaded
                except (ValueError, OSError):
                    data = {"next": 1, "by_sha": {}}
            by_sha = data["by_sha"]
            if sha_key in by_sha:
                return str(by_sha[sha_key])
            num = int(data.get("next", len(by_sha) + 1))
            label = f"V{num}"
            by_sha[sha_key] = label
            data["next"] = num + 1
            _atomic_write_json(rec_path, data)
            return label
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def translate_violation_human(v: dict[str, Any]) -> str:
    """Deterministically translate engine violation codes into plain Chinese using verified numbers only."""
    code = str(v.get("code") or "UNKNOWN")
    target = str(v.get("target") or "未知对象")
    msg = str(v.get("message") or "")
    det = v.get("details") if isinstance(v.get("details"), dict) else {}

    if code == "ACTIVE_OVERLAP":
        a, b = det.get("device_a"), det.get("device_b")
        area = det.get("overlap_area_m2")
        pair = f"`{a}` 与 `{b}`" if (a and b) else f"`{target}`"
        extra = f"（重叠面积约 {float(area):.3f} m²）" if isinstance(area, (int, float)) else ""
        return f"设备碰撞：{pair} 发生空间重叠{extra}"

    if code == "BENCH_OVERHANG":
        inst = det.get("instance_id") or target
        oh = det.get("max_overhang_m")
        if isinstance(oh, (int, float)):
            return f"超出台面：`{inst}` 悬挑出台面边缘约 {round(oh * 100, 1)} cm"
        return f"超出台面：`{inst}` 超出所在工作台边界"

    if code == "BENCH_OVERHANG_TOLERATED":
        inst = det.get("instance_id") or target
        return f"贴边告警：`{inst}` 略超单台面边界（仍在容差内，需确认接缝/固定方式）"

    if code == "RAIL_LINE_OF_SIGHT_OCCLUDED":
        inst = det.get("instance_id") or target.split(":")[-1]
        blockers = det.get("blockers") or []
        blk_str = "、".join(f"`{b}`" for b in blockers) if blockers else "前方设备"
        return f"导轨被挡：`{inst}` 与导轨之间被 {blk_str} 遮挡，机械臂无法直达"

    if code == "SERVICE_CLEARANCE_FAIL":
        inst = det.get("instance_id") or target
        req_m = det.get("required_m")
        act_m = det.get("actual_min_gap_m")
        blockers = det.get("blockers") or []
        blk_note = f"，被 {'、'.join(f'`{b}`' for b in blockers)} 挡住" if blockers else ""
        if isinstance(req_m, (int, float)) and isinstance(act_m, (int, float)):
            short_cm = max(0.0, (req_m - act_m) * 100.0)
            return (
                f"维护空间不足：`{inst}` 维护侧仅剩 {round(act_m * 100)} cm"
                f"（要求 {round(req_m * 100)} cm，差 {round(short_cm)} cm{blk_note}）"
            )
        return f"维护空间不足：`{inst}` 维护净空未达标{blk_note}"

    if code == "PERIMETER_ACCESS_FAIL":
        return f"外围检修不便：`{target}` 维护面朝向内侧或台面纵深过大"

    if code == "EXCEEDS_WORKING_RADIUS":
        inst = det.get("instance_id") or target.split(":")[-1]
        near_m = det.get("near_edge_to_rail_m")
        rad_m = det.get("working_radius_m")
        if isinstance(near_m, (int, float)) and isinstance(rad_m, (int, float)):
            return (
                f"超出工作半径：`{inst}` 距导轨 {round(near_m * 100)} cm，"
                f"超过半径 {round(rad_m * 100)} cm（需确认人工交接或延长导轨）"
            )
        return f"超出工作半径：`{inst}` 超出导轨机械臂额定可达范围"

    if code == "DEVICE_COUNT_SHORTFALL":
        return f"设备数量不足：`{target}`（{msg}）"

    if code == "MISSING_ELEVATION_Z":
        return f"缺少高度坐标：`{target}` 仅有平面 (x, y)，发布前需补齐安装高度 z"

    if code in ("HARD_SERVICE_RULE_FAIL", "HARD_RULE_DECLARED_FAIL"):
        return f"硬性安全规则未通过：`{target}`（{msg}）"

    if code == "SOFT_SERVICE_RULE_FAIL":
        return f"软性偏好规则未满足：`{target}`（{msg}）"

    if code == "REFERENCE_INTEGRITY_ERROR":
        return f"配置引用错误：{msg}"

    return f"`{target}`：{msg or code}"


def _format_change_line(ch: dict[str, Any]) -> str:
    iid = str(ch.get("instance_id") or "未知设备")
    kind = str(ch.get("kind") or "")
    if kind == "added":
        return f"- 新增 `{iid}`"
    if kind == "removed":
        return f"- 移除 `{iid}`"
    if kind == "rotated":
        dyaw = ch.get("delta_yaw_deg")
        if isinstance(dyaw, (int, float)):
            return f"- 旋转 `{iid}`：{dyaw:+.0f}°"
        return f"- 旋转 `{iid}`"
    if kind == "moved":
        dxy = ch.get("delta_xy_m")
        dist_m = ch.get("distance_m")
        parts: list[str] = []
        if isinstance(dxy, list) and len(dxy) >= 2:
            dx_cm, dy_cm = round(float(dxy[0]) * 100), round(float(dxy[1]) * 100)
            if dx_cm:
                parts.append(f"{'右' if dx_cm > 0 else '左'}移 {abs(dx_cm)} cm")
            if dy_cm:
                parts.append(f"{'上' if dy_cm > 0 else '下'}移 {abs(dy_cm)} cm")
        elif isinstance(dist_m, (int, float)):
            parts.append(f"平移 {round(dist_m * 100)} cm")
        if ch.get("rotated") and isinstance(ch.get("delta_yaw_deg"), (int, float)):
            parts.append(f"旋转 {ch['delta_yaw_deg']:+.0f}°")
        desc = "，".join(parts) if parts else "位置调整"
        return f"- 移动 `{iid}`：{desc}"
    return f"- 调整 `{iid}`"


def _first_problem_device(proposal: dict[str, Any]) -> str:
    for v in proposal.get("violations") or []:
        if not isinstance(v, dict):
            continue
        det = v.get("details") if isinstance(v.get("details"), dict) else {}
        cand = det.get("instance_id") or det.get("device_a") or ""
        if isinstance(cand, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", cand):
            return cand
    return ""


def format_feishu_card(
    proposal: dict[str, Any],
    *,
    preview_base_url: str = "",
    station_label: str = "",
    version_label: str = "",
    write_enabled: bool = False,
    dry_run: bool = True,
) -> str:
    pid = str(proposal.get("proposal_id") or "")[:8]
    vlabel = version_label or pid
    status = str(proposal.get("status") or "UNKNOWN")
    pub = bool(proposal.get("publishable", False))
    station = station_label or str(proposal.get("station_id") or "")
    mode = str(proposal.get("mode") or "")
    solver = str(proposal.get("solver_status") or "")
    cand_state = str(proposal.get("candidate_state") or "")
    metrics = proposal.get("metrics") or {}
    bm = metrics.get("before") or {}
    am = metrics.get("after") or {}
    dm = metrics.get("delta") or {}
    changes = proposal.get("changes") or []
    violations = proposal.get("violations") or []
    relaxations = proposal.get("relaxations") or []
    coverage = proposal.get("review_coverage") if isinstance(proposal.get("review_coverage"), dict) else {}
    makespan_coupled = bool(coverage.get("makespan_layout_coupled", False))
    artifacts = proposal.get("artifacts") or {}
    viewer_url = artifacts.get("viewer_url") or (
        f"{preview_base_url.rstrip('/')}/?design={station}&readonly=1" if preview_base_url else ""
    )
    focus_dev = _first_problem_device(proposal)
    if viewer_url and focus_dev and "device=" not in viewer_url:
        sep = "&" if "?" in viewer_url else "?"
        viewer_url = f"{viewer_url}{sep}device={urllib.parse.quote(focus_dev)}"

    if status == "READY" and pub:
        headline = f"🟢 **通过评审 · `{station}` 方案 {vlabel}**"
    elif status == "PARTIAL":
        headline = f"🟡 **暂不可发布 · `{station}` 方案 {vlabel}**"
    else:
        headline = f"🔴 **校核未通过 · `{station}` 方案 {vlabel}**"

    lines = [headline, ""]

    # 1. What changed (scannable in 2 seconds on mobile)
    lines.append("**本次改动**")
    if cand_state in ("NO_CANDIDATE", "INVALID_GEOMETRY"):
        lines.append("- ⚠️ 未生成有效候选布局，无法与基线对比。")
    elif changes:
        for ch in changes[:6]:
            lines.append(_format_change_line(ch))
        if len(changes) > 6:
            lines.append(f"- …等共 {len(changes)} 台设备有调整，其余设备位置不变")
    else:
        lines.append("- 仅校核当前布局，未调整设备位置。")

    # 2. Meaningful metric changes (hide noisy all-zero rows & uncoupled makespan deltas)
    metric_lines: list[str] = []
    for label, key in [
        ("设备重叠", "active_overlaps"),
        ("超出台面", "overhangs"),
        ("导轨遮挡", "occlusions"),
        ("维护违规", "ergonomics_violations"),
    ]:
        bv, av = bm.get(key), am.get(key)
        if bv not in (None, 0) or av not in (None, 0):
            metric_lines.append(f"- {label}：{bv} → {av}（{_fmt_delta_val(bv, av, dm.get(key), signed_int=True)}）")
    if bm.get("rail_travel_m") is not None or am.get("rail_travel_m") is not None:
        metric_lines.append(
            f"- 导轨行程：{_fmt_val(bm.get('rail_travel_m'), ' m')} → {_fmt_val(am.get('rail_travel_m'), ' m')}"
            f"（{_fmt_delta_val(bm.get('rail_travel_m'), am.get('rail_travel_m'), dm.get('rail_travel_m'))}）"
        )
    if am.get("makespan_h") is not None:
        if makespan_coupled:
            metric_lines.append(
                f"- 预计工时：{_fmt_val(bm.get('makespan_h'), ' h')} → {_fmt_val(am.get('makespan_h'), ' h')}"
                f"（{_fmt_delta_val(bm.get('makespan_h'), am.get('makespan_h'), dm.get('makespan_h'))}）"
            )
        else:
            metric_lines.append(f"- 预计工时：{am.get('makespan_h')} h（⚠️ 未按新布局行程重算）")
    if metric_lines:
        lines.append("")
        lines.append("**关键变化**")
        lines.extend(metric_lines)

    # 3. Plain-Chinese issues to fix
    lines.append("")
    if violations:
        lines.append(f"**需要解决 {len(violations)} 个问题**（显示前 5 项）")
        for v in violations[:5]:
            sev_icon = "🔴" if v.get("severity") == "HARD" else "🟠"
            lines.append(f"- {sev_icon} {translate_violation_human(v)}")
    else:
        lines.append("**问题排查**：✅ 0 项违规")
    if relaxations:
        lines.append(f"- ℹ️ 已标记 {len(relaxations)} 项软偏好放宽预览（硬安全规则零放宽，仍不可发布）")

    # 4. Honest check coverage + read-only 3D link
    lines.append("")
    cov_parts = ["✅ 重叠/悬挑/遮挡/净空已验"]
    if not makespan_coupled:
        cov_parts.append("⚪ 工时未随布局重算")
    cov_parts.append("⚪ 真机运动未验")
    lines.append("检查范围：" + " ｜ ".join(cov_parts))
    if viewer_url:
        tip = f"（定位 `{focus_dev}`）" if focus_dev else ""
        lines.append(f"只读 3D 预览{tip}：{viewer_url}")

    # 5. Crystal-clear master-table status & next action
    lines.append("")
    if write_enabled and not dry_run:
        lines.append("📝 正式审批模式（确认后进入待写队列，含版本冲突校验）；不含任何原始 CAD/3D 工程原件。")
    else:
        lines.append("🔒 **试运行模式：确认后仅记录审批意见，主表尚未修改**；不含任何原始 CAD/3D 工程原件。")

    if pub:
        lines.append(f"👉 如需确认，请**引用本条评审卡片**回复：`确认 {vlabel}`（也兼容 `确认 {pid}`）")
    else:
        lines.append("⛔ 当前方案暂不可发布，请先解决上述问题后再重新校核。")

    # 6. Technical audit footer tucked on one compact line
    base_short = str(proposal.get("base_snapshot_sha256") or "")[:8]
    lines.append("")
    lines.append(
        f"技术详情：方案 `{vlabel}` ｜ ID `{pid}` ｜ 基准 `{base_short}` ｜ 模式 `{mode}` ｜ 求解 `{solver}` ｜ publishable={str(pub).lower()}"
    )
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
    review_card_message_id: str | None,
    preview_image_message_id: str | None,
    sent_to_feishu: bool,
    version_label: str,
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
            final_card_mid = existing.get("review_card_message_id") or existing.get("sent_message_id") or review_card_message_id
            final_img_mid = existing.get("preview_image_message_id") or preview_image_message_id
            if was_sent and final_card_mid:
                delivery_state = "DELIVERED"
            elif was_sent:
                delivery_state = "QUEUED"
            else:
                delivery_state = "DRY_RUN"

            rec = {
                "chat_id": chat_id,
                "source_message_id": existing.get("source_message_id") or source_message_id,
                "review_card_message_id": final_card_mid,
                "preview_image_message_id": final_img_mid,
                "sent_message_id": final_card_mid,
                "sent_to_feishu": was_sent,
                "delivery_mode": "sent" if was_sent else "dry_run",
                "delivery_state": delivery_state,
                "version_label": existing.get("version_label") or version_label,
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


def _extract_delivery_receipt(stdout: str) -> tuple[str | None, str | None]:
    """Parse (review_card_message_id, preview_image_message_id) from delivery script JSON output."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            card_mid = obj.get("review_card_message_id")
            img_mid = obj.get("preview_image_message_id")
            if isinstance(card_mid, str) and MSG_RE.match(card_mid):
                valid_img = img_mid if (isinstance(img_mid, str) and MSG_RE.match(img_mid)) else None
                return card_mid, valid_img
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            mid = data.get("message_id") if isinstance(data, dict) else None
            if isinstance(mid, str) and MSG_RE.match(mid):
                return mid, None
    return None, None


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

    station_name = bound_station or str(proposal.get("station_id"))
    version_label = assign_or_lookup_version_label(state_dir, station_name, str(proposal["proposal_sha256"]))
    should_send = bool(args.send and not args.dry_run and not policy["dry_run"])

    card_md = format_feishu_card(
        proposal,
        preview_base_url=args.preview_url,
        station_label=station_name,
        version_label=version_label,
        write_enabled=bool(policy["write_enabled"]),
        dry_run=not should_send,
    )
    (out_dir / "card.md").write_text(card_md + "\n", encoding="utf-8")

    review_card_mid: str | None = None
    preview_img_mid: str | None = None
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
                        "--card-reply",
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
            review_card_mid, preview_img_mid = _extract_delivery_receipt(cp.stdout)
        except Exception:
            _release_rate_limit(state_dir, args.chat, rate_slot_id)
            raise

    # Persist approval index AFTER send (never created if rate-limited or send failed).
    idx_path = _persist_proposal_index(
        state_dir,
        chat_id=args.chat,
        source_message_id=args.message,
        review_card_message_id=review_card_mid,
        preview_image_message_id=preview_img_mid,
        sent_to_feishu=should_send,
        version_label=version_label,
        proposal=proposal,
    )

    pid = str(proposal["proposal_id"])[:8]
    summary = {
        "ok": True,
        "sent_to_feishu": should_send,
        "dry_run": not should_send,
        "delivery_state": "DELIVERED" if (should_send and review_card_mid) else ("QUEUED" if should_send else "DRY_RUN"),
        "sent_message_id": review_card_mid,
        "review_card_message_id": review_card_mid,
        "preview_image_message_id": preview_img_mid,
        "version_label": version_label,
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
