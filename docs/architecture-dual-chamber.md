# Dual-Chamber Isolation & Production Architecture

This document summarizes the production architecture built on top of `cryo-feishu-bot-starter` for operating one Feishu/Lark bot across **both trusted internal R&D chats and untrusted external/public groups** without leaking internal repositories, host filesystems, or credentials.

## 1. High-Level Architecture

```mermaid
flowchart LR
    U_INT["Internal Group / Internal DM"] -->|WebSocket im.message.receive_v1| CONN["feishu_connector.py (privileged)"]
    U_PUB["External / Public Group"] -->|WebSocket im.message.receive_v1| CONN

    CONN -.->|"Instant Ack Reaction (GoGoGo)"| U_INT
    CONN -.->|"Instant Ack Reaction (GoGoGo)"| U_PUB

    CONN -->|"route=internal (external=False / allowlist)"| IN_INT["Internal Chamber\nmessages/inbox/"]
    CONN -->|"route=public (fail-closed default + chown)"| IN_PUB["Public Chamber\nmessages/inbox/"]

    subgraph INTERNAL["Internal Chamber (privileged / internal user)"]
        IN_INT --> CRYO_INT["Cryochamber Daemon (internal)"]
        CRYO_INT --> AGENT_INT["Internal Agent\n(full docs, repos, bridges)"]
        AGENT_INT --> OUT_INT["messages/outbox/"]
    end

    subgraph PUBLIC["Public Chamber (unprivileged user + systemd Mount Namespace)"]
        IN_PUB --> CRYO_PUB["Cryochamber Daemon (public)\nProtectSystem=strict\nInaccessiblePaths=internal,/root,/mnt/c,/mnt/d"]
        CRYO_PUB --> AGENT_PUB["Public Agent\n(public docs only, zero credentials)"]
        AGENT_PUB --> OUT_PUB["messages/outbox/"]
        AGENT_PUB --> ESC_PUB["messages/operator_dm/"]
    end

    OUT_INT -->|"Append INTERNAL_BOT_SIGNATURE"| CONN
    OUT_PUB -->|"Append PUBLIC_BOT_SIGNATURE"| CONN
    ESC_PUB -->|"Strip frontmatter & DM OPERATOR_OPEN_ID"| CONN
```

## 2. Core Design Pillars

### A. Fail-Closed Dual-Chamber Routing (`connector/feishu_connector.py`)
When `PUBLIC_CHAMBER_DIR` is configured, every inbound message passes through `route_for_event(ev)`:

1. **Explicit overrides first**: `PUBLIC_CHAT_IDS` always routes to `public`; `INTERNAL_CHAT_IDS` routes to `internal`.
2. **Automatic Feishu metadata verification (cached)**:
   - **Group chats**: queries `GET /open-apis/im/v1/chats/{chat_id}` — only `external === false` routes to `internal`.
   - **Direct messages (`p2p`)**: `OPERATOR_OPEN_ID` or verified in-tenant users (`GET /open-apis/contact/v3/users/{open_id}`) route to `internal`.
3. **Fail-closed default**: any unknown, external, or API-lookup-failed chat defaults to `public`.
4. **Per-route automatic signatures**: `deliver()` appends `INTERNAL_BOT_SIGNATURE` for internal replies and `PUBLIC_BOT_SIGNATURE` for public replies (deduplicating if already present).

### B. Three-Layer OS-Level Isolation
Prompt instructions alone cannot stop prompt injection if the agent process can read internal files. We enforce isolation at the OS and kernel layers:

1. **DAC User Isolation**: internal chamber and credentials (`/root/.ssh`, `/root/.lark-cli`, `.secrets`, internal chamber dir) are `chmod 700` owned by the internal user; the public chamber runs as an unprivileged user (`PUBLIC_CHAMBER_USER`, with `_chown_if_public()` transferring inbox file ownership).
2. **Kernel Mount Namespace (`templates/systemd/cryo-public-chamber.service`)**: `ProtectSystem=strict`, `PrivateTmp=true`, `NoNewPrivileges=true`, `ReadWritePaths=<public-chamber> <public-home>/.codex`, and `InaccessiblePaths=<internal-chamber> /root /mnt/c /mnt/d`. Even world-readable Windows WSL2 drives (`/mnt/c`, `/mnt/d`) are completely hidden from the public chamber.
3. **Zero-Credential Escalation Bridge (`scripts/escalate-to-operator.sh`)**: the public chamber holds **zero** Feishu app secrets, SSH keys, or internal API keys. When a public user reports a bug, the public agent writes a ticket to `messages/operator_dm/`; the privileged connector polls `operator_dm/`, strips YAML frontmatter via `parse_reply()`, and delivers it privately to `OPERATOR_OPEN_ID`.
4. **Isolated LLM State**: copy only the minimal model auth file into the public user's home so session history and memory SQLite databases are never shared across chambers.

### C. Responsive UX & Operational Hardening
- **Instant Emoji Ack Reaction (`FEISHU_ACK_REACTION_EMOJI`)**: right after claiming an inbound message, the connector spawns a non-blocking daemon thread calling `lark-cli im reactions create` (e.g. `GoGoGo` for Feishu's "冲!" reaction) so users get immediate visual confirmation that the bot has started working.
- **`lark-cli >= 1.0` Event Stream Keep-Open**: `event consume` treats `stdin=DEVNULL` as a graceful shutdown signal; the connector holds `stdin=subprocess.PIPE` open for the child's lifetime.
- **Proxy-Bypass Media & Attachment Helpers**: `scripts/feishu-send-image.sh` and `scripts/feishu-download-attachment.sh` bypass local HTTP/SOCKS proxies (`LARK_CLI_NO_PROXY=1`, unsetting `HTTP_PROXY`/`HTTPS_PROXY`) so Feishu API/CDN uploads and downloads succeed on machines that route LLM traffic through a local proxy, with automatic SHA-256 verification.
- **Windows WSL2 24/7 Keep-Alive (`templates/windows/install-wsl2-keepalive.ps1`)**: prevents WSL2's idle VM auto-shutdown from terminating background `systemd` bot services when no interactive terminal is attached.
- **Multi-Tier Model Wrapper with Proxy Split (`templates/scripts/codex-cryo-wrapper.sh`)**: supports configurable model/effort tiers (`CRYO_CODEX_MODEL`, `CRYO_CODEX_EFFORT`, `CRYO_CODEX_SANDBOX`) and routes LLM API calls through an optional local proxy (`LLM_HTTP_PROXY`) while keeping Feishu/Lark traffic direct (`NO_PROXY` + `LARK_CLI_NO_PROXY=1`).
- **Continuous Lesson Recording (`scripts/record-lesson.sh`)**: lets the agent append field-tested troubleshooting lessons as `candidate` entries into a local markdown knowledge log and optionally DM the operator for promotion to `verified`.
