#!/usr/bin/env python3
"""Check candidate public files. Never print matched values or private filenames."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\..*)?|[^/]+\.env|\.ssh|\.codex|\.lark-cli|\.secrets|\.connector|\.cryo|"
    r"state|work|knowledge|backups|attachments|logs|messages|auth[^/]*\.json|auth-qr[^/]*|"
    r"id_(?:rsa|ed25519)[^/]*|cryo\.toml|prompt\.md|plan\.md|lessons-learned\.md)(?:/|$)|"
    r"\.(?:pem|key|p12|pfx|log|jsonl|sqlite\w*|db|bak|tar(?:\.gz)?|zip)$"
)
ALLOWED = {".env.example", "messages/inbox/.gitkeep", "messages/outbox/.gitkeep"}
PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    "api-key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    "aws-access-key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "github-token": re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{30,}"),
    "slack-token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}"),
    "bearer-token": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    "assigned-secret": re.compile(
        r"""(?i)\b(?:[\w-]*[_-])?(?:token|secret|password|access[_-]?key|api[_-]?key|device_code|cookie)"""
        r"""["']?\s*[:=]\s*["']?(?!REPLACE_WITH_|re\.compile\()[A-Za-z0-9._~+/=-]{8,}"""
    ),
    "feishu-id": re.compile(r"\b(?:ou|oc|om|omt|on|cli|tenant|file|img)_(?!REPLACE_WITH_)[A-Za-z0-9_-]{16,}"),
    "private-link": re.compile(
        r"(?i)https?://(?:[^/\s]+@|[\w.-]+\.(?:feishu\.cn|larksuite\.com)/(?:docx?|wiki|sheets|base|drive|open-apis/bot/v2/hook)/)"
        r"|[?&](?:x-amz-signature|signature|access_token|x-tos-signature|token)="
    ),
    "private-address": re.compile(r"\b(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b"),
    "local-home-path": re.compile(r"(?i)(?:/(?:home|Users)/|[a-z]:[\\/]+Users[\\/]+)[\w.-]+[\\/]"),
}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL)


def candidates(staged):
    if staged:
        # Read the exact Git blobs, even when an unstaged edit hides a staged secret.
        for entry in git("ls-files", "--stage", "-z").split(b"\0"):
            if entry:
                meta, name = entry.split(b"\t", 1)
                mode, oid, stage = meta.split()
                if stage != b"0" or mode not in (b"100644", b"100755"):
                    yield os.fsdecode(name), None
                else:
                    yield os.fsdecode(name), git("cat-file", "blob", oid.decode())
    else:
        for raw in git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0"):
            if raw:
                name = os.fsdecode(raw)
                path = ROOT / name
                if path.is_symlink():
                    yield name, None
                elif path.exists():
                    yield name, path.read_bytes()


def findings(name, data):
    if (PRIVATE.search(name) and name not in ALLOWED) or any(p.search(name) for p in PATTERNS.values()):
        yield "<private path>", 0, "private-path"
        return
    if data is None or b"\0" in data:
        yield name, 0, "binary-or-unsupported-entry"
        return
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeError:
        yield name, 0, "non-utf8"
        return
    for number, line in enumerate(lines, 1):
        for label, pattern in PATTERNS.items():
            if pattern.search(line):
                yield name, number, label


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="check the entire index instead of checkout files")
    args = parser.parse_args()
    count = hits = 0
    try:
        for name, data in candidates(args.staged):
            count += 1
            for path, number, label in findings(name, data):
                print(f"{path!r}:{number}: {label}")
                hits += 1
    except (OSError, subprocess.CalledProcessError):
        print("secret-scan: unable to read checkout or index", file=sys.stderr)
        return 2
    print(f"secret-scan: files={count} hits={hits}")
    return int(bool(hits) or not count)


if __name__ == "__main__":
    sys.exit(main())
