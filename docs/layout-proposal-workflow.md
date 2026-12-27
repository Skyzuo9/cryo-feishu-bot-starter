# Stateless Layout Proposal & CAS Approval Workflow

This optional module integrates a Feishu bot with an external, stateless
**Layout Engine** (or any structured geometry/planning compute service) while
enforcing strict credential isolation, fail-closed per-group permissions,
raw engineering asset protection, and optimistic-lock (CAS) approval.

## Architecture & Credential Boundary

```text
Feishu group message
        │
        ▼
  Cryo Feishu Bot ──► scripts/layout/run-proposal.sh (proposal_cli.py)
        │                     │
        │                     ├── POST /v1/proposals          (202 + job_id)
        │                     ├── GET  /v1/proposals/{job_id} (immutable proposal_sha256)
        │                     └── GET  /v1/proposals/{job_id}/artifacts/before_after.png
        │                     ▼
        │            External Layout Engine
        │         (stateless, ZERO Feishu credentials,
        │          NEVER writes to master records)
        │
        ├──► Review card + Before/After PNG + read-only 3D preview URL
        │    (raw CAD/3D originals blocked at bot boundary)
        │
        ▼
Approver quotes review card: `confirm <8hex>` (or `确认 <8hex>`)
        │
        ▼
  scripts/layout/confirm-proposal.sh (confirm-proposal.py)
        └── 8-gate check + CAS base_snapshot_sha256 + atomic approval ledger
```

Key separation principles:

1. **Zero LLM coordinate hand-calculation:** The agent never invents layout
   coordinates or constraint pass/fail metrics in free text. All validation and
   derivation calls go through `scripts/layout/run-proposal.sh`.
2. **Zero Feishu credentials in the compute engine:** The external Layout Engine
   only receives structured JSON payloads and returns immutable snapshots
   (`proposal_sha256`, `base_snapshot_sha256`, `status`, `publishable`,
   `metrics`, `violations`, and a read-only PNG preview). It holds no Feishu
   app secrets, no user tokens, and never writes to upstream databases.
3. **Immutable snapshots:** Because multi-threaded solvers are not guaranteed
   to reproduce identical solutions on re-runs, every proposal is addressed by
   its content digest (`proposal_sha256`). Approval always binds to that exact
   immutable snapshot.

## Per-Group Fail-Closed Configuration

Copy `templates/config/station-groups.example.yaml` to a local, untracked
config path (for example `config/station-groups.yaml`) and set
`STATION_GROUPS_CONFIG`:

- **Unregistered chats are rejected** (`fail-closed`).
- **Strict boolean parsing:** `write_enabled`, `dry_run`, and
  `allow_raw_asset_export` must be real YAML/JSON booleans (`true` / `false`),
  never quoted strings like `"false"`.
- **Station consistency:** Group `station_id` is verified against the request
  payload `station_id`, `layout_ir.workcell_meta.workcell_id` (against
  `station_id` + `allowed_workcell_ids`), the engine response, and again at
  confirmation time (`STATION_REBOUND` invalidates stale proposals after a
  group is reassigned).
- **Mode allowlist:** Only `validate` and `derive` are enabled by default;
  `from_scratch` is blocked unless explicitly allowlisted.
- **Raw asset leak guard:** Before any artifact is downloaded or delivered to
  a group, `proposal_cli.py` parses URLs and inspects **all** filename suffixes
  (catching query strings and wrapped suffixes like `.step.bak` or `.glb.zip`)
  to block `.step`, `.stp`, `.x_t`, `.x_b`, `.sldprt`, `.sldasm`, `.glb`,
  `.gltf`, `.usd`, `.usda`, `.usdc`, `.usdz`, `.blend`, and `.stl`. Preview
  downloads also require the exact `/v1/proposals/{job_id}/artifacts/before_after.png`
  path, `image/png` Content-Type, and valid PNG magic bytes.
- **Atomic hourly rate limit:** `proposal_cli.py` reserves a per-chat hourly
  card slot under `fcntl.flock` before sending and rolls the slot back if
  Feishu delivery fails.
- **Python stdlib friendly:** Supports `.json` natively and `.yaml`/`.yml` via
  PyYAML when installed, with a strict stdlib YAML subset fallback when PyYAML
  is absent.

## 8-Gate Exact-Quote Confirmation (`confirm-proposal.sh`)

Each unique proposal snapshot automatically receives a per-station human label
(`V1`, `V2`, `V3`, ...) while the backend continues to index and lock on the
full `proposal_sha256`.

To approve a `READY` (`publishable=true`) proposal, an authorized approver
quotes the exact **delivered review card** (not the preview image or original
request message) and replies with a single line:

```text
confirm V3    # or: 确认 V3 / confirm <8-hex> / 确认 <8-hex>
```

`scripts/layout/confirm-proposal.sh` enforces 8 gates before recording approval:

1. **Single-line exact syntax & quote match:** Rejects newlines, extra clauses,
   or mismatched `--quoted-proposal-id`.
2. **Fail-closed group config & strict booleans:** Rejects unregistered chats
   or malformed configs.
3. **Authorized approver:** `sender_open_id` must appear in `approver_open_ids`.
4. **Full-SHA index & strict card-only quote binding:** Proposal records store
   separate `review_card_message_id`, `preview_image_message_id`, and
   `source_message_id`. Quoting the preview image or original request message
   is explicitly rejected with actionable user guidance; prefix collisions fail
   closed with `AMBIGUOUS_PROPOSAL_PREFIX` unless disambiguated with
   `--quoted-message-id`.
5. **Station rebind guard:** Rejects proposals whose `station_id` no longer
   matches the group's current binding (`STATION_REBOUND`).
6. **No dry-run write promotion:** Proposals created in `--dry-run` / unsent
   mode can never enter `APPROVED_PENDING_WRITER` when `write_enabled: true`
   (`UNSENT_OR_DRYRUN_PROPOSAL`).
7. **Publishable gate, immutable TTL & CAS lock:** Requires `status == READY`
   and `publishable == true`, preserves original `created_epoch` across replays
   so expired proposals cannot renew TTL, and checks `current_base_sha` against
   `base_snapshot_sha256` (exit code `5`, `CAS_BASE_MISMATCH` on drift).
8. **Cross-process atomic approval ledger:** Serializes writes under
   `fcntl.flock` + atomic rename so concurrent approvals produce exactly one
   fresh record (`DRY_RUN_APPROVED` or `APPROVED_PENDING_WRITER`) and clean
   idempotent replays thereafter.

## Container & Shared-Volume Portability (`scripts/lib/env-loader.sh`)

`scripts/lib/env-loader.sh` separates immutable application code from mutable
runtime directories so the same scripts run unchanged across bare-metal hosts,
WSL2, and read-only containers backed by a shared volume:

| Variable | Role | Default |
| --- | --- | --- |
| `BOT_ROOT` | Immutable code/script directory | Repository root |
| `BOT_DATA_ROOT` | Persistent mutable root (e.g. mounted volume) | `${CHAMBER_DIR:-$BOT_ROOT}` |
| `BOT_WORK_DIR` | Generated cards, PNG previews, job artifacts | `$BOT_DATA_ROOT/work` |
| `BOT_STATE_DIR` | Rate-limit, proposal index, approval ledgers | `$BOT_DATA_ROOT/state` |
| `FEISHU_OUTBOX_DIR` | Exact-reply outbox queue | `$BOT_DATA_ROOT/messages/outbox` |
| `STATION_GROUPS_CONFIG` | Local per-group isolation policy file | `$BOT_ROOT/config/station-groups.yaml` |
| `LAYOUT_ENGINE_URL` | Stateless Layout Engine HTTP base URL | `http://127.0.0.1:8780` |
| `WORKCELL_PREVIEW_URL` | Optional read-only 3D viewer base URL | *(empty)* |

Caller-provided environment variables always take precedence over `$BOT_ROOT/.env`,
and setting `BOT_SKIP_DOTENV=1` disables `.env` sourcing completely for strict
container or test isolation.

## Immediate Worker Completion Notification (`scripts/run-worker.sh`)

When offloading a 2–15 minute job to a background `tmux` worker, wrap the
command with `scripts/run-worker.sh` so the user receives an exact-ID Feishu
notification within seconds of exit instead of waiting for a 20-minute
hibernation wake-up:

```bash
scripts/run-worker.sh \
  --task-id layout-v3 \
  --chat oc_REPLACE_WITH_CANARY_CHAT_ID \
  --message om_REPLACE_WITH_SOURCE_MESSAGE_ID \
  --sender ou_REPLACE_WITH_APPROVER_OPEN_ID \
  --title "Station Alpha layout check" \
  -- <worker command ...>
```

On exit, `scripts/worker-complete.py` records the real process exit code in
`work/<task-id>/STATE.json`, checks that `RESULT.md` exists, is non-empty, and
is fresher than the task start time (`RESULT_STALE` guard), and immediately
queues an idempotent exact-ID reply via `scripts/feishu-reply.sh`.

## Example Commands

```bash
# 1. Dry-run a layout proposal (validates policy, fetches PNG, renders card, no Feishu send)
scripts/layout/run-proposal.sh \
  --chat oc_REPLACE_WITH_CANARY_CHAT_ID \
  --input /path/to/proposal-request.json \
  --config config/station-groups.yaml \
  --dry-run

# 2. Send review card + Before/After PNG reply to an exact source message
scripts/layout/run-proposal.sh \
  --chat oc_REPLACE_WITH_CANARY_CHAT_ID \
  --message om_REPLACE_WITH_SOURCE_MESSAGE_ID \
  --input /path/to/proposal-request.json \
  --config config/station-groups.yaml \
  --send

# 3. Process an approver's exact-quote confirmation with CAS check
scripts/layout/confirm-proposal.sh \
  --chat oc_REPLACE_WITH_CANARY_CHAT_ID \
  --sender ou_REPLACE_WITH_APPROVER_OPEN_ID \
  --text "confirm a1b2c3d4" \
  --quoted-proposal-id a1b2c3d4 \
  --quoted-message-id om_REPLACE_WITH_CARD_MESSAGE_ID \
  --current-base-sha REPLACE_WITH_CURRENT_BASE_SHA256 \
  --config config/station-groups.yaml
```
