#!/usr/bin/env python3
"""Reference Feishu/Lark <-> Cryochamber connector (standard library only).

Inbound : `lark-cli event consume im.message.receive_v1 --as bot` (one JSON event per line)
          -> handled messages become messages/inbox/*.md with exact-ID frontmatter,
             @ mention mapping, exact reply command hint, and optional thread/chat context.
Outbound: messages/outbox/*.md written by scripts/feishu-reply.sh
          -> reply to that exact source message (idempotency key), record the delivery in a
             ledger, then `cryo-agent external-ack` (if the installed Cryochamber supports it),
             then archive. Replies stuck longer than DEADLETTER_AFTER_SEC are dead-lettered:
             quarantined, acknowledged, and reported back to the agent as a local notice.

This is a reference: small enough to read in one sitting. It deliberately has no
"reply to the last active chat" fallback -- every reply needs the IDs of its own source.

Usage:
  feishu_connector.py run        # both loops, long-running (systemd/supervisord)
  feishu_connector.py outbound   # outbox loop only
  feishu_connector.py once       # process the outbox once and exit (smoke tests)
  feishu_connector.py check      # print resolved, non-secret configuration
Configuration is environment-only; see .env.example.
"""
import concurrent.futures
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import tempfile
import sys
import threading
import time

ENV = os.environ
CHAMBER = os.path.abspath(ENV.get("CHAMBER_DIR", "."))
INBOX = os.path.join(CHAMBER, "messages", "inbox")
OUTBOX = os.path.join(CHAMBER, "messages", "outbox")
ARCHIVE = os.path.join(OUTBOX, "archive")
QUARANTINE = os.path.join(OUTBOX, "quarantine")
PUBLIC_CHAMBER = ENV.get("PUBLIC_CHAMBER_DIR", "").strip()
PUBLIC_INBOX = os.path.join(PUBLIC_CHAMBER, "messages", "inbox") if PUBLIC_CHAMBER else ""
PUBLIC_OUTBOX = os.path.join(PUBLIC_CHAMBER, "messages", "outbox") if PUBLIC_CHAMBER else ""
PUBLIC_ARCHIVE = os.path.join(PUBLIC_OUTBOX, "archive") if PUBLIC_CHAMBER else ""
PUBLIC_QUARANTINE = os.path.join(PUBLIC_OUTBOX, "quarantine") if PUBLIC_CHAMBER else ""
PUBLIC_OPERATOR_DM = os.path.join(PUBLIC_CHAMBER, "messages", "operator_dm") if PUBLIC_CHAMBER else ""
PUBLIC_CHAMBER_USER = ENV.get("PUBLIC_CHAMBER_USER", "").strip()
INTERNAL_CHAT_IDS = {c.strip() for c in ENV.get("INTERNAL_CHAT_IDS", "").split(",") if c.strip()}
PUBLIC_CHAT_IDS = {c.strip() for c in ENV.get("PUBLIC_CHAT_IDS", "").split(",") if c.strip()}
PROJECT_CHAMBER = ENV.get("PROJECT_CHAMBER_DIR", "").strip()
PROJECT_CHAMBER_USER = ENV.get("PROJECT_CHAMBER_USER", "").strip()
PROJECT_CHAT_IDS = {c.strip() for c in ENV.get("PROJECT_CHAT_IDS", "").split(",") if c.strip()}
PROJECT_SIGNATURE = ENV.get("PROJECT_BOT_SIGNATURE", "")
TRUST_TENANT = ENV.get("FEISHU_TRUST_TENANT", "0") == "1"
OPERATOR_OPEN_ID = ENV.get("OPERATOR_OPEN_ID", "").strip()
STATE = os.path.abspath(ENV.get("CONNECTOR_STATE_DIR", os.path.join(CHAMBER, ".connector")))
LEDGER = os.path.join(STATE, "ledger")
SEEN = os.path.join(STATE, "seen")
LARK = ENV.get("LARK_CLI", "lark-cli")
PROFILE = ENV.get("LARK_CLI_PROFILE", "")
CRYO_AGENT = ENV.get("CRYO_AGENT", "cryo-agent")
BOT_NAME = ENV.get("FEISHU_BOT_NAME", "")
BOT_OPEN_ID = ENV.get("FEISHU_BOT_OPEN_ID", "")
SIGNATURE = ENV.get("BOT_SIGNATURE", "")
INTERNAL_SIGNATURE = ENV.get("INTERNAL_BOT_SIGNATURE", "")
PUBLIC_SIGNATURE = ENV.get("PUBLIC_BOT_SIGNATURE", "")
POLL_SEC = float(ENV.get("OUTBOX_POLL_SEC", "2"))
DEADLETTER_AFTER_SEC = int(ENV.get("DEADLETTER_AFTER_SEC", "900"))
MAX_REPLY_CHARS = int(ENV.get("MAX_REPLY_CHARS", "20000"))
CONTEXT_MESSAGES = max(0, min(50, int(ENV.get("FEISHU_CONTEXT_MESSAGES", "0"))))
ACK_REACTION_EMOJI = ENV.get("FEISHU_ACK_REACTION_EMOJI", "").strip()
CONTEXT_ITEM_CHARS = 300
QUOTED_MAX_CHARS = 500
CONTEXT_FETCH_TIMEOUT_SEC = 5
INBOUND_WORKERS = 4
SOURCE = "feishu"
_handoff_lock = threading.Lock()
_chat_locks_guard = threading.Lock()
_chat_locks = {}


CHAT_RE = re.compile(r"^oc_[A-Za-z0-9]+$")
MSG_RE = re.compile(r"^om_[A-Za-z0-9]+$")
THREAD_RE = re.compile(r"^omt_[A-Za-z0-9]+$")
OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9]+$")
# Feishu "the source message no longer exists" -> safe to post top-level in the same chat.
INVALID_SOURCE_CODES = {99992354}
SKIP_TYPES = {"system", "share_calendar_event", "calendar", "red_packet"}

_ID_RE = re.compile(r"\b(ou|oc|om|omt|on|cli)_[A-Za-z0-9]{4,}")
_SECRET_RE = re.compile(r"(?i)(bearer\s+|token[\"'=: ]+|secret[\"'=: ]+)[A-Za-z0-9._\-]{8,}")


def redact(text):
    """Suppress identifiers and common token values."""
    text = _ID_RE.sub(lambda m: m.group(1) + "_<redacted>", str(text))
    return _SECRET_RE.sub(lambda m: m.group(1) + "<redacted>", text)


def log(*parts):
    line = " ".join(str(p) for p in parts)
    sys.stderr.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + redact(line) + "\n")
    sys.stderr.flush()


def _lark(*args):
    cmd = [LARK]
    if PROFILE:
        cmd += ["--profile", PROFILE]
    return cmd + list(args)


def _lark_json(*args, timeout=20):
    """Run lark-cli and parse one JSON object; return None on any error."""
    try:
        res = subprocess.run(_lark(*args), capture_output=True, text=True,
                             timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        log("lark-cli context fetch failed:", type(exc).__name__)
        return None
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _atomic_write(path, data, mode=0o600, owner=""):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fd, mode)
            if owner:
                pw = pwd.getpwnam(owner)
                os.fchown(fd, pw.pw_uid, pw.pw_gid)
            os.fsync(fd)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    # Persist the rename as well as the file contents before recording later state.
    directory = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _chambers():
    roots = {"internal": CHAMBER}
    if PUBLIC_CHAMBER:
        roots["public"] = PUBLIC_CHAMBER
    if PROJECT_CHAMBER:
        roots["project"] = PROJECT_CHAMBER
    return roots


def _owner(route):
    return {"public": PUBLIC_CHAMBER_USER, "project": PROJECT_CHAMBER_USER}.get(route, "")


def validate_routes():
    """Reject ambiguous routes before touching the filesystem or starting a CLI."""
    if (PUBLIC_CHAT_IDS or INTERNAL_CHAT_IDS or PROJECT_CHAMBER or PUBLIC_CHAMBER_USER) and not PUBLIC_CHAMBER:
        raise ValueError("multi-chamber routing requires PUBLIC_CHAMBER_DIR")
    if bool(PROJECT_CHAMBER) != bool(PROJECT_CHAT_IDS) or (PROJECT_CHAMBER_USER and not PROJECT_CHAMBER):
        raise ValueError("configure PROJECT_CHAMBER_DIR and PROJECT_CHAT_IDS together")
    if PUBLIC_CHAT_IDS & INTERNAL_CHAT_IDS or PROJECT_CHAT_IDS & (PUBLIC_CHAT_IDS | INTERNAL_CHAT_IDS):
        raise ValueError("chat allowlists must be disjoint")
    if any(not CHAT_RE.fullmatch(c) for c in INTERNAL_CHAT_IDS | PROJECT_CHAT_IDS | PUBLIC_CHAT_IDS):
        raise ValueError("invalid chat allowlist entry")
    for key in ("CHAMBER_DIR", "CONNECTOR_STATE_DIR"):
        if key in ENV and not os.path.isabs(ENV[key]):
            raise ValueError("use absolute chamber and state paths")
    roots = []
    for root in _chambers().values():
        if not os.path.isabs(root):
            raise ValueError("use absolute chamber paths")
        root = os.path.realpath(root)
        if any(os.path.commonpath([root, other]) in (root, other) for other in roots):
            raise ValueError("chamber directories must be separate")
        roots.append(root)
    for root in roots:
        for subdir in ("", "inbox", "outbox", "outbox/archive", "outbox/quarantine", "operator_dm"):
            queue = os.path.normpath(os.path.join(root, "messages", subdir))
            if os.path.realpath(queue) != queue:
                raise ValueError("queue directories must not be symlinks")
    for root in roots[1:]:
        if os.path.commonpath([os.path.realpath(STATE), root]) in (root, os.path.realpath(STATE)):
            raise ValueError("keep connector state outside worker chambers")
    for user in (PUBLIC_CHAMBER_USER, PROJECT_CHAMBER_USER):
        if user:
            try:
                pwd.getpwnam(user)
            except KeyError:
                raise ValueError("unknown chamber account") from None


def _ensure_dirs():
    for root in _chambers().values():
        for subdir in ("inbox", "outbox", "outbox/archive", "outbox/quarantine"):
            os.makedirs(os.path.join(root, "messages", subdir), mode=0o700, exist_ok=True)
    if PUBLIC_CHAMBER:
        os.makedirs(PUBLIC_OPERATOR_DM, mode=0o700, exist_ok=True)
    for d in (STATE, LEDGER, SEEN):
        os.makedirs(d, mode=0o700, exist_ok=True)


def route_for_event(ev):
    """Only a dedicated chat allowlist can select the project chamber."""
    if not PUBLIC_CHAMBER:
        return "internal"
    chat = ev.get("chat_id") or ""
    sender = ev.get("sender_id") or ""
    if chat in PUBLIC_CHAT_IDS:
        return "public"
    if PROJECT_CHAMBER and chat in PROJECT_CHAT_IDS:
        return "project"
    if chat in INTERNAL_CHAT_IDS:
        return "internal"
    if ev.get("chat_type") == "p2p":
        if OPERATOR_OPEN_ID and sender == OPERATOR_OPEN_ID:
            return "internal"
        if TRUST_TENANT and OPEN_ID_RE.fullmatch(sender):
            info = _lark_json("api", "GET", f"/open-apis/contact/v3/users/{sender}", "--as", "bot", timeout=10)
            data = (info or {}).get("data")
            user = data.get("user") if isinstance(data, dict) else None
            if isinstance(user, dict) and user.get("open_id") == sender:
                return "internal"
    elif TRUST_TENANT and CHAT_RE.fullmatch(chat):
        info = _lark_json("api", "GET", f"/open-apis/im/v1/chats/{chat}", "--as", "bot", timeout=10)
        data = (info or {}).get("data")
        if isinstance(data, dict) and data.get("external") is False:
            return "internal"
    return "public"


# ---------------------------------------------------------------- inbound
def _claim(message_id):
    """Reserve a message; an interrupted pending reservation remains retryable."""
    key = hashlib.sha256(message_id.encode()).hexdigest()
    path = os.path.join(SEEN, key)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("pending\n")
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except FileExistsError:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip() == "pending"
        except OSError:
            return False


def _receipt(mid, chat, route):
    # The connector owns SEEN. Workers cannot grant themselves a reply target.
    return hashlib.sha256(json.dumps([mid, chat, route]).encode()).hexdigest()


def _source_matches(mid, chat, route):
    path = os.path.join(SEEN, hashlib.sha256(mid.encode()).hexdigest())
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read().strip() == _receipt(mid, chat, route)
    except (OSError, UnicodeError):
        return False


def _flatten_post(data):
    """Flatten a Feishu rich-text `post` payload to plain text."""
    if not isinstance(data, dict):
        return ""
    if "content" not in data:
        for value in data.values():
            if isinstance(value, dict) and "content" in value:
                data = value
                break
    rows = data.get("content")
    if not isinstance(rows, list):
        return ""
    lines = []
    for row in rows:
        if not isinstance(row, list):
            continue
        parts = []
        for seg in row:
            if not isinstance(seg, dict):
                continue
            if seg.get("tag") == "at":
                name = str(seg.get("user_name") or "").strip()
                parts.append("@" + name if name else "@")
            else:
                parts.append(str(seg.get("text") or ""))
        lines.append("".join(parts))
    title = str(data.get("title") or "").strip()
    body = "\n".join(lines).strip()
    return (title + "\n" + body).strip() if title else body


def _text_of(content):
    """lark-cli pre-renders most message types to readable text; tolerate raw JSON too."""
    if isinstance(content, dict):
        if "text" in content and "content" not in content:
            return str(content.get("text", ""))
        return _flatten_post(content) or json.dumps(content, ensure_ascii=False)
    text = str(content or "")
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                if isinstance(data.get("text"), str) and "content" not in data:
                    return data["text"]
                flat = _flatten_post(data)
                if flat:
                    return flat
        except ValueError:
            pass
    return text


def _mention_open_id(mention):
    """Extract an open_id string from flat or nested Feishu mention dicts."""
    if not isinstance(mention, dict):
        return ""
    raw_id = mention.get("id")
    if isinstance(raw_id, dict):
        raw_id = raw_id.get("open_id") or raw_id.get("user_id") or ""
    return str(raw_id or "").strip()


def _extract_mentions(ev):
    """Return deduplicated [(display_name, open_id)] for non-bot @mentions."""
    seen, out = set(), []
    for item in (ev.get("mentions") or []):
        open_id = _mention_open_id(item)
        if not OPEN_ID_RE.match(open_id) or open_id == BOT_OPEN_ID or open_id in seen:
            continue
        seen.add(open_id)
        name = _compact_excerpt(item.get("name"), 120) or open_id
        out.append((name, open_id))
    return out


def _resolve_mentions_in_text(text, mentions):
    """Replace placeholder mention keys (e.g. @_user_1) with @DisplayName."""
    for item in (mentions or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        name = _compact_excerpt(item.get("name"), 120)
        if key and name and key in text:
            text = text.replace(key, "@" + name)
    return text


def _compact_excerpt(text, limit):
    return " ".join(str(text or "").split())[:limit]


def _sender_label(msg):
    """Human-readable label for a context message sender."""
    sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
    sid = str(sender.get("id") or msg.get("sender_id") or "").strip()
    if BOT_OPEN_ID and sid == BOT_OPEN_ID:
        return "bot"
    if str(sender.get("sender_type") or msg.get("sender_type") or "").strip() == "app":
        return "bot"
    name = _compact_excerpt(msg.get("sender_name") or sender.get("name"), 120)
    if name:
        return name
    return "user"


def _fetch_quoted(parent_id):
    if not MSG_RE.match(parent_id or ""):
        return None
    data = _lark_json("im", "+messages-mget", "--message-ids", parent_id,
                      "--as", "bot", "--format", "json",
                      timeout=CONTEXT_FETCH_TIMEOUT_SEC)
    if not data:
        return None
    payload = data.get("data") or {}
    items = payload.get("messages") or payload.get("items") or []
    if not items or not isinstance(items[0], dict):
        return None
    parent = items[0]
    raw_content = parent.get("content")
    if raw_content is None and isinstance(parent.get("body"), dict):
        raw_content = parent["body"].get("content")
    text = _compact_excerpt(_text_of(raw_content), QUOTED_MAX_CHARS)
    if not text:
        return None
    return (_sender_label(parent), text)


def _extract_context_items(messages, current_mid, reverse=False):
    items = list(reversed(messages)) if reverse else list(messages)
    out = []
    for msg in items:
        if not isinstance(msg, dict):
            continue
        if str(msg.get("message_id") or "") == current_mid:
            continue
        raw_content = msg.get("content")
        if raw_content is None and isinstance(msg.get("body"), dict):
            raw_content = msg["body"].get("content")
        text = _compact_excerpt(_text_of(raw_content), CONTEXT_ITEM_CHARS)
        if not text:
            continue
        out.append((_sender_label(msg), text))
    return out


def _fetch_thread_context(thread_id, current_mid, limit):
    if not THREAD_RE.match(thread_id or "") or limit <= 0:
        return []
    data = _lark_json("im", "+threads-messages-list", "--thread", thread_id,
                      "--as", "bot", "--order", "asc", "--no-reactions",
                      "--page-size", str(limit), "--format", "json",
                      timeout=CONTEXT_FETCH_TIMEOUT_SEC)
    if not data:
        return []
    payload = data.get("data") or {}
    msgs = payload.get("messages") or payload.get("items") or []
    return _extract_context_items(msgs, current_mid, reverse=False)


def _fetch_recent_chat(chat_id, current_mid, limit):
    if not CHAT_RE.match(chat_id or "") or limit <= 0:
        return []
    data = _lark_json("im", "+chat-messages-list", "--chat-id", chat_id,
                      "--as", "bot", "--order", "desc", "--no-reactions",
                      "--page-size", str(limit), "--format", "json",
                      timeout=CONTEXT_FETCH_TIMEOUT_SEC)
    if not data:
        return []
    payload = data.get("data") or {}
    msgs = payload.get("messages") or payload.get("items") or []
    return _extract_context_items(msgs, current_mid, reverse=True)


def _conversation_context(ev, chat, mid):
    """Return (kind, [(sender, excerpt), ...], quoted_or_none).

    Strictly enforces FEISHU_CONTEXT_MESSAGES (0 disables both inline and fetched
    history) and NEVER expands an explicit thread lookup failure into whole-group
    chat history (preventing cross-talk between concurrent group tasks).
    """
    if CONTEXT_MESSAGES <= 0:
        return "", [], None

    chat_type = str(ev.get("chat_type") or "")
    thread_id = str(ev.get("thread_id") or "")
    reply_to = str(ev.get("reply_to") or ev.get("parent_id") or "")

    quoted = None
    inline_quoted = ev.get("quoted_message")
    if isinstance(inline_quoted, dict):
        qtext = _compact_excerpt(_text_of(inline_quoted.get("text") or inline_quoted.get("content")),
                                 QUOTED_MAX_CHARS)
        if qtext:
            quoted = (str(inline_quoted.get("sender") or "user"), qtext)
    elif MSG_RE.match(reply_to):
        quoted = _fetch_quoted(reply_to)

    inline_ctx = ev.get("context_messages")
    if isinstance(inline_ctx, list) and inline_ctx:
        kind = "thread" if (chat_type != "p2p" and THREAD_RE.match(thread_id)) else "chat"
        entries = []
        for item in inline_ctx[-CONTEXT_MESSAGES:]:
            if isinstance(item, dict):
                txt = _compact_excerpt(_text_of(item.get("text") or item.get("content")), CONTEXT_ITEM_CHARS)
                if txt:
                    entries.append((str(item.get("sender") or "user"), txt))
        if entries:
            return kind, entries, quoted

    if chat_type != "p2p" and THREAD_RE.match(thread_id):
        entries = _fetch_thread_context(thread_id, mid, CONTEXT_MESSAGES)
        if entries:
            return "thread", entries, quoted
        # Never widen a failed thread read into whole-group chat history.
        return "thread_unavailable", [], quoted

    entries = _fetch_recent_chat(chat, mid, CONTEXT_MESSAGES)
    if entries:
        return "chat", entries, quoted
    return "", [], quoted


def should_handle(ev, text):
    """Direct messages always; group messages only when they mention the bot."""
    if ev.get("chat_type") == "p2p":
        return True
    mentions = ev.get("mentions") or []
    if BOT_OPEN_ID and any(_mention_open_id(m) == BOT_OPEN_ID for m in mentions):
        return True
    return bool(BOT_NAME) and ("@" + BOT_NAME).lower() in text.lower()


def write_inbox(ev):
    mid, chat = ev.get("message_id") or "", ev.get("chat_id") or ""
    if not isinstance(mid, str) or not isinstance(chat, str) or not (MSG_RE.fullmatch(mid) and CHAT_RE.fullmatch(chat)):
        return None
    if ev.get("sender_type", "user") != "user":  # never react to bots, including ourselves
        return None
    if ev.get("message_type") in SKIP_TYPES:
        return None
    raw_mentions = ev.get("mentions") or []
    text = _resolve_mentions_in_text(_text_of(ev.get("content")).strip(), raw_mentions)
    if not text or not should_handle(ev, text) or not _claim(mid):
        return None
    sender_name = _compact_excerpt(ev.get("sender_name"), 120)
    reply_to = str(ev.get("reply_to") or ev.get("parent_id") or "").strip()
    thread_id = str(ev.get("thread_id") or "").strip()
    mention_pairs = _extract_mentions(ev)
    convo_kind, convo_msgs, quoted = _conversation_context(ev, chat, mid)
    route = route_for_event(ev)
    target_inbox = os.path.join(_chambers()[route], "messages", "inbox")
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    path = os.path.join(target_inbox, "%s_%s.md" % (stamp, hashlib.sha256(mid.encode()).hexdigest()[:12]))
    header = [
        "---",
        "from: feishu",
        "source: feishu",
        "feishu_chat_id: " + chat,
        "feishu_message_id: " + mid,
        "feishu_chat_type: " + (ev.get("chat_type") or "unknown"),
        "feishu_sender: " + (ev.get("sender_id") or "unknown"),
        "feishu_sender_name: " + sender_name,
        "feishu_mentions: " + "; ".join("%s=%s" % (name, oid) for name, oid in mention_pairs),
        "feishu_reply_to: " + reply_to,
        "feishu_thread_id: " + thread_id,
    ]
    lines = [" ".join(line.splitlines()) for line in header]
    lines.extend(["---", "", text, "", "---"])
    if sender_name:
        lines.append("System note: sender display name: " + sender_name)
    if convo_msgs:
        label = "thread" if convo_kind == "thread" else "recent chat"
        lines.append("System note: %s context (chronological; use for follow-ups):" % label)
        for who, excerpt in convo_msgs:
            lines.append("> [%s] %s" % (who, excerpt))
    elif convo_kind == "thread_unavailable":
        lines.append(
            "System note: thread context unavailable (not widened to whole-group chat); "
            "if this follow-up is ambiguous, ask the user which task/proposal they mean."
        )
    if quoted:
        qwho, qtext = quoted
        lines.append("System note: quoted parent message (target of 'this/that/above'):")
        lines.append("> [%s] %s" % (qwho, qtext))
    if mention_pairs:
        mapping = "; ".join("%s=%s" % (name, oid) for name, oid in mention_pairs)
        lines.append(
            'System note: mentioned users (use <at user_id="open_id">Name</at> to mention): '
            + mapping
        )
    lines += [
        "System note: reply ONLY to this exact message with:",
        "```bash",
        "printf '%%s\\n' \"<reply>\" | scripts/feishu-reply.sh %s %s --stdin" % (chat, mid),
        "```",
        "Do not reuse IDs from another message, and do not use cryo-agent send for Feishu replies.",
        "",
    ]
    seen = os.path.join(SEEN, hashlib.sha256(mid.encode()).hexdigest())
    # Serialize publication with the outbox reader so a fast reply sees the receipt.
    with _handoff_lock:
        _atomic_write(path, "\n".join(lines), owner=_owner(route))
        _atomic_write(seen, _receipt(mid, chat, route))
    if ACK_REACTION_EMOJI:
        threading.Thread(target=_add_ack_reaction, args=(mid, ACK_REACTION_EMOJI), daemon=True).start()
    log("inbox <-", mid, "chat", chat, "route", route)
    return path


def _add_ack_reaction(mid, emoji_type=None):
    """Best-effort emoji reaction on the incoming Feishu message to signal work has started."""
    emoji = (emoji_type or ACK_REACTION_EMOJI).strip()
    if not emoji or not MSG_RE.match(mid):
        return False
    payload = json.dumps({"reaction_type": {"emoji_type": emoji}}, ensure_ascii=False)
    try:
        res = subprocess.run(
            _lark("im", "reactions", "create", "--message-id", mid,
                  "--data", payload, "--as", "bot", "--format", "json"),
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            log("ack reaction", mid)
            return True
        log("ack reaction failed rc=%s mid=%s" % (res.returncode, mid))
    except (OSError, subprocess.SubprocessError) as exc:
        log("ack reaction error:", type(exc).__name__)
    return False


def _chat_lock(chat_id):
    with _chat_locks_guard:
        lock = _chat_locks.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _chat_locks[chat_id] = lock
        return lock


def _handle_inbound_event(ev):
    chat_key = str(ev.get("chat_id") or "_unknown")
    with _chat_lock(chat_key):
        try:
            write_inbox(ev)
        except (ValueError, TypeError, AttributeError, KeyError, OSError):
            log("malformed event or metadata")


def consume_loop():
    with concurrent.futures.ThreadPoolExecutor(max_workers=INBOUND_WORKERS) as pool:
        while True:
            proc = None
            try:
                # Keep stdin open via PIPE: lark-cli >=1.0 treats stdin EOF as a shutdown signal.
                proc = subprocess.Popen(_lark("event", "consume", "im.message.receive_v1", "--as", "bot"),
                                        stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True, bufsize=1)
                for line in proc.stdout:
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev.get("type", "im.message.receive_v1") == "im.message.receive_v1":
                        # Offload context enrichment off the stdout reader while preserving per-chat order.
                        pool.submit(_handle_inbound_event, ev)
            except OSError as exc:
                log("consumer error:", type(exc).__name__)
            finally:
                if proc:
                    if proc.stdin:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                    if proc.poll() is None:
                        proc.terminate()
            log("consumer ended; restarting in 3s")
            time.sleep(3)


# ---------------------------------------------------------------- outbound
def parse_reply(path, *, allow_plain=False):
    # Never forward a symlink target or let one malformed item stop the loop.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as fh:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None, None
            limit = MAX_REPLY_CHARS + 4096
            raw = fh.read(limit + 1)
            if len(raw) > limit:
                return None, None
    except (OSError, UnicodeError):
        return None, None
    if not raw.startswith("---\n") or "\n---\n" not in raw[4:]:
        return (None, raw) if allow_plain else (None, None)
    head, body = raw[4:].split("\n---\n", 1)
    front = {}
    for line in head.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            front[key.strip()] = value.strip()
    return front, body.strip("\n")


def _ledger_path(mid, body):
    key = hashlib.sha256((SOURCE + "\0" + mid + "\0" + body).encode()).hexdigest()
    return key, os.path.join(LEDGER, key + ".json")


def _ledger(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _set_state(path, record, state):
    record = dict(record, state=state, updated=int(time.time()))
    _atomic_write(path, json.dumps(record))
    return record


def _send(args):
    """Return 'ok' | 'invalid_source' | 'failed' | 'unknown' for one lark-cli call.

    Success needs exit 0 *and* exactly one JSON envelope with "ok": true (stdout or stderr).
    Anything ambiguous is 'unknown' and retried later; the idempotency key makes retries safe.
    """
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        log("send error:", type(exc).__name__)
        return "unknown"
    envelopes = []
    for raw in (res.stdout, res.stderr):
        try:
            data = json.loads(raw or "")
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("ok"), bool):
            envelopes.append(data)
    if len(envelopes) != 1:
        log("send result unknown rc=%s" % res.returncode)
        return "unknown"
    data = envelopes[0]
    if res.returncode == 0 and data["ok"]:
        return "ok"
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    if not data["ok"] and error.get("code") in INVALID_SOURCE_CODES:
        return "invalid_source"
    log("send failed rc=%s" % res.returncode)
    return "failed"


def deliver(chat, mid, body, key, route="internal"):
    sig = {"internal": INTERNAL_SIGNATURE, "public": PUBLIC_SIGNATURE, "project": PROJECT_SIGNATURE}[route] or SIGNATURE
    if sig and not body.rstrip().endswith(sig):
        text = body + "\n\n" + sig
    else:
        text = body
    idem = key[:40]  # lark-cli idempotency keys are limited to 50 characters
    outcome = _send(_lark("im", "+messages-reply", "--message-id", mid, "--markdown", text,
                          "--as", "bot", "--format", "json", "--idempotency-key", idem))
    if outcome == "invalid_source":
        # The source message is gone; the chat id came from the same message, so a
        # top-level post still reaches the right conversation.
        outcome = _send(_lark("im", "+messages-send", "--chat-id", chat, "--markdown", text,
                              "--as", "bot", "--format", "json", "--idempotency-key", "f" + idem[:39]))
    return outcome == "ok"


_ACK_SUPPORTED = None


def ack_supported():
    """`cryo-agent external-ack` exists only in Cryochamber builds that include it."""
    global _ACK_SUPPORTED
    if _ACK_SUPPORTED is None:
        try:
            res = subprocess.run([CRYO_AGENT, "external-ack", "--help"], capture_output=True,
                                 text=True, timeout=15, stdin=subprocess.DEVNULL)
            _ACK_SUPPORTED = res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _ACK_SUPPORTED = False
        log("external-ack supported:", _ACK_SUPPORTED)
    return _ACK_SUPPORTED


def external_ack(mid, route="internal"):
    if not ack_supported():
        return True  # nothing to acknowledge on this Cryochamber build
    try:
        res = subprocess.run([CRYO_AGENT, "external-ack", "--source", SOURCE, "--message-id", mid],
                             cwd=_chambers()[route], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        log("external-ack error:", type(exc).__name__)
        return False
    out = (res.stdout + res.stderr).strip()
    summary = re.search(r"matched=(\d+),\s*already=(\d+),\s*unknown=(\d+)", out)
    if summary:
        matched, already, unknown = (int(value) for value in summary.groups())
        return unknown == 0 and (matched > 0 or already > 0)
    if res.returncode == 0:
        return True
    # No running session, or the id is not an obligation of the current one: nothing to clear.
    return out.startswith("Error: No active session")


def _move(path, directory):
    os.replace(path, os.path.join(directory, os.path.basename(path)))


def _process_one_outbox(outbox_dir, archive_dir, quarantine_dir, inbox_dir, route="internal"):
    handled = 0
    if not outbox_dir or not os.path.isdir(outbox_dir):
        return 0
    for name in sorted(os.listdir(outbox_dir)):
        path = os.path.join(outbox_dir, name)
        if not name.endswith(".md") or name.startswith(".") or not (os.path.islink(path) or os.path.isfile(path)):
            continue
        front, body = parse_reply(path)
        age = int(time.time() - os.lstat(path).st_mtime)
        chat, mid = (front or {}).get("feishu_chat_id", ""), (front or {}).get("feishu_message_id", "")
        if not front or not CHAT_RE.match(chat) or not MSG_RE.match(mid) or not body \
                or len(body) > MAX_REPLY_CHARS:
            log("invalid outbox item quarantined", route)
            _move(path, quarantine_dir)
            continue
        if PUBLIC_CHAMBER:
            with _handoff_lock:
                verified = _source_matches(mid, chat, route)
            if not verified:
                log("unverified reply quarantined", route)
                _move(path, quarantine_dir)
                continue
        key, ledger = _ledger_path(mid, body)
        record = _ledger(ledger) or {"chat": chat, "message": mid, "state": "prepared", "route": route}
        if record.get("state") == "prepared":
            record = _set_state(ledger, record, "prepared")
            if not deliver(chat, mid, body, key, route=route):
                if age >= DEADLETTER_AFTER_SEC:
                    _move(path, quarantine_dir)
                    if MSG_RE.match(mid):
                        external_ack(mid, route)
                    notice = os.path.join(inbox_dir, time.strftime("%Y-%m-%dT%H-%M-%S") + "_delivery-failed.md")
                    _atomic_write(notice, "---\nfrom: connector\nsource: local\nsubject: delivery failed\n---\n\n"
                                  "A reply could not be delivered within %d s and was quarantined as %s.\n"
                                  % (age, os.path.basename(path)), owner=_owner(route))
                    log("dead-lettered", route, "after", age, "s")
                continue
            record = _set_state(ledger, record, "delivered")
        if record.get("state") in ("delivered", "ack_pending"):
            record = _set_state(ledger, record, "ack_pending")
            if not external_ack(mid, route):
                if age < DEADLETTER_AFTER_SEC:
                    continue  # delivered; retry only the acknowledgement next pass
                log("ack gave up after", age, "s; reply was delivered", mid)
                record = _set_state(ledger, record, "ack_expired")
            else:
                record = _set_state(ledger, record, "acked")
        _move(path, archive_dir)
        handled += 1
        log("archived reply", mid)
    return handled


def _process_public_operator_dms():
    """Deliver queued escalation DMs from the credential-less public chamber to OPERATOR_OPEN_ID."""
    if not PUBLIC_OPERATOR_DM or not os.path.isdir(PUBLIC_OPERATOR_DM) or not OPEN_ID_RE.match(OPERATOR_OPEN_ID):
        return 0
    sent = 0
    for name in sorted(os.listdir(PUBLIC_OPERATOR_DM)):
        path = os.path.join(PUBLIC_OPERATOR_DM, name)
        if not name.endswith(".md") or name.startswith(".") or not (os.path.islink(path) or os.path.isfile(path)):
            continue
        _, parsed_body = parse_reply(path, allow_plain=True)
        body = (parsed_body or "").strip()
        if not body or len(body) > MAX_REPLY_CHARS:
            _move(path, PUBLIC_QUARANTINE)
            continue
        idem = hashlib.sha256((name + "\n" + body).encode()).hexdigest()[:40]
        outcome = _send(_lark("im", "+messages-send", "--user-id", OPERATOR_OPEN_ID,
                              "--markdown=" + body, "--as", "bot", "--format", "json",
                              "--idempotency-key", idem))
        if outcome == "ok":
            _move(path, PUBLIC_ARCHIVE)
            sent += 1
            log("public escalation DM delivered")
    return sent


def process_outbox_once():
    handled = 0
    for route, root in _chambers().items():
        out = os.path.join(root, "messages", "outbox")
        handled += _process_one_outbox(out, os.path.join(out, "archive"), os.path.join(out, "quarantine"),
                                       os.path.join(root, "messages", "inbox"), route)
    if PUBLIC_CHAMBER:
        _process_public_operator_dms()
    return handled


def outbox_loop():
    while True:
        try:
            process_outbox_once()
        except OSError as exc:
            log("outbox error:", type(exc).__name__)
        time.sleep(POLL_SEC)


def main(argv):
    mode = argv[1] if len(argv) > 1 else "run"
    try:
        validate_routes()
    except ValueError as exc:
        print("configuration error:", exc, file=sys.stderr)
        return 2
    if mode == "check":
        print(json.dumps({"routes": list(_chambers()), "trust_tenant": TRUST_TENANT, "profile_set": bool(PROFILE),
                          "bot_name_set": bool(BOT_NAME), "bot_open_id_set": bool(BOT_OPEN_ID),
                          "deadletter_after_sec": DEADLETTER_AFTER_SEC,
                          "context_messages": CONTEXT_MESSAGES,
                          "external_ack": ack_supported()}, indent=1))
        return 0
    _ensure_dirs()
    if mode == "once":
        print("handled", process_outbox_once())
        return 0
    if mode == "outbound":
        outbox_loop()
    if mode == "run":
        threading.Thread(target=consume_loop, daemon=True).start()
        outbox_loop()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
