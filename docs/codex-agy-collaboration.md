# Codex + Antigravity Collaboration Protocol (Hub-and-Spoke)

This guide describes how to let **Codex** (running inside the trusted internal Cryochamber) and **Antigravity CLI (`agy`)** collaborate on architecture, multimodal review, and engineering execution without infinite loops, chat spam, or file write conflicts.

> **Security boundary**: `scripts/consult-agy.sh` belongs **only in the trusted internal chamber**. Never install `agy` or expose this script inside an isolated public chamber.

## 1. Division of Strengths

| Agent | Best Used For | Default Execution Mode |
| --- | --- | --- |
| **Codex** (`codex exec`) | Implementing code & tests, debugging, running CLI/simulation/CAD pipelines, verifying regressions | Primary single writer & Feishu reply coordinator |
| **Antigravity** (`agy -p`) | Architecture trade-offs, multimodal visual QC (screenshots, renders, UI), long-doc synthesis, independent code/result review | Read-only advisor/reviewer (`--mode plan`) via `scripts/consult-agy.sh` |

## 2. Three Iron Rules

1. **Single Writer**: Only one agent edits files or runs mutating commands for a given task at any moment. `consult-agy.sh` defaults to `--exec-mode plan` (read-only) so Antigravity never races with Codex.
2. **Bounded Rounds (Max 3)**: Every consultation requires `--task-id` and `--round` (default cap `--max-rounds 3`). Calls with `--round > --max-rounds` fail closed (`exit 3`) to prevent infinite agent ping-pong.
   - **Round 1 (`design` / `vision`)**: Codex presents the goal/context; Antigravity proposes a design or visual critique.
   - **Round 2 (`debate`, optional)**: Codex challenges constraints or implements the agreed plan and collects test/render evidence.
   - **Round 3 (`review`)**: Codex sends the diff/evidence to Antigravity for an independent `APPROVE` / `CHANGES_REQUESTED` verdict.
3. **Unified Feishu Output + Full Audit Trail**: Every round is appended to `work/<task-id>/COLLAB.md`. The Feishu chat receives **one** concise summary (Decision, Key Discussion/Disagreements, and Verified Result) rather than raw back-and-forth chatter.

## 3. Quick Usage

```bash
# Round 1: Ask Antigravity for architecture advice
printf '%s\n' "We need to add rate-limiting to feishu_connector.py. Should we use token-bucket per chat or global?" \
  | scripts/consult-agy.sh --task-id rate-limit-01 --mode design --round 1 --stdin

# Round 3: Independent review after Codex implements and runs tests
{
  echo "Git diff:"
  git diff --stat
  echo "Test output: 26/26 PASS"
} | scripts/consult-agy.sh --task-id rate-limit-01 --mode review --round 3 --stdin
```

## 4. Setup on Linux / WSL2

```bash
# Install Antigravity CLI (set HTTP_PROXY/HTTPS_PROXY first if your host requires a proxy)
curl -fsSL https://antigravity.google/cli/install.sh | bash
~/.local/bin/agy --version
# Authenticate once interactively
~/.local/bin/agy
```
