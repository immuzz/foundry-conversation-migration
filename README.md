# Foundry Conversation Migration

**You can move agent conversation history between Microsoft Foundry projects, environments,
and regions today.** There is no import endpoint, but you don't need one. This repo is a
small tool that does it, plus the evidence that it actually works.

```bash
python foundry_conv_migrate.py export --endpoint <source> --all --out history.json
python foundry_conv_migrate.py import --endpoint <target> --in history.json --map idmap.json
python foundry_conv_migrate.py verify --endpoint <target> --in history.json --map idmap.json
```

That's it. Python 3.10+, Azure CLI, no third-party packages.

---

## The two questions everyone asks first

**"If I write a user message into a conversation, won't the model just generate a new
assistant reply? How do I import the *assistant* messages?"**

It won't, and you import them by simply writing them. Adding items to a conversation does
**not** invoke a model — `conversations.create` and `conversations.items.create` are
storage writes. Only `responses.create` runs inference. So an assistant turn round-trips
verbatim:

```jsonc
POST {endpoint}/openai/v1/conversations
{
  "items": [
    { "type": "message", "role": "user",
      "content": [{ "type": "input_text",  "text": "What is the capital of France?" }] },
    { "type": "message", "role": "assistant",
      "content": [{ "type": "output_text", "text": "Paris.", "annotations": [] }] }
  ]
}
```

Read it back and you get `"role": "assistant"`, `"status": "completed"`, your exact text.
No model call. No tokens billed.

**"Can I then attach a different copy of the agent to that imported conversation?"**

Yes. The agent isn't stored on the conversation — it's bound per request. Point
`responses.create` at the imported conversation with any `agent_reference` and it picks up
the history as context.

---

## Proof it works

A real run across two regions, not a thought experiment:

| Step | Result |
|---|---|
| Seeded a `gpt-5-mini` prompt agent in **East US 2**, 6 real turns | 20 stored items |
| Exported via the public API | 20 items, chronological, paginated |
| Imported into a **Sweden Central** project | 12 items replayed |
| Bound a *different copy of the same agent* in Sweden Central | recalled the migrated history |

Asked what it had recommended, the target-region agent answered:

> "I recommended staying in Baixa/Chiado and taking a day trip to Sintra."

That agent had never said it. Every word came from imported assistant items.

Full request/response transcripts: [docs/verification-log.md](docs/verification-log.md).

---

## What you get

| Capability | |
|---|---|
| Export conversations and all their items | ✅ |
| Import them into another project | ✅ |
| Import assistant-role turns verbatim, with no inference and no billing | ✅ |
| Preserve user, assistant, and tool roles | ✅ |
| Migrate across regions | ✅ |
| Migrate across environments (staging → prod) | ✅ |
| Re-associate history with a different copy of the same agent | ✅ |
| Automatic pagination and batching | ✅ |
| Verify the target matches the source | ✅ |

### Covering the common customer scenarios

**Multi-region: replicate history to another region for another copy of the same agent.**
Works. Verified East US 2 → Sweden Central. Run it on a schedule and reconcile through the
generated `idmap.json`.

**Copy history between environments (staging → prod).** Works, same mechanism, and this is
the easier case — environment promotion is a deliberate one-time event, so the caveats
below barely bite.

---

## Quickstart

```bash
az login
az account set --subscription <your-sub>

# 1. Export everything from the source project
python foundry_conv_migrate.py export \
    --endpoint https://<src>.services.ai.azure.com/api/projects/<proj> \
    --all --out history.json

# 2. Replay into the target project (a different region is fine)
python foundry_conv_migrate.py import \
    --endpoint https://<dst>.services.ai.azure.com/api/projects/<proj> \
    --in history.json --map idmap.json

# 3. Confirm the target matches the source
python foundry_conv_migrate.py verify \
    --endpoint https://<dst>.services.ai.azure.com/api/projects/<proj> \
    --in history.json --map idmap.json
```

`idmap.json` records `source_id → target_id` for every conversation. Keep it — since IDs
are regenerated, it's your only link back to the original.

Auth uses `az account get-access-token --scope https://ai.azure.com/.default`, or set
`FOUNDRY_TOKEN` directly for CI. You need **Azure AI Developer** or equivalent data-plane
access on both projects.

### Try it end to end yourself

```powershell
# stands up two Foundry projects in two regions
powershell -ExecutionPolicy Bypass -File provision.ps1

# seeds a real agent conversation in the source project
python seed_history.py --endpoint <source-endpoint> --model gpt-5-mini --turns 6
```

`.github/workflows/e2e.yml` runs the whole flow unattended using Azure OIDC — no stored
secrets. There's also an offline suite that needs no Azure at all:

```bash
python tests/test_mapping.py             # item-mapping assertions
python tests/mock_foundry.py 8099 503 &  # local stand-in enforcing the real server rules
FOUNDRY_TOKEN=mock python foundry_conv_migrate.py export \
    --endpoint http://127.0.0.1:8099 --all --out h.json
```

---

## BYO Cosmos DB: real point-in-time backup and restore

If your project is configured with bring-your-own Cosmos DB, the conversation documents
live in *your* account. That changes the story completely — you get genuine backup and
restore, with **conversation IDs preserved** and **real per-message timestamps**, neither
of which the API path can give you.

Verified live, end to end:

| Step | Result |
|---|---|
| Created a conversation via the REST API | landed in my own Cosmos account |
| `backup` | 6 documents (conversation, items, edges) |
| **Deleted the conversation via the REST API** | REST read → **HTTP 404** |
| `restore --confirm` | 6 documents upserted |
| Read via the REST API again | **back, same `conv_...` ID, same items** |
| Ran an agent turn on the restored conversation | *"I named Lisbon, which is in Portugal."* |

The agent answered from the restored assistant message. That is a real point-in-time
restore of deleted conversation history.

```bash
pip install azure-cosmos azure-identity

# 1. Find the containers and the project_id values in your account
python foundry_cosmos_backup.py discover --account https://<acct>.documents.azure.com:443/

# 2. Dump history for a project
python foundry_cosmos_backup.py backup \
    --account https://<acct>.documents.azure.com:443/ \
    --project-id "<account>@<project>@AML" --out backup.json

# 3. Restore it (always dry-run first)
python foundry_cosmos_backup.py restore --account <url> --in backup.json --dry-run
python foundry_cosmos_backup.py restore --account <url> --in backup.json --confirm
```

### Recovering per-message timestamps

The REST API returns no `created_at` on conversation items. The raw documents do carry
`info.created_at` in milliseconds, so a BYO Cosmos backup is the only way to reconstruct
true message-level chronology:

```
$ python foundry_cosmos_backup.py timeline --in backup.json
2026-07-29 22:14:35.583Z  user        BYO cosmos test: what is the capital of Portugal?
2026-07-29 22:14:35.583Z  assistant   Lisbon.
```

### What the storage layer actually looks like

- Database: **`enterprise_memory`** (fixed name, created in your account)
- Container: `<project-internal-guid>-run-state-v1`
- Partition key: top-level `/partition_id`, value `"<project_id>/<conversation partition>"`
- `project_id` is `"<account-name>@<project-name>@AML"` — *not* the resource GUID.
  `discover` prints the real values so you don't have to guess.

`backup` is read-only and safe. `restore` refuses cross-project restore by design: the
project ID is part of the partition key value, and the relationship documents encode
entity IDs that would all need rewriting consistently. Use the API tool above for
cross-project and cross-region moves.

### Setting BYO Cosmos up

The capability host requires **all three** connections or none — Cosmos, Storage, and AI
Search. Supplying only `threadStorageConnections` fails with *"Invalid connections
configuration received. All connections must be provided, else omitted."* See
[docs/verification-log.md](docs/verification-log.md) for the exact ARM calls, connection
categories, and role assignments that worked.

⚠️ **Enable BYO Cosmos when you create the project, not later.** Turning it on for an
existing project does not migrate what's already there — agents created beforehand
disappeared from `GET /agents` once the capability host went live.

---

## Limits and caveats

Read this section before promising anything to a customer.

### What the API cannot do

These are limits of the **REST API path**. Several are solved by BYO Cosmos — see the
right-hand column.

| | REST API | With BYO Cosmos |
|---|---|---|
| Dedicated import / restore endpoint | Not present | n/a — you own the store |
| Preserve conversation IDs | Server-minted, not preservable | ✅ preserved |
| Per-message timestamps | Conversations carry `created_at`; **items do not** | ✅ `info.created_at` |
| Bulk export job | You paginate and build it yourself — this repo does that | ✅ full container dump |
| Point-in-time restore | None | ✅ verified |
| Cross-region replication of the store | None | Cosmos geo-replication, unverified here |
| Cross-project / cross-region move | ✅ this repo | ❌ refused by design |
| Session / `$HOME` state migration | No export, snapshot, or rebind operation | Not covered |
| Replay tool calls | See the bug below | n/a — documents restore fine |
| Replay reasoning traces | Not accepted as input; dropped on export | ✅ preserved as documents |

### Request size limits

- `conversations.create` accepts at most **20** items. 21 returns
  *"Cannot create conversation with more than 20 items in single request"*.
- `conversations.items.create` is also capped at **20**. 21 returns
  *"maxItems: Value should have at most 20 items"*.

The tool chunks automatically, so you never have to think about these.

### Three things you only discover by running it

**1. `output_text` requires `annotations`, and regions disagree.**
Sweden Central rejects an assistant `output_text` part that omits `annotations`:

```
HTTP 400 invalid_payload
"Required property 'annotations' is missing"  param: items[1].content[0].annotations
```

East US 2 accepts the identical payload. That's validation skew between regional service
builds — client code validated in one region can fail in another. This tool always emits
`"annotations": []`.

**2. Reasoning traces don't survive.**
Reasoning models write `reasoning` items into the conversation, and those aren't accepted
as input. In the verified run, 6 of 20 items were dropped. The visible transcript survives
intact; the chain-of-thought does not.

**3. Replayed tool calls break the conversation.** ⚠️
A conversation containing an imported `function_call` + `function_call_output` pair makes
`responses.create` fail with **HTTP 500**, reproducibly (3/3 trials, plus an isolated
3-item repro). It still fails when the agent explicitly declares the matching tool. An
orphan `function_call` with no output at least fails cleanly:

```
HTTP 400  "No tool output found for function call call_x1."
```

Messages-only conversations work every time. So tool-call history is **not** safely
replayable right now, and this tool skips tool items by default. `--include-tool-items`
forces them in, for archival copies you'll never run inference against.

Related: `tools` can't be passed on `responses.create` when `agent_reference` is set
(*"Not allowed when agent is specified."*) — tools must live on the agent definition.

### Where this doesn't stretch

Pick the right tool for the requirement:

- **Same project, recover from deletion or corruption** → BYO Cosmos `backup` / `restore`.
  Full fidelity: IDs, timestamps, reasoning items, tool calls.
- **Cross-project or cross-region move** → the API path. Works, but IDs are regenerated,
  per-message timestamps are lost, and reasoning/tool items are dropped.
- **Genuine BCDR with RPO/RTO guarantees across regions** → still a product gap. BYO
  Cosmos gets you a customer-owned store you can geo-replicate and back up on your own
  terms, which is the closest thing available today, but there is no first-party
  cross-region conversation replication or supported restore contract.

---

## Repo layout

```
foundry_conv_migrate.py     export / import / verify via the public API
foundry_cosmos_backup.py    discover / backup / restore via BYO Cosmos DB
seed_history.py             creates an agent and drives real turns, for testing
provision.ps1               stands up two Foundry projects in two regions
tests/test_mapping.py       offline assertions on item mapping
tests/mock_foundry.py       local stand-in that enforces the real server rules
docs/verification-log.md    raw request/response evidence for every claim here
```

## Contributing

Issues and PRs welcome — especially reports of behaviour differing by region or service
version, since pinning that down is exactly what this repo is for.

## License

MIT. See [LICENSE](LICENSE).

A community sample, not a supported Microsoft product. The behaviour documented here is
observed rather than contractual and can change without notice.
