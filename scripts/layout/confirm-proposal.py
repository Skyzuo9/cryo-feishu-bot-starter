#!/usr/bin/env python3
"""Exact-quote confirmation handler with 8-gate CAS, human version labels (V1/V2/V3), and strict card-ID binding.

Verification gates:
  1. Single-line exact syntax `确认 V3` / `confirm V3` / `确认 <8-hex>` / `confirm <8-hex>`
     (rejects newlines & extra instructions) AND strict quote identity matching
  2. Fail-closed station-groups config lookup with strict boolean validation
  3. Authorized approver check (`sender_open_id in approver_open_ids`)
  4. Full-SHA index scan with prefix collision ambiguity rejection (`AMBIGUOUS_PROPOSAL_PREFIX`)
     and strict card-only `--quoted-message-id` binding (rejects quoting preview image or source request!)
  5. Current group station re-verification (invalidates stale proposals after group station rebinding)
  6. Never promotes dry-run / unsent / unconfirmed-delivery proposals into `APPROVED_PENDING_WRITER`
  7. Publishable gate (`publishable=true` & `status=READY`) + immutable TTL + CAS `base_snapshot_sha256` lock
  8. Cross-process `fcntl.flock` + atomic temp-write on approval ledger preventing concurrent races
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from proposal_cli import _resolve_work_and_state_dirs, load_station_groups, resolve_group_policy

# Single-line exact match only (no \n or extra clauses); supports both human label (V3) & 8-hex SHA.
CONFIRM_RE = re.compile(
    r"^[ \t]*(?:确认|[Cc][Oo][Nn][Ff][Ii][Rr][Mm])[ \t]+([Vv][0-9]{1,5}|[0-9a-fA-F]{8})[ \t]*[.。!！]?[ \t]*$"
)
HEX8_RE = re.compile(r"^[0-9a-fA-F]{8}$")
VLABEL_RE = re.compile(r"^[Vv][0-9]{1,5}$")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _normalize_ref(raw: str) -> tuple[str, str] | None:
    """Return ('vlabel', 'V3') or ('hex8', 'a1b2c3d4'), or None if invalid."""
    s = (raw or "").strip()
    if VLABEL_RE.match(s):
        return "vlabel", "V" + str(int(s[1:]))
    if HEX8_RE.match(s):
        return "hex8", s.lower()
    return None


def _find_matching_proposals(
    proposals_dir: Path,
    *,
    chat_id: str,
    ref_kind: str,
    ref_val: str,
    quoted_message_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """Scan full-SHA index records for `(chat_id, target)` with strict card-only quote binding.

    Returns `(record, error_code, error_message, user_message)`.
    """
    if not proposals_dir.is_dir():
        return (
            None,
            "PROPOSAL_NOT_FOUND",
            f"No persisted proposal record for {ref_val} in chat {chat_id}.",
            f"未找到方案 {ref_val} 的记录（主表未改动）。请确认方案编号是否正确，或重新运行校核。",
        )

    glob_pat = f"{chat_id}_{ref_val}*.json" if ref_kind == "hex8" else f"{chat_id}_*.json"
    matches: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    for p in sorted(proposals_dir.glob(glob_pat)):
        if p.name.startswith("."):
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if not isinstance(rec, dict):
            continue
        full_sha = str(rec.get("proposal_sha256") or "").lower()
        rec_pid = str(rec.get("proposal_id") or full_sha[:8]).lower()
        rec_vlabel = str(rec.get("version_label") or "").upper()
        if ref_kind == "hex8" and rec_pid != ref_val:
            continue
        if ref_kind == "vlabel" and rec_vlabel != ref_val:
            continue
        dedup_key = full_sha or p.name
        if dedup_key in seen_shas:
            continue
        seen_shas.add(dedup_key)
        matches.append(rec)

    if not matches:
        return (
            None,
            "PROPOSAL_NOT_FOUND",
            f"No persisted proposal record for {ref_val} in chat {chat_id}.",
            f"未找到方案 {ref_val} 的记录（主表未改动）。请确认方案编号是否正确，或重新运行校核。",
        )

    if quoted_message_id:
        qmid = quoted_message_id.strip()
        card_matches = [
            r
            for r in matches
            if qmid and qmid in {str(r.get("review_card_message_id") or ""), str(r.get("sent_message_id") or "")}
        ]
        if len(card_matches) == 1:
            return card_matches[0], None, None, None
        if card_matches:
            matches = card_matches
        else:
            if any(qmid == str(r.get("preview_image_message_id") or "") for r in matches):
                return (
                    None,
                    "QUOTED_IMAGE_NOT_CARD",
                    f"Quoted message {qmid!r} is the preview image, not the review card for {ref_val}.",
                    f"你引用的是预览图片，不是评审文字卡片（原方案不受影响）。请回到方案 {ref_val} 的评审文字卡片再回复确认。",
                )
            if any(qmid == str(r.get("source_message_id") or "") for r in matches):
                return (
                    None,
                    "QUOTED_SOURCE_NOT_CARD",
                    f"Quoted message {qmid!r} is the original request message, not the delivered review card.",
                    f"你引用的是原始提问消息，不是 Bot 发出的评审卡片（原方案不受影响）。请回到方案 {ref_val} 的评审卡片再回复确认。",
                )
            return (
                None,
                "QUOTED_MESSAGE_MISMATCH",
                f"No delivered review card for {ref_val} matches quoted message {qmid!r}.",
                f"引用消息与方案 {ref_val} 的评审卡片不匹配（主表未改动）。请回到对应的评审卡片重新回复。",
            )

    if len(matches) > 1:
        return (
            None,
            "AMBIGUOUS_PROPOSAL_PREFIX",
            f"Multiple proposals ({len(matches)}) match {ref_val!r} in chat {chat_id}; disambiguate with --quoted-message-id.",
            f"本群存在多个匹配 {ref_val} 的方案（主表未改动）。请直接精确引用目标评审卡片再回复确认。",
        )
    return matches[0], None, None, None


def process_confirmation(
    *,
    chat_id: str,
    sender_open_id: str,
    text: str,
    quoted_proposal_id: str,
    current_base_snapshot_sha256: str,
    config_path: Path,
    work_root: Path,
    quoted_message_id: str | None = None,
    now_epoch: float | None = None,
) -> tuple[int, dict[str, Any]]:
    now = now_epoch if now_epoch is not None else time.time()
    if "\n" in (text or "") or "\r" in (text or ""):
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "INVALID_CONFIRM_SYNTAX",
            "message": "Confirmation must be single-line: 确认 V3 / 确认 <8-hex> (or confirm V3 / confirm <8-hex>)",
            "user_message": "确认指令必须为单行（如 `确认 V3`），不能附带换行或其他说明（主表未改动）。请单独回复确认。",
        }
    m = CONFIRM_RE.match(text or "")
    if not m:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "INVALID_CONFIRM_SYNTAX",
            "message": "Must reply exactly: 确认 V3 / 确认 <8-hex> (or confirm V3 / confirm <8-hex>)",
            "user_message": "请引用评审卡片并单行回复 `确认 V3`（或 `确认 <8位ID>`），不要夹带额外文字（主表未改动）。",
        }
    parsed_target = _normalize_ref(m.group(1))
    parsed_quote = _normalize_ref(quoted_proposal_id or "")
    if parsed_target is None or parsed_quote is None:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "QUOTE_MISMATCH",
            "message": f"Quoted proposal {quoted_proposal_id!r} must be a valid version label (V3) or 8-hex ID.",
            "user_message": "被引用的卡片未包含有效方案编号（主表未改动）。请确认引用的是评审卡片。",
        }
    ref_kind, ref_val = parsed_target
    q_kind, q_val = parsed_quote
    if ref_kind == q_kind and ref_val != q_val:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "QUOTE_MISMATCH",
            "message": f"Quoted message proposal {quoted_proposal_id!r} does not match target {ref_val!r}.",
            "user_message": f"你回复的方案编号（{ref_val}）与所引用卡片的编号（{q_val}）不一致（主表未改动）。请核对后重发。",
        }

    try:
        cfg = load_station_groups(config_path)
        policy = resolve_group_policy(cfg, chat_id)
    except PermissionError as exc:
        return 3, {
            "ok": False,
            "state": "REJECTED",
            "code": "GROUP_NOT_ALLOWED",
            "message": str(exc),
            "user_message": "当前群未在工站授权清单中，已拦截（主表未改动）。请联系运维配置群权限。",
        }
    except ValueError as exc:
        return 3, {
            "ok": False,
            "state": "REJECTED",
            "code": "INVALID_GROUP_CONFIG",
            "message": str(exc),
            "user_message": "工站群配置存在格式错误，已安全拦截（主表未改动）。请联系运维检查配置文件。",
        }

    approvers = set(policy.get("approver_open_ids") or [])
    if sender_open_id not in approvers:
        return 3, {
            "ok": False,
            "state": "REJECTED",
            "code": "APPROVER_UNAUTHORIZED",
            "message": f"Sender {sender_open_id} is not an authorized approver for chat {chat_id}.",
            "user_message": "你可以查看和提出修改建议，但当前方案需要本群主理人确认（原方案与主表均未受影响）。",
        }

    _, state_dir = _resolve_work_and_state_dirs(work_root)
    rec, err_code, err_msg, err_user = _find_matching_proposals(
        state_dir / "layout-proposals",
        chat_id=chat_id,
        ref_kind=ref_kind,
        ref_val=ref_val,
        quoted_message_id=quoted_message_id,
    )
    if rec is None:
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": err_code,
            "message": err_msg,
            "user_message": err_user,
        }

    pid = str(rec.get("proposal_id") or str(rec.get("proposal_sha256") or "")[:8]).lower()
    vlabel = str(rec.get("version_label") or pid)
    display_name = f"{vlabel}（{pid}）" if vlabel != pid else pid

    # Cross-format quote check (e.g. text says `确认 V3` while quoted card carries 8-hex ID, or vice versa)
    if q_kind == "hex8" and q_val != pid:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "QUOTE_MISMATCH",
            "message": f"Quoted card ID {q_val!r} does not match resolved proposal {pid!r} ({vlabel}).",
            "user_message": f"你引用的卡片并非方案 {vlabel}（主表未改动）。请回到方案 {vlabel} 的评审卡片重新回复。",
        }
    if q_kind == "vlabel" and q_val != str(rec.get("version_label") or "").upper():
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "QUOTE_MISMATCH",
            "message": f"Quoted card label {q_val!r} does not match resolved proposal label {vlabel!r}.",
            "user_message": f"你引用的卡片并非方案 {display_name}（主表未改动）。请核对卡片后重发。",
        }

    # Verify proposal station still matches current group binding (invalidate after group rebind).
    bound_station = str(policy.get("station_id") or "").strip()
    if bound_station and str(rec.get("station_id") or "").strip() != bound_station:
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "STATION_REBOUND",
            "message": f"Proposal station {rec.get('station_id')!r} no longer matches current group binding {bound_station!r}.",
            "user_message": f"本群绑定的工站已变更为 `{bound_station}`，旧方案 {display_name} 已失效（主表未改动）。请重新校核。",
        }

    # Dry-run / unsent / unconfirmed-delivery cards MUST NEVER enter live APPROVED_PENDING_WRITER write queue.
    write_enabled = bool(policy["write_enabled"])
    delivery_state = str(rec.get("delivery_state") or "")
    if write_enabled and (
        rec.get("delivery_mode") == "dry_run"
        or rec.get("sent_to_feishu") is False
        or delivery_state in ("DRY_RUN", "QUEUED")
    ):
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "UNSENT_OR_DRYRUN_PROPOSAL",
            "message": f"Proposal {pid} was generated in dry-run/unconfirmed mode (delivery_state={delivery_state!r}) and cannot enter write queue.",
            "user_message": f"方案 {display_name} 尚未正式投递评审卡片（或为演练记录），不能直接写入主表。请重新生成并发送评审卡片。",
        }

    if not rec.get("publishable", False) or rec.get("status") != "READY":
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "NOT_PUBLISHABLE",
            "message": f"Proposal {pid} has status={rec.get('status')} publishable={rec.get('publishable')}; cannot confirm.",
            "user_message": f"方案 {display_name} 当前仍有未解决的校核问题，不可确认发布（主表未改动）。请先微调布局后重跑校核。",
        }

    ttl = float(policy.get("approval_ttl_sec", 86400))
    age = now - float(rec.get("created_epoch", 0))
    if age > ttl:
        return 4, {
            "ok": False,
            "state": "EXPIRED",
            "code": "PROPOSAL_EXPIRED",
            "message": f"Proposal {pid} expired (age={int(age)}s > ttl={int(ttl)}s).",
            "user_message": f"方案 {display_name} 已超过审批有效期（主表未改动）。请重新校核生成新卡片。",
        }

    # CAS optimistic lock against latest master-table snapshot.
    expected_base = str(rec.get("base_snapshot_sha256") or "")
    if not current_base_snapshot_sha256 or current_base_snapshot_sha256 != expected_base:
        return 5, {
            "ok": False,
            "state": "CONFLICT",
            "code": "CAS_BASE_MISMATCH",
            "message": "Master record changed since proposal was generated; please re-run proposal.",
            "user_message": f"你查看方案 {display_name} 期间，工站基础数据已被修改，当前方案已过期（主表未改动）。请基于最新版重新校核。",
            "expected_base_sha256": expected_base,
            "actual_base_sha256": current_base_snapshot_sha256,
        }

    # Cross-process atomic lock on approval ledger (prevents concurrent double-approval race).
    approvals_dir = state_dir / "layout-approvals"
    approvals_dir.mkdir(parents=True, exist_ok=True)
    full_sha = str(rec["proposal_sha256"])
    lock_path = approvals_dir / f".{chat_id}_{full_sha}.lock"
    ledger_path = approvals_dir / f"{chat_id}_{full_sha}.json"

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if ledger_path.is_file():
                existing = json.loads(ledger_path.read_text(encoding="utf-8"))
                st = existing["state"]
                umsg = (
                    f"方案 {display_name} 此前已确认过（幂等忽略重复点击，状态 `{st}`"
                    + ("；🔒 试运行模式，主表尚未修改" if st == "DRY_RUN_APPROVED" else "")
                    + "）。"
                )
                return 0, {
                    "ok": True,
                    "state": st,
                    "idempotent_replay": True,
                    "user_message": umsg,
                    "record": existing,
                }

            final_state = "APPROVED_PENDING_WRITER" if write_enabled else "DRY_RUN_APPROVED"
            approval_record = {
                "state": final_state,
                "chat_id": chat_id,
                "station_id": rec["station_id"],
                "version_label": vlabel,
                "proposal_id": pid,
                "proposal_sha256": full_sha,
                "base_snapshot_sha256": expected_base,
                "review_card_message_id": rec.get("review_card_message_id") or rec.get("sent_message_id"),
                "sent_message_id": rec.get("review_card_message_id") or rec.get("sent_message_id"),
                "approver_open_id": sender_open_id,
                "write_enabled": write_enabled,
                "writable_fields_whitelist": policy.get("writable_fields_whitelist", []),
                "approved_at_epoch": now,
            }
            _atomic_write_json(ledger_path, approval_record)
            if final_state == "DRY_RUN_APPROVED":
                user_msg = f"✅ 已记录你对方案 {display_name} 的确认意见。🔒 **当前为试运行模式，主表尚未修改。**"
            else:
                user_msg = f"✅ 方案 {display_name} 已通过全部校核与版本锁定，已进入待写入主表队列。"
            return 0, {
                "ok": True,
                "state": final_state,
                "idempotent_replay": False,
                "user_message": user_msg,
                "record": approval_record,
            }
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Validate exact-quote confirmation (`确认 V3` / `confirm V3` / `确认 <8hex>`) with CAS lock."
    )
    ap.add_argument("--chat", required=True)
    ap.add_argument("--sender", required=True)
    ap.add_argument("--text", required=True)
    ap.add_argument("--quoted-proposal-id", required=True)
    ap.add_argument("--quoted-message-id", default=None)
    ap.add_argument("--current-base-sha", required=True)
    ap.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("STATION_GROUPS_CONFIG", "config/station-groups.yaml")),
    )
    ap.add_argument("--work-root", type=Path, default=Path(os.environ.get("BOT_DATA_ROOT", ".")))
    args = ap.parse_args()

    rc, result = process_confirmation(
        chat_id=args.chat,
        sender_open_id=args.sender,
        text=args.text,
        quoted_proposal_id=args.quoted_proposal_id,
        quoted_message_id=args.quoted_message_id,
        current_base_snapshot_sha256=args.current_base_sha,
        config_path=args.config,
        work_root=args.work_root,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
