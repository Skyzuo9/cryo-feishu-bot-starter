# One bot, separate workspaces

A **chamber** is a Cryochamber working directory with its own agent, inbox,
outbox, notes and execution policy. One connector holds the Feishu bot profile.
Only that connector consumes events and delivers queued replies.

```mermaid
flowchart LR
    F[Feishu] -->|event| C[Connector]
    C -->|trusted chats| I[Internal]
    C -->|explicit project chats| P[Project]
    C -->|other chats| U[Public]
    I -->|outbox| V[Check source receipt]
    P -->|outbox| V
    U -->|outbox| V
    V -->|match| C
    V -->|mismatch| Q[Quarantine]
    U -->|operator_dm| C
    C -->|reply or fixed operator DM| F
```

## Choose a routing policy

| Mode | Connector configuration | Destination for unmatched messages |
| --- | --- | --- |
| Single | Leave extra directories, users and chat lists empty | Internal. Use only where all participants are trusted. |
| Dual | Add a separate `PUBLIC_CHAMBER_DIR` and list trusted chats in `INTERNAL_CHAT_IDS` | Public |
| Three chambers | Add both `PROJECT_CHAMBER_DIR` and `PROJECT_CHAT_IDS` to the dual configuration | Public |

All modes accept direct messages and group mentions. In multi-chamber mode,
lists take precedence over sender metadata. A direct message from
`OPERATOR_OPEN_ID` goes to the internal chamber unless explicitly listed
elsewhere. Use `PUBLIC_CHAT_IDS` to keep specific conversations public.

The connector rejects overlapping lists, incomplete project settings, nested
chamber roots and symlinked queue directories at startup. It never infers a
project from a display name, keyword, mention or previous conversation.

### Example for three chambers

Set the following in the connector's private environment. Replace the paths
and synthetic IDs locally. Never share the connector environment with a worker.

```dotenv
PUBLIC_CHAMBER_DIR=/srv/example/public
PROJECT_CHAMBER_DIR=/srv/example/project
INTERNAL_CHAT_IDS=oc_ExampleTeam
PUBLIC_CHAT_IDS=oc_ExampleGuests
PROJECT_CHAT_IDS=oc_ExampleProject,oc_ExampleReview
PROJECT_BOT_SIGNATURE="Project helper"
FEISHU_TRUST_TENANT=0
FEISHU_CONTEXT_MESSAGES=10
FEISHU_ACK_REACTION_EMOJI=GoGoGo
```

Context is optional and defaults to zero. Enable it only where the bot may
read recent messages. The reaction confirms intake only. Keep the fallback
`BOT_SIGNATURE` suitable for public display. Route-specific signatures override it.

**Upgrading from automatic routing.** Unknown chats now stay public by default.
To restore tenant lookup, set `FEISHU_TRUST_TENANT=1` only if every tenant
member may access the internal worker. In that mode the connector checks
group metadata for `external=false` or a matching directory user for direct
messages. A failed lookup stays public. Decisions are checked on each event.

## Protect the handoff

1. Pre-create separate chamber roots and `messages/{inbox,outbox}`, with
   `archive` and `quarantine` under each outbox. Also create
   `messages/operator_dm` in the public chamber. Keep the connector's state,
   profile, environment, executable and service definitions outside worker
   access. Use a single connector process per profile.
2. Use separate unprivileged accounts and isolated homes. An administrator
   must protect the queue directories and their parents against replacement.
   Give each worker access only to its queues, local notes and reviewed tools.
   Ensure the connector can read worker-created mode-0600 replies and move
   them to the correct archive. For separate accounts, configure
   `PUBLIC_CHAMBER_USER` and `PROJECT_CHAMBER_USER` for inbound file ownership.
   The connector needs permission to transfer ownership. A blank user keeps
   the connector as owner. Verify both directions with synthetic files under
   the actual service accounts before connecting to Feishu.
3. Render the [connector](../templates/systemd/feishu-connector.service),
   [public](../templates/systemd/cryo-public-chamber.service) and optional
   [project](../templates/systemd/cryo-project-chamber.service) units.
   Enable the applicable queue write paths and hide the project root from
   the public unit. Adapt the filesystem rules to your mount layout. The
   service examples alone cannot establish file permissions or prevent
   arbitrary network access.
4. Install only the required helpers in each worker. Run
   `scripts/feishu-reply.sh` in that worker's directory. The public escalation
   helper submits a separate ticket to a fixed operator. Treat ticket text
   as untrusted. Keep direct-send tools, privileged bridges, SSH keys,
   private prompts and internal knowledge out of the public chamber.

### Reply verification and migration

The connector records a digest of the source message ID, chat ID and chamber
in its private `seen/` directory. In multi-chamber mode, a missing or mismatched
receipt sends the outbox item to quarantine before any send, fallback or
acknowledgement. The delivery ledger still deduplicates identical replies.
When available, `external-ack` runs from the originating chamber directory.
Single-chamber mode retains compatibility with manually queued replies.

**Before upgrading**, drain verified replies on the previous version. Preserve
the old state and back up pending items. Old `seen` markers lack routing data,
so pending multi-chamber replies from that version will be quarantined. Inspect
them individually against their original messages. Never fabricate receipts
or replay an ambiguous delivery. When changing trust boundaries, review
outstanding receipts and drain queues before reassigning chats.

## Agent settings and knowledge

Copy the [Codex wrapper](../templates/scripts/codex-cryo-wrapper.sh) to
`scripts/` inside each chamber and set its absolute path as the local
`cryo.toml` agent. The wrapper pins the outbox to that directory. Configure
the worker service independently.

| Setting | Effect |
| --- | --- |
| `CRYO_ROUTE` | `internal` (default), `public` or `project` |
| `CRYO_CODEX_MODEL`, `CRYO_CODEX_EFFORT` | Optional model, effort defaults to `high` |
| `PROJECT_CODEX_MODEL`, `PROJECT_CODEX_EFFORT` | Project overrides |
| `PUBLIC_CODEX_MODEL`, `PUBLIC_CODEX_EFFORT` | Public overrides |
| `CRYO_CODEX_SANDBOX` | `workspace-write` or `read-only`. Read-only agents need a separate writer to enqueue replies. |
| `LLM_HTTP_PROXY`, `LLM_HTTPS_PROXY`, `LLM_NO_PROXY` | Optional proxy settings. There is no automatic direct fallback on failure. |

Keep each worker's reviewed Markdown in its own ignored `knowledge/` directory.
Run `python3 scripts/search-kb.py "release procedure" --limit 5` to search
literal text locally. The helper skips hidden entries, links and files over
1 MiB, and emits bounded excerpts. Only install the helper inside the intended
chamber. Keep its input directory read-only to workers. Review every excerpt
before sharing it. Candidate notes from `scripts/record-lesson.sh` stay outside
the searchable collection until reviewed.
