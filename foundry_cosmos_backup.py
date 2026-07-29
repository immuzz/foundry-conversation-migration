"""Backup and restore Foundry conversation history directly from a BYO Cosmos DB account.

This is the storage-layer companion to foundry_conv_migrate.py. It is only usable
when the Foundry project is configured with bring-your-own Cosmos DB. In that
configuration the Agent service routes conversation entity reads and writes to
the customer's own Cosmos account, which means the raw documents are visible to
the customer and can be dumped and re-loaded.

Code evidence for the BYO routing and document shape (Vienna / azureml-api):

  Services/Clients/Entities/ScopeByoEntityClientProvider.cs:62-77
      Swaps IEntityClient<PartitionKey> for a customer-owned Cosmos account when
      IByoOptionsProvider.TryGetByoCosmosDbOptionsAsync returns options; falls
      back to the multi-tenant client otherwise. ConversationStorageProvider
      consumes that same IEntityClient, so conversation documents land in the
      BYO account.

  Services/Storage/V2/ConversationStorageProvider.cs:40
      PartitionKeyPaths = [ "/object/project_id", "/object/partition_id" ]

  Services/Storage/StorageConstants.cs:9,14
      ProjectIdMetadataKey = "project_id"; PartitionIdMetadataKey = "partition_id"

  Services/Storage/V2/Models/StorageObjectTypes.cs
      conversation, item, response, edge.conversation2item, edge.item2conversation,
      edge.conversation2response, edge.agent2conversation

  Services/Storage/V2/Models/Entity.cs + EntityRef.cs + EntityInfo.cs
      Envelope: { id, info: { created_at, updated_at, deleted }, metadata,
                  partition_id, object: { ... project_id, object_type ... } }

IMPORTANT SCOPE LIMIT
---------------------
Restoring into a *different* project or region from raw Cosmos documents is NOT
supported and this tool refuses to do it. project_id is embedded both in the
document body and in the partition key, and the edge.* documents encode entity
ids that would all have to be rewritten consistently. Use foundry_conv_migrate.py
for cross-project and cross-region moves; it goes through the public API and lets
the service mint its own ids.

What this tool is good for:
  * point-in-time backup of conversation history you own
  * restore into the SAME project after accidental deletion
  * offline audit / retention / eDiscovery over raw history

Verification status: the document shapes and partition keys below are read
directly from the service source. This tool has NOT been executed against a live
BYO Cosmos account, because provisioning one was out of scope for the
verification run. Treat `backup` as safe (read-only) and dry-run `restore`
before trusting it.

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

# StorageObjectTypes.cs - the document families that make up conversation history.
CONVERSATION_OBJECT_TYPES = [
    "conversation",
    "item",
    "response",
    "edge.conversation2item",
    "edge.item2conversation",
    "edge.conversation2response",
    "edge.agent2conversation",
]

# StorageConstants.cs:9,14 - these live under the "object" property, and the
# container partition key is composite over both.
PROJECT_ID_PATH = "object.project_id"
PARTITION_ID_PATH = "object.partition_id"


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


def cmd_discover(args) -> int:
    client = connect(args.account, args.key)
    found = False
    for db_name, c_name, container in iter_containers(client):
        counts = container_has_conversation_docs(container)
        if counts:
            found = True
            summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            print(f"{db_name}/{c_name}: {summary}")
    if not found:
        print(
            "no conversation entity documents found.\n"
            "either this is not the BYO Cosmos account backing a Foundry project, "
            "or the project has no conversation history yet.",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_backup(args) -> int:
    client = connect(args.account, args.key)
    docs: list[dict] = []
    counts: Counter = Counter()

    # Container names are resolved at runtime by the service via
    # CosmosEntityClientOptions.GetOptionsForObject and DatabaseNameOverrides,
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
            "project_id is embedded in both the document body and the composite "
            "partition key (/object/project_id, /object/partition_id), and the "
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

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
