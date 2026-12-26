# Cryo Feishu Bot Starter

Connect one Feishu bot to Cryochamber. The connector receives direct messages and group mentions, queues them for an agent, and delivers replies to the source message.

**Choose your audience before connecting.** The default single chamber is for trusted users only. For mixed audiences, set up [separate public, internal and optional project chambers](docs/architecture-dual-chamber.md). Unmatched chats then go to the public worker. Each worker can use its own model, knowledge directory, outbox and signature.

**Upgrading an existing bot?** Drain old queues first. Multi-chamber replies now require a matching source receipt, and automatic tenant routing is opt-in. See [migration steps](docs/architecture-dual-chamber.md#reply-verification-and-migration).

## Quickstart

Prerequisites: Linux, Bash, Git, Python 3.10+, Rust/Cargo, Node.js/npm, [Cryochamber v0.2.6](https://github.com/GiggleLiu/cryochamber), and [lark-cli](https://github.com/larksuite/cli). The Feishu app must be published, have bot capability, subscribe to `im.message.receive_v1`, and have the minimum scopes in [Feishu routing](docs/feishu-routing.md).

```bash
cargo install --git https://github.com/GiggleLiu/cryochamber \
  --tag v0.2.6 --locked
npx @larksuite/cli@latest install
cryo --version && cryo-agent --version && lark-cli --version
```

```bash
git clone https://github.com/Skyzuo9/cryo-feishu-bot-starter.git my-feishu-agent
cd my-feishu-agent
umask 077
cp .env.example .env
chmod 600 .env
# Replace every REPLACE_WITH_* value; quote values containing spaces.
```

Before using credentials or network, run the deterministic fake-only smoke and full tests:

```bash
scripts/smoke-test.sh
python3 -m unittest discover -s tests -v
python3 scripts/secret-scan.py
```

The smoke queues an exact-ID reply, delivers it only to recording fakes, and proves proactive `DRY_RUN=1` does not invoke even the fake CLI.

Configure the app without exposing its secret in argv or stdout:

```bash
read -rsp 'Feishu app secret: ' LARK_APP_SECRET; printf '\n'
printf '%s' "$LARK_APP_SECRET" | lark-cli config init \
  --name REPLACE_WITH_LARK_PROFILE_NAME \
  --app-id REPLACE_WITH_FEISHU_APP_ID --app-secret-stdin --brand feishu
unset LARK_APP_SECRET
lark-cli --profile REPLACE_WITH_LARK_PROFILE_NAME whoami
```

Bot identity comes from the app credentials and bot scopes; it must not run
`auth login`. Only add user OAuth when a deliberate user-only message operation
requires it. Start the least-privilege split flow, then generate a QR image at a
relative path from the returned `verification_url`:

```bash
lark-cli --profile REPLACE_WITH_LARK_PROFILE_NAME auth login \
  --scope "im:message.send_as_user im:message" --no-wait --json
lark-cli auth qrcode '<verification_url>' --output auth-qr.png
```

Show the URL and QR image to the user. Only after they confirm authorization,
complete the flow in a later step, then remove the QR image. Do not save or log
the `device_code`:

```bash
lark-cli --profile REPLACE_WITH_LARK_PROFILE_NAME auth login \
  --device-code '<device_code>'
rm -f auth-qr.png
```

Install/start the chamber, then run the connector manually or from a supplied supervisor template:

```bash
# Single trusted chamber, terminal 1
cryo init --agent codex
cryo start --agent codex

# Connector, terminal 2 in the same directory
set -a; . ./.env; set +a
python3 connector/feishu_connector.py check && python3 connector/feishu_connector.py run
```

## Architecture

```text
Feishu event websocket              exact reply outbox (feishu-reply.sh)
          │                                 │
          ▼                                 ▼
 lark-cli --as bot ──► connector ──► messages/inbox ──► triage session (fast)
                           ▲         (+ mentions/ctx/          │
                           │          exact reply hint)        ├──► tmux worker (strong model)
                           └──── ledger / ack / quarantine ◄───┘         └─► RESULT.md + log
operator status: agent ──► proactive-post.sh --user ──► operator DM
```

Every inbound Feishu inbox file carries exact IDs (`feishu_chat_id`, `feishu_message_id`), resolved `@` mentions (`<at user_id="open_id">Name</at>` mapping), and the exact `scripts/feishu-reply.sh` command hint. Setting `FEISHU_CONTEXT_MESSAGES` (default `0`, opt-in up to `50`) adds best-effort thread, recent-chat, and quoted-parent excerpts via `lark-cli` when read scopes are granted.

Public Cryochamber v0.2.6 does **not** provide `external-ack`; the connector probes `cryo-agent external-ack --help` and skips that step when absent. There is no inbound polling fallback and no bot-created/own-thread routing. Thread metadata and context excerpts are preserved only for comprehension while every reply remains tied to its exact source message.

```text
.
├── connector/feishu_connector.py    websocket + context injection + exact-reply reference
├── scripts/                         reply/status wrappers, layout client, env loader, smoke, scans
├── templates/                       systemd, supervisord, cron, SSH, station-groups policy
├── tests/                           hermetic fakes and contracts
├── docs/                            deployment, prompt, layout workflow, and operating details
└── messages/{inbox,outbox}/         local handoff directories
```

## Session contract

```text
claim & fast first reply → orient → work / offload → record → TODO → hibernate
```

- **Fast first reply:** right after claiming inbox messages (before deep exploration), answer within 2 quick tool calls or immediately send a short receipt + ETA via `scripts/feishu-reply.sh`.
- **Heavy-task async offload:** keep the primary session responsive; offload complex or >20-minute work to a named `tmux` worker running a stronger model that writes `work/<task-id>/RESULT.md` + log, then verify independently on follow-up and close the session.
- **Channel separation:** reply to each Feishu item with its own `feishu_chat_id` + `feishu_message_id` (never `cryo-agent send`). Route progress and wake notes to the operator DM (`scripts/proactive-post.sh --user`). With no user message, remain silent unless an operator alert is actionable. At 20 minutes, checkpoint, leave one bounded continuation TODO, then hibernate.

## Detailed guides

- [Routing, worker isolation and local knowledge search](docs/architecture-dual-chamber.md)
- [Stateless layout proposal & CAS approval workflow](docs/layout-proposal-workflow.md)
- [Codex + Antigravity bounded collaboration protocol](docs/codex-agy-collaboration.md)
- [Setup and service templates](docs/setup-guide.md)
- [Feishu app, identities, scopes, and routing](docs/feishu-routing.md)
- [Sanitized prompt template](docs/sanitized-prompt.md)
- [Lifecycle runbook](docs/cryochamber-runbook.md)
- [Token migration, rotation, backup, and restore](docs/credentials.md)
- [SSH migration](docs/ssh-migration.md)
- [Bounded operations, recovery, upgrade, and rollback](docs/operations.md)
- [Capability matrix and security checklist](docs/security.md)
- [Pre-publication redaction checklist](docs/redaction-checklist.md)

License: MIT.
