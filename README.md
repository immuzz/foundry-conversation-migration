# Foundry Conversation Migration

Export agent conversation history out of one Microsoft Foundry project and replay it
into another — across projects, environments, or regions — using only the public
Conversations API.

There is no import, restore, clone, or bulk-export endpoint in Foundry Agent Service
today. This repo is the workaround, plus an honest account of exactly how far it gets
you and where it stops.

Every claim below was verified twice: once by reading the service source, and once by
running it against two live Foundry projects in two regions.

---

## TL;DR for the common questions

**"If I write a user message to a conversation, won't the LLM just generate a new
assistant reply? How do I import the assistant messages?"**

It won't. Writing items to a conversation does **not** invoke a model. `conversations.create`
and `conversations.items.create` are pure storage writes. Only `responses.create` runs
inference. So you import assistant turns by simply writing them with `"role": "assistant"`.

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

Reading it back returns `"role": "assistant"`, `"status": "completed"`, text verbatim.
No model was called and no token was billed.

**"Can I then attach a different copy of the agent to that imported conversation?"**

Yes. The agent is not stored on the conversation — it is bound per request. Point
`responses.create` at the imported conversation with any `agent_reference` and it picks up
the history as context.

---

## Verified end to end

A real run against two live projects in a Microsoft dev subscription:

| Step | Result |
|---|---|
| Seeded a `gpt-5-mini` prompt agent in **East US 2**, 6 real turns | 20 stored items |
| Exported via public API | 20 items, chronological, paginated |
| Imported into a **Sweden Central** project | 14 items replayed, 6 not replayable |
| Bound a *different copy of the same agent* in Sweden Central | recalled the migrated history |

The target-region agent, asked what it had recommended, answered:

> "I recommended staying in Baixa/Chiado and suggested a day trip to Sintra to visit
> Pena Palace, Quinta da Regaleira and the Moorish Castle."

Every word of that came from imported assistant items. Nothing was regenerated.

---

## What works, and what doesn't

| Capability | Status | Notes |
|---|---|---|
| Export conversations + items | **Yes** | Cursor pagination, `limit` clamped to 100 server-side |
| Import assistant-role messages | **Yes** | Written verbatim, no inference, no billing |
| Import user / system / developer roles | **Yes** | Validator admits `user, assistant, system, developer, tool, critic, discriminator` |
| Re-associate with a different agent copy | **Yes** | Bound per request, not stored on the conversation |
| Cross-project migration | **Yes** | Same mechanism as cross-region |
| Cross-region migration | **Yes** | Verified East US 2 → Sweden Central |
| Preserve conversation IDs | **No** | Server-minted, unconditionally. No client-supplied ID field exists |
| Per-message timestamps | **No** | Conversations carry `created_at`; **items do not** |
| Replay tool calls | **No** | See the bug below |
| Replay reasoning traces | **No** | Not accepted as input; dropped on export |
| Dedicated import / restore endpoint | **No** | Does not exist |
| Bulk export job | **No** | You paginate and build it yourself — this repo does that |
| Cross-region replication of the store | **No** | None |
| Point-in-time restore | **No** | None |
| Session / `$HOME` state migration | **No** | No export, snapshot, or rebind operation |

### Three things you only find out by running it

**1. `output_text` requires `annotations` — and regions disagree.**
Sweden Central rejects an assistant `output_text` part that omits `annotations`:

```
HTTP 400 invalid_payload
"Required property 'annotations' is missing"  param: items[1].content[0].annotations
```

East US 2 accepts the identical payload. That is validation skew between regional service
builds. This tool always sends `"annotations": []`.

**2. Reasoning items are not portable.**
Reasoning models emit `reasoning` items into the conversation. They are not accepted as
input params, so they are dropped. In the verified run that was 6 of 20 items. The visible
transcript survives intact; the chain-of-thought does not.

**3. Replayed tool calls break the conversation.** ⚠️
A conversation containing an imported `function_call` + `function_call_output` pair causes
`responses.create` to fail with **HTTP 500**, reproducibly (3/3 trials, plus an isolated
3-item repro). It still fails when the agent explicitly declares the matching tool. An
orphan `function_call` with no output at least fails cleanly:

```
HTTP 400  "No tool output found for function call call_x1."
```

Messages-only conversations work every time. So **tool-call history is currently not
safely replayable**, and this tool skips tool items by default.

Related: `tools` cannot be passed on `responses.create` when `agent_reference` is set
(`"Not allowed when agent is specified."`) — tools must live on the agent definition.

---

## Quickstart

Requires Python 3.10+ and the Azure CLI. No third-party packages for the API tool.

```bash
az login
az account set --subscription <your-sub>

# 1. Export everything from the source project
python foundry_conv_migrate.py export \
    --endpoint https://<src>.services.ai.azure.com/api/projects/<proj> \
    --all --out history.json

# 2. Replay into the target project (different region is fine)
python foundry_conv_migrate.py import \
    --endpoint https://<dst>.services.ai.azure.com/api/projects/<proj> \
    --in history.json --map idmap.json

# 3. Confirm the target matches the source
python foundry_conv_migrate.py verify \
    --endpoint https://<dst>.services.ai.azure.com/api/projects/<proj> \
    --in history.json --map idmap.json
```

`idmap.json` records `source_id → target_id` for every conversation, since IDs are not
preserved. Keep it — it is the only link back to the original.

Auth uses `az account get-access-token --scope https://ai.azure.com/.default`, or set
`FOUNDRY_TOKEN` directly (useful in CI).

You need **Azure AI Developer** or equivalent data-plane access on both projects.

### Reproduce the whole verification yourself

```powershell
# provisions two Foundry projects in two regions
powershell -ExecutionPolicy Bypass -File provision.ps1

# seeds a real agent conversation in the source project
python seed_history.py --endpoint <source-endpoint> --model gpt-5-mini --turns 6
```

`.github/workflows/` runs the same flow unattended with Azure OIDC — no stored secrets.

---

## BYO Cosmos DB backup

If the project is configured with bring-your-own Cosmos DB, conversation documents land in
your own account and can be dumped directly:

```bash
pip install azure-cosmos          # azure-identity too, if using AAD

python foundry_cosmos_backup.py discover --account https://<acct>.documents.azure.com:443/
python foundry_cosmos_backup.py backup   --account <url> --project-id <pid> --out backup.json
python foundry_cosmos_backup.py restore  --account <url> --in backup.json --dry-run
```

This gives you real point-in-time backup and same-project restore, which the API path
cannot offer.

It deliberately **refuses** cross-project restore. `project_id` is embedded in both the
document body and the composite partition key (`/object/project_id`, `/object/partition_id`),
and the `edge.*` documents encode entity IDs that would all need consistent rewriting.
Use the API tool for cross-project and cross-region moves.

> The document shapes are read from service source. `backup` is read-only and safe;
> dry-run `restore` before trusting it. This path has not been exercised against a live
> BYO Cosmos account.

---

## How it maps to the two customer scenarios

**Multi-region deployment — replicate history to another region for another copy of the
same agent.** Works. Verified. Caveats: new conversation IDs, no per-message timestamps,
no tool-call history, and this is a one-shot copy — there is no ongoing replication, so
you would be running this on a schedule and reconciling via `idmap.json`.

**Copy history between environments (staging → prod).** Works, same mechanism, and the
constraints matter less because environment promotion is a deliberate one-time event.

**Where it does not stretch:** if the requirement is genuine BCDR — point-in-time restore,
RPO/RTO guarantees, ID and timestamp fidelity, tool-call preservation — the API workaround
does not get you there. BYO Cosmos is the closer answer for backup/restore within a
project. Cross-region BCDR remains a real product gap.

---

## Source evidence

Verified against the Foundry Agent Service source (`vienna` / `azureml-api`):

| Claim | Evidence |
|---|---|
| Assistant/tool roles accepted on write | `Contracts/V2/Generated/Validators/ItemMessageValidator.cs:64` |
| Role passed through without rejection | `Contracts/V2/.../InputItemParamExtensions.cs:376` |
| Service's own tests write assistant items | `Tests/E2E.Tests/http/V2/conversation-items-input-types.http:147-159` |
| Conversation IDs minted server-side | `Services/Core/V2/Managers/ConversationManager.cs:90` |
| 20-item cap on `conversations.create` | `Services/Core/V2/Managers/ConversationManager.cs:68-71` |
| `limit` clamped to 100 on list | `Controllers/V2/ConversationController.cs:129` |
| Agent bound per request, not on the conversation | `Services/Core/V2/Managers/ResponseStorageManager.cs:505-517` |
| Conversation partition key | `Services/Storage/V2/ConversationStorageProvider.cs:40` |
| BYO Cosmos routes conversation storage | `Services/Clients/Entities/ScopeByoEntityClientProvider.cs:62-77` |
| Full manager surface — no import/restore/clone | `Services/Core/V2/Managers/IConversationManager.cs:30-187` |

The only `:import` routes in the service are agent-manifest imports
(`Controllers/V2/AgentController.cs:126,364,462`), unrelated to conversations.

---

## Repo layout

```
foundry_conv_migrate.py     export / import / verify via the public API
foundry_cosmos_backup.py    discover / backup / restore via BYO Cosmos DB
seed_history.py             creates an agent and drives real turns, for testing
provision.ps1               stands up two Foundry projects in two regions
tests/test_mapping.py       offline assertions on item mapping
tests/mock_foundry.py       local stand-in that enforces the real server rules
docs/verification-log.md    raw request/response evidence for every claim above
```

## License

MIT. See [LICENSE](LICENSE).

This is a community sample, not a supported Microsoft product.
