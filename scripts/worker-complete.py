#!/usr/bin/env python3
"""Tracked background worker runner with immediate Feishu completion notification.

Eliminates waiting for a 20-minute hibernation wake-up when a heavy tmux/background
worker finishes in 2-5 minutes:
1. Persists lightweight work/<task-id>/STATE.json under fcntl.flock (task binding + real exit code).
2. Runs 3 freshness gates on exit: exit_code == 0, RESULT.md exists & non-empty, mtime >= started_epoch.
3. Immediately queues an exact-ID Feishu reply via scripts/feishu-reply.sh (idempotent; never double-notifies).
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
import uuid
from pathlib import Path
from typing import Any

CHAT_RE = re.compile(r"^oc_[A-Za-z0-9]+$")
MSG_RE = re.compile(r"^om_[A-Za-z0-9]+$")
OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9]+$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec} 秒"
    mins, rem = divmod(sec, 60)
    return f"{mins} 分 {rem} 秒" if rem else f"{mins} 分钟"


def verify_worker_result(
    *,
    result_path: Path,
    started_epoch: float,
    exit_code: int,
    max_preview_chars: int = 1200,
) -> tuple[bool, str, str]:
    """Validate real exit code, non-empty RESULT.md, and freshness mtime >= started_epoch."""
    if exit_code != 0:
        return False, "WORKER_NONZERO_EXIT", f"后台任务异常退出（exit_code={exit_code}）。"
    if not result_path.is_file():
        return False, "RESULT_MISSING", "后台进程虽已退出，但未生成 RESULT.md 结果文件。"
    st = result_path.stat()
    if st.st_mtime < started_epoch - 1.0:
        return False, "RESULT_STALE", "检测到 RESULT.md 早于本次任务启动时间，疑似旧结果，已拦截避免误报。"
    text = result_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return False, "RESULT_EMPTY", "RESULT.md 内容为空，未通过交付验收。"
    preview = text if len(text) <= max_preview_chars else (text[:max_preview_chars].rstrip() + "\n…（完整内容见 RESULT.md）")
    return True, "VERIFIED", preview


def build_notification_body(
    *,
    title: str,
    task_id: str,
    ok: bool,
    reason_code: str,
    detail: str,
    elapsed_sec: float,
    sender_open_id: str = "",
    sender_name: str = "",
) -> str:
    mention = ""
    if sender_open_id and OPEN_ID_RE.match(sender_open_id):
        who = sender_name.strip() or "发起人"
        mention = f'<at user_id="{sender_open_id}">{who}</at> '

    dur = _format_duration(elapsed_sec)
    if ok:
        return "\n".join(
            [
                f"{mention}✅ **任务已完成 · {title}**（耗时 {dur}）",
                "",
                detail,
                "",
                f"任务号：`{task_id}`",
            ]
        )
    return "\n".join(
        [
            f"{mention}⚠️ **任务未完成 · {title}**（耗时 {dur}）",
            f"- 发生了什么：{detail}",
            "- 影响范围：原方案与主表均未受影响，不会对外发布未验收结果。",
            f"- 下一步：可回复“重试 {task_id}”重新执行，或让运维查看 `work/{task_id}/worker.log`（原因码 `{reason_code}`）。",
        ]
    )


def _send_reply(bot_root: Path, chat_id: str, message_id: str, body: str, *, dry_run: bool) -> str:
    if dry_run:
        return f"dry-run: worker-complete task notification chars={len(body)}"
    cp = subprocess.run(
        [str(bot_root / "scripts" / "feishu-reply.sh"), chat_id, message_id, "--stdin"],
        input=body,
        capture_output=True,
        text=True,
        check=True,
    )
    return cp.stdout.strip()


def run_tracked_worker(
    *,
    task_id: str,
    chat_id: str,
    message_id: str,
    title: str,
    command: list[str],
    work_dir: Path,
    bot_root: Path,
    sender_open_id: str = "",
    sender_name: str = "",
    thread_id: str = "",
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    if not TASK_ID_RE.match(task_id):
        raise ValueError(f"Invalid --task-id: {task_id!r}")
    if not CHAT_RE.match(chat_id) or not MSG_RE.match(message_id):
        raise ValueError("--chat (oc_...) and --message (om_...) must be valid Feishu IDs.")

    task_dir = work_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    state_path = task_dir / "STATE.json"
    lock_path = task_dir / ".state.lock"
    result_path = task_dir / "RESULT.md"
    log_path = task_dir / "worker.log"
    started = time.time()

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state: dict[str, Any] = {
                "schema_version": 1,
                "task_id": task_id,
                "title": title,
                "chat_id": chat_id,
                "source_message_id": message_id,
                "thread_id": thread_id,
                "sender_open_id": sender_open_id,
                "status": "RUNNING",
                "started_epoch": started,
                "finished_epoch": None,
                "exit_code": None,
                "verification_code": "PENDING",
                "notified": False,
                "result_path": str(result_path),
                "log_path": str(log_path),
            }
            _atomic_write_json(state_path, state)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    # Execute worker command outside the state lock, teeing stdout+stderr into worker.log.
    with log_path.open("wb") as log_fh:
        proc = subprocess.run(command, stdout=log_fh, stderr=subprocess.STDOUT, check=False)
    exit_code = int(proc.returncode)
    finished = time.time()
    ok, reason_code, detail = verify_worker_result(
        result_path=result_path,
        started_epoch=started,
        exit_code=exit_code,
    )

    body = build_notification_body(
        title=title,
        task_id=task_id,
        ok=ok,
        reason_code=reason_code,
        detail=detail,
        elapsed_sec=finished - started,
        sender_open_id=sender_open_id,
        sender_name=sender_name,
    )

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            cur = json.loads(state_path.read_text(encoding="utf-8"))
            notify_out = ""
            if not cur.get("notified"):
                notify_out = _send_reply(bot_root, chat_id, message_id, body, dry_run=dry_run)
                cur["notified"] = not dry_run
            cur["finished_epoch"] = finished
            cur["exit_code"] = exit_code
            cur["verification_code"] = reason_code
            cur["status"] = "COMPLETED" if ok else "FAILED"
            cur["notify_output"] = notify_out
            _atomic_write_json(state_path, cur)
            return (0 if ok else 1), cur
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run a background worker with freshness check & instant Feishu completion notice.")
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--chat", required=True)
    ap.add_argument("--message", required=True)
    ap.add_argument("--title", default="后台计算任务")
    ap.add_argument("--sender", default="")
    ap.add_argument("--sender-name", default="")
    ap.add_argument("--thread", default="")
    ap.add_argument("--work-dir", type=Path, default=Path(os.environ.get("BOT_WORK_DIR", "work")))
    ap.add_argument("--bot-root", type=Path, default=Path(os.environ.get("BOT_ROOT", str(Path(__file__).resolve().parents[1]))))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="Worker command after '--'")
    args = ap.parse_args()

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        ap.error("Provide the worker command after '--'")

    dry = args.dry_run or os.environ.get("DRY_RUN", "0") == "1"
    rc, state = run_tracked_worker(
        task_id=args.task_id,
        chat_id=args.chat,
        message_id=args.message,
        title=args.title,
        command=cmd,
        work_dir=args.work_dir,
        bot_root=args.bot_root,
        sender_open_id=args.sender,
        sender_name=args.sender_name,
        thread_id=args.thread,
        dry_run=dry,
    )
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
