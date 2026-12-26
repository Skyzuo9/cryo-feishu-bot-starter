#!/usr/bin/env python3
"""Exact-quote confirmation handler with 8-gate CAS & cross-process lock protection.

Verification gates:
  1. Single-line exact syntax `confirm <8-hex>` or `确认 <8-hex>` (rejects newlines & trailing text)
     AND strict 8-hex quoted_proposal_id equality
  2. Fail-closed station-groups config lookup with strict boolean validation
  3. Authorized approver check (`sender_open_id in approver_open_ids`)
  4. Full-SHA index scan with prefix collision ambiguity rejection (`AMBIGUOUS_PROPOSAL_PREFIX`)
     and optional `--quoted-message-id` binding
  5. Current group station re-verification (invalidates stale proposals after group station rebinding)
  6. Never promotes dry-run / unsent proposals into `APPROVED_PENDING_WRITER` when `write_enabled=true`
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

# Single-line exact match only (no \n or trailing text allowed); supports both English & Chinese.
CONFIRM_RE = re.compile(r"^[ \t]*(?:确认|[Cc][Oo][Nn][Ff][Ii][Rr][Mm])[ \t]+([0-9a-fA-F]{8})[ \t]*$")
QUOTE_PID_RE = re.compile(r"^[0-9a-fA-F]{8}$")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _find_matching_proposals(
    proposals_dir: Path,
    *,
    chat_id: str,
    pid: str,
    quoted_message_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Scan full-SHA (and legacy 8-hex) index records for `(chat_id, pid)`.

    Returns `(record, error_code, error_message)`. Rejects prefix collisions cleanly.
    """
    if not proposals_dir.is_dir():
        return None, "PROPOSAL_NOT_FOUND", f"No persisted proposal record for {pid} in chat {chat_id}."

    matches: list[dict[str, Any]] = []
    seen_shas: set[str] = set()
    for p in sorted(proposals_dir.glob(f"{chat_id}_{pid}*.json")):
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
        if rec_pid != pid:
            continue
        dedup_key = full_sha or p.name
        if dedup_key in seen_shas:
            continue
        seen_shas.add(dedup_key)
        matches.append(rec)

    if not matches:
        return None, "PROPOSAL_NOT_FOUND", f"No persisted proposal record for {pid} in chat {chat_id}."

    if quoted_message_id:
        qmid = quoted_message_id.strip()
        filtered = [
            r
            for r in matches
            if qmid and qmid in {str(r.get("sent_message_id") or ""), str(r.get("source_message_id") or "")}
        ]
        if len(filtered) == 1:
            return filtered[0], None, None
        if not filtered:
            return None, "QUOTED_MESSAGE_MISMATCH", f"No proposal {pid} bound to quoted message {qmid!r}."
        matches = filtered

    if len(matches) > 1:
        return (
            None,
            "AMBIGUOUS_PROPOSAL_PREFIX",
            f"Multiple proposals ({len(matches)}) share 8-char prefix {pid!r} in chat {chat_id}; "
            "disambiguate with --quoted-message-id.",
        )
    return matches[0], None, None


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
            "message": "Confirmation must be single-line: confirm <8-hex> (or 确认 <8-hex>)",
        }
    m = CONFIRM_RE.match(text or "")
    if not m:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "INVALID_CONFIRM_SYNTAX",
            "message": "Must reply exactly: confirm <8-hex> (or 确认 <8-hex>)",
        }
    pid = m.group(1).lower()

    qraw = (quoted_proposal_id or "").strip()
    if not QUOTE_PID_RE.match(qraw) or qraw.lower() != pid:
        return 2, {
            "ok": False,
            "state": "REJECTED",
            "code": "QUOTE_MISMATCH",
            "message": f"Quoted message proposal {quoted_proposal_id!r} must strictly equal 8-hex target {pid!r}.",
        }

    try:
        cfg = load_station_groups(config_path)
        policy = resolve_group_policy(cfg, chat_id)
    except PermissionError as exc:
        return 3, {"ok": False, "state": "REJECTED", "code": "GROUP_NOT_ALLOWED", "message": str(exc)}
    except ValueError as exc:
        return 3, {"ok": False, "state": "REJECTED", "code": "INVALID_GROUP_CONFIG", "message": str(exc)}

    approvers = set(policy.get("approver_open_ids") or [])
    if sender_open_id not in approvers:
        return 3, {
            "ok": False,
            "state": "REJECTED",
            "code": "APPROVER_UNAUTHORIZED",
            "message": f"Sender {sender_open_id} is not an authorized approver for chat {chat_id}.",
        }

    _, state_dir = _resolve_work_and_state_dirs(work_root)
    rec, err_code, err_msg = _find_matching_proposals(
        state_dir / "layout-proposals",
        chat_id=chat_id,
        pid=pid,
        quoted_message_id=quoted_message_id,
    )
    if rec is None:
        return 4, {"ok": False, "state": "REJECTED", "code": err_code, "message": err_msg}

    # Verify proposal station still matches current group binding (invalidate after group rebind).
    bound_station = str(policy.get("station_id") or "").strip()
    if bound_station and str(rec.get("station_id") or "").strip() != bound_station:
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "STATION_REBOUND",
            "message": f"Proposal station {rec.get('station_id')!r} no longer matches current group binding {bound_station!r}.",
        }

    # Dry-run / unsent cards MUST NEVER enter live APPROVED_PENDING_WRITER write queue.
    write_enabled = bool(policy["write_enabled"])
    if write_enabled and (rec.get("delivery_mode") == "dry_run" or rec.get("sent_to_feishu") is False):
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "UNSENT_OR_DRYRUN_PROPOSAL",
            "message": f"Proposal {pid} was generated in dry-run/unsent mode and cannot be promoted to write approval.",
        }

    if not rec.get("publishable", False) or rec.get("status") != "READY":
        return 4, {
            "ok": False,
            "state": "REJECTED",
            "code": "NOT_PUBLISHABLE",
            "message": f"Proposal {pid} has status={rec.get('status')} publishable={rec.get('publishable')}; cannot confirm.",
        }

    ttl = float(policy.get("approval_ttl_sec", 86400))
    age = now - float(rec.get("created_epoch", 0))
    if age > ttl:
        return 4, {
            "ok": False,
            "state": "EXPIRED",
            "code": "PROPOSAL_EXPIRED",
            "message": f"Proposal {pid} expired (age={int(age)}s > ttl={int(ttl)}s).",
        }

    # CAS optimistic lock against latest master-table snapshot.
    expected_base = str(rec.get("base_snapshot_sha256") or "")
    if not current_base_snapshot_sha256 or current_base_snapshot_sha256 != expected_base:
        return 5, {
            "ok": False,
            "state": "CONFLICT",
            "code": "CAS_BASE_MISMATCH",
            "message": "Master record changed since proposal was generated; please re-run proposal.",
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
                return 0, {"ok": True, "state": existing["state"], "idempotent_replay": True, "record": existing}

            final_state = "APPROVED_PENDING_WRITER" if write_enabled else "DRY_RUN_APPROVED"
            approval_record = {
                "state": final_state,
                "chat_id": chat_id,
                "station_id": rec["station_id"],
                "proposal_id": pid,
                "proposal_sha256": full_sha,
                "base_snapshot_sha256": expected_base,
                "sent_message_id": rec.get("sent_message_id"),
                "approver_open_id": sender_open_id,
                "write_enabled": write_enabled,
                "writable_fields_whitelist": policy.get("writable_fields_whitelist", []),
                "approved_at_epoch": now,
            }
            _atomic_write_json(ledger_path, approval_record)
            return 0, {"ok": True, "state": final_state, "idempotent_replay": False, "record": approval_record}
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate exact-quote confirmation `confirm <8hex>` / `确认 <8hex>` with CAS lock.")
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
