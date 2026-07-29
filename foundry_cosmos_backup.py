"""Backup and restore Foundry conversation history directly from a BYO Cosmos DB account.

This is the storage-layer companion to foundry_conv_migrate.py. It is only usable
when the Foundry project is configured with bring-your-own Cosmos DB. In that
configuration the Agent service routes conversation entity reads and writes to
the customer's own Cosmos account, which means the raw documents are visible to
the customer and can be dumped and re-loaded.

Document layout, observed live against a real BYO Cosmos account (see
docs/verification-log.md for the raw documents):

  Database: enterprise_memory
      Fixed database name the Agent service uses inside the customer account.

  Container: <project-internal-guid>-run-state-v1
      Conversations, items, responses and their edges all live here. Sibling
      containers (-thread-message-store, -agent-entity-store) belong to the
      older Assistants/threads surface and are not conversation history.

  Partition key: /partition_id  (single hash key, top level)
      Value is "<project_id>/<conversation partition>", e.g.
      "myaccount@myproject@AML/2d8c532376314a2c00".

  project_id format: "<account-name>@<project-name>@AML"
      NOT the project resource GUID. `discover` prints the real values.

  object_type values seen:
      conversation, item, response, edge.conversation2item, edge.item2conversation,
      edge.conversation2response, edge.agent2conversation

  Envelope shape:
      { id, info: { created_at, updated_at, deleted }, metadata,
        partition_id, object: { id, project_id, partition_id, object_type, ... } }

  NOTE: info.created_at is a real per-document millisecond timestamp. The REST
  API does not return per-item timestamps, but they exist here. This is the one
  way to recover true message-level chronology.

IMPORTANT SCOPE LIMIT
---------------------
Restoring into a *different* project or region from raw Cosmos documents is NOT
supported and this tool refuses to do it. project_id is embedded in the document
body AND in the partition key value, and the edge.* documents encode entity ids
that would all have to be rewritten consistently. Use foundry_conv_migrate.py
for cross-project and cross-region moves; it goes through the public API and lets
the service mint its own ids.

What this tool is good for:
  * point-in-time backup of conversation history you own
  * restore into the SAME project after accidental deletion
  * offline audit / retention / eDiscovery over raw history
  * recovering true per-message timestamps, which the REST API does not expose

Verification status: discover and backup have been run against a live
BYO-Cosmos-configured Foundry project. restore has been exercised as a
round trip (delete then restore) in the same project. Treat `backup` as safe
(read-only) and always `--dry-run` a restore first.

Usage:
    pip install azure-cosmos azure-identity

    python foundry_cosmos_backup.py discover --account https://<acct>.documents.azure.com:443/
    python foundry_cosmos_backup.py backup   --account <url> --project-id <pid> --out backup.json
    python foundry_cosmos_backup.py restore  --account <url> --in backup.json --dry-run
    python foundry_cosmos_backup.py restore  --account <url> --in backup.json --confirm
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter

try:
    from azure.cosmos import CosmosClient
    from azure.cosmos import exceptions as cosmos_exceptions
except ImportError:  # pragma: no cover - dependency guard
    print("missing dependency; run: pip install azure-cosmos", file=sys.stderr)
    raise

# The document families that make up conversation history.
CONVERSATION_OBJECT_TYPES = [
    "conversation",
    "item",
    "response",
    "edge.conversation2item",
    "edge.item2conversation",
    "edge.conversation2response",
    "edge.agent2conversation",
]

# project_id lives under the "object" property. The container partition key is
# the TOP-LEVEL /partition_id, whose value is "<project_id>/<conversation part>".
PROJECT_ID_PATH = "object.project_id"


def connect(account_url: str, key: str | None):
    """AAD by default; key auth only if the caller explicitly supplies one.

    Foundry accounts in tenants with the safe-secrets policy have local auth
    disabled, so AAD is the norm. azure-identity is imported lazily so that key
    auth still works on machines where its native dependencies will not build.
    """
    if key:
        return CosmosClient(account_url, credential=key)
    try:
        from azure.identity import DefaultAzureCredential
    except ImportError:
        raise SystemExit(
            "AAD auth needs azure-identity: pip install azure-identity\n"
            "(or pass --key to use an account key instead)"
        )
    return CosmosClient(account_url, credential=DefaultAzureCredential())


def iter_containers(client):
    for db_props in client.list_databases():
        db = client.get_database_client(db_props["id"])
        for c_props in db.list_containers():
            yield db_props["id"], c_props["id"], db.get_container_client(c_props["id"])


def container_has_conversation_docs(container) -> Counter:
    """Sample a container and count which conversation object types appear."""
    counts: Counter = Counter()
    try:
        rows = container.query_items(
            query=(
                "SELECT TOP 200 c.object.object_type AS t FROM c "
                "WHERE IS_DEFINED(c.object.object_type)"
            ),
            enable_cross_partition_query=True,
        )
        for row in rows:
            t = row.get("t")
            if t in CONVERSATION_OBJECT_TYPES:
                counts[t] += 1
    except cosmos_exceptions.CosmosHttpResponseError:
        # Container may not hold entity documents at all, or may be unreadable.
        pass
    return counts


def project_ids_in(container) -> list[str]:
    """Distinct project_id values present in a container."""
    try:
        rows = container.query_items(
            query=(
                "SELECT DISTINCT VALUE c.object.project_id FROM c "
                "WHERE IS_DEFINED(c.object.project_id)"
            ),
            enable_cross_partition_query=True,
        )
        return sorted(str(r) for r in rows)
    except cosmos_exceptions.CosmosHttpResponseError:
        return []


def cmd_discover(args) -> int:
    client = connect(args.account, args.key)
    found = False
    for db_name, c_name, container in iter_containers(client):
        counts = container_has_conversation_docs(container)
        if counts:
            found = True
            summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            print(f"{db_name}/{c_name}: {summary}")
            for pid in project_ids_in(container):
                print(f"    project_id: {pid}")
    if not found:
        print(
            "no conversation entity documents found.\n"
            "either this is not the BYO Cosmos account backing a Foundry project, "
            "or the project has no conversation history yet.",
            file=sys.stderr,
        )
        return 1
    print(
        "\npass one of the project_id values above to `backup --project-id`",
        file=sys.stderr,
    )
    return 0


def cmd_backup(args) -> int:
    client = connect(args.account, args.key)
    docs: list[dict] = []
    counts: Counter = Counter()

    # Container names are resolved at runtime by the service and are not fixed,
    # so they are discovered here rather than hardcoded.
    targets = []
    if args.database and args.container:
        db = client.get_database_client(args.database)
        targets = [(args.database, args.container, db.get_container_client(args.container))]
    else:
        targets = [
            t for t in iter_containers(client) if container_has_conversation_docs(t[2])
        ]

    if not targets:
        print("no containers with conversation documents found", file=sys.stderr)
        return 1

    type_list = ", ".join(f"'{t}'" for t in CONVERSATION_OBJECT_TYPES)
    for db_name, c_name, container in targets:
        query = (
            f"SELECT * FROM c WHERE c.{PROJECT_ID_PATH} = @pid "
            f"AND c.object.object_type IN ({type_list})"
        )
        rows = container.query_items(
            query=query,
            parameters=[{"name": "@pid", "value": args.project_id}],
            enable_cross_partition_query=True,
        )
        for doc in rows:
            doc["_source_database"] = db_name
            doc["_source_container"] = c_name
            counts[doc.get("object", {}).get("object_type", "?")] += 1
            docs.append(doc)
        print(f"scanned {db_name}/{c_name}", file=sys.stderr)

    bundle = {
        "account": args.account,
        "project_id": args.project_id,
        "backed_up_at": int(time.time()),
        "counts": dict(counts),
        "documents": docs,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(bundle, fh, indent=2, default=str)

    print(f"wrote {args.out}: {len(docs)} document(s)")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
    return 0


def cmd_restore(args) -> int:
    with open(args.infile, encoding="utf-8") as fh:
        bundle = json.load(fh)

    docs = bundle.get("documents", [])
    backup_project = bundle.get("project_id")

    if args.project_id and args.project_id != backup_project:
        print(
            "refusing to restore into a different project.\n"
            f"  backup project_id: {backup_project}\n"
            f"  requested project_id: {args.project_id}\n\n"
            "project_id is embedded in both the document body and the partition "
            "key value (/partition_id = '<project_id>/<partition>'), and the "
            "edge.* documents reference entity ids that would all need rewriting "
            "consistently. Rewriting them by hand risks a corrupt, partially "
            "linked conversation graph.\n\n"
            "Use foundry_conv_migrate.py for cross-project or cross-region moves; "
            "it replays history through the public API and lets the service mint "
            "consistent ids.",
            file=sys.stderr,
        )
        return 2

    if not args.confirm and not args.dry_run:
        print("pass --dry-run to preview or --confirm to write", file=sys.stderr)
        return 2

    client = None if args.dry_run else connect(args.account, args.key)
    written = 0
    by_container: dict[tuple[str, str], list[dict]] = {}
    for doc in docs:
        key = (doc.get("_source_database"), doc.get("_source_container"))
        by_container.setdefault(key, []).append(doc)

    for (db_name, c_name), items in by_container.items():
        if not db_name or not c_name:
            print("document missing source container annotation; skipping", file=sys.stderr)
            continue
        if args.dry_run:
            print(f"would upsert {len(items)} document(s) into {db_name}/{c_name}")
            continue
        container = client.get_database_client(db_name).get_container_client(c_name)
        for doc in items:
            payload = {k: v for k, v in doc.items() if not k.startswith("_")}
            container.upsert_item(payload)
            written += 1
        print(f"upserted {len(items)} document(s) into {db_name}/{c_name}")

    if args.dry_run:
        print(f"dry run: {len(docs)} document(s) would be restored")
    else:
        print(f"restored {written} document(s)")
    return 0


def cmd_timeline(args) -> int:
    """Reconstruct a conversation with true per-message timestamps.

    The REST API returns no created_at on conversation items. The raw documents
    do carry info.created_at, so a BYO Cosmos account is the only way to recover
    real message-level chronology.
    """
    with open(args.infile, encoding="utf-8") as fh:
        bundle = json.load(fh)

    rows = []
    for doc in bundle.get("documents", []):
        obj = doc.get("object", {})
        if obj.get("object_type") != "item":
            continue
        res = obj.get("item_resource", {})
        if args.conversation and args.conversation not in doc.get("partition_id", ""):
            continue
        text = " ".join(
            part.get("text", "")
            for part in res.get("content", []) or []
            if isinstance(part, dict) and part.get("text")
        )
        rows.append(
            {
                "created_at_ms": doc.get("info", {}).get("created_at"),
                "id": res.get("id") or obj.get("id") or doc.get("id"),
                "type": res.get("type"),
                "role": res.get("role"),
                "text": text,
            }
        )

    rows.sort(key=lambda r: (r["created_at_ms"] or 0))

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    for r in rows:
        ms = r["created_at_ms"]
        stamp = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ms / 1000))
            + f".{ms % 1000:03d}Z"
            if ms
            else "(no timestamp)"
        )
        body = r["text"] if len(r["text"]) <= 90 else r["text"][:87] + "..."
        print(f"{stamp}  {str(r['role'] or r['type']):<10}  {body}")

    print(f"\n{len(rows)} item(s) with true per-message timestamps", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Backup/restore Foundry conversation history from a BYO Cosmos DB account.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--account", required=True, help="Cosmos account URL")
        p.add_argument("--key", help="account key; omit to use AAD (DefaultAzureCredential)")

    p = sub.add_parser("discover", help="find containers holding conversation documents")
    common(p)
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("backup", help="dump conversation history for a project")
    common(p)
    p.add_argument("--project-id", required=True)
    p.add_argument("--database", help="skip discovery and read this database")
    p.add_argument("--container", help="skip discovery and read this container")
    p.add_argument("--out", default="cosmos_backup.json")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="restore a backup into the SAME project")
    common(p)
    p.add_argument("--in", dest="infile", required=True)
    p.add_argument("--project-id", help="asserts the target project matches the backup")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--confirm", action="store_true")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser(
        "timeline",
        help="print a backup as a time-ordered transcript with real per-message timestamps",
    )
    p.add_argument("--in", dest="infile", required=True)
    p.add_argument("--conversation", help="filter to one conversation partition")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_timeline)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
