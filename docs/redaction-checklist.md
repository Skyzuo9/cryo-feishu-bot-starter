# Publishing a sanitized change

Start with an isolated checkout and synthetic fixtures. Recreate the behavior
from an allowlist of settings. Keep production files outside the checkout.

1. Check the destination and branch. Inspect filenames, author email, commit
   messages, deleted lines, links, private hostnames, model endpoints and
   signatures. Use a public or GitHub no-reply address for public commits.
2. Stage named files only. Inspect the entire staged patch locally. Run both
   scans. The first checks tracked and non-ignored files in the checkout. The
   second reads every indexed blob, including forced additions and content
   obscured by subsequent edits.
3. Run the offline tests. Review the exact commits that would be pushed.
   A clean final snapshot cannot remove a secret from a previous commit.

```bash
git remote -v
git status --short
git diff --cached --check
git diff --cached
python3 scripts/secret-scan.py
python3 scripts/secret-scan.py --staged
scripts/smoke-test.sh
python3 -m unittest discover -s tests
```

The scanner flags common credential formats, real-looking Feishu IDs, private
links, home paths, private network addresses and runtime files. It rejects
binary, non-UTF-8, symlink and unmerged entries. It cannot identify every
private name or determine whether free-form text may be published. It does
not scan past commits, ignored local files or remote branches. Treat findings
and filenames as private. Never include a real credential in a test.

Keep local environment files, app profiles, auth QR images, message queues,
operator tickets, attachments, model transcripts, knowledge, prompts, logs,
state, backups and service overrides out of Git. If a credential was exposed,
revoke or rotate it promptly and review affected history and logs privately.
