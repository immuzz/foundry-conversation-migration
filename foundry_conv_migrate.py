#!/usr/bin/env python3
"""Export and import Microsoft Foundry Agent Service conversation history.

Foundry exposes no import/restore/clone endpoint for conversations. History can
still be moved between projects or regions by reading it out through the list
APIs and replaying it into the target project. This tool does that.

Verified against the service source (vienna, src/azureml-api/src/Agents):

  * assistant / tool role items may be written directly through items.create.
    ItemMessageValidator.cs:64 admits unknown|user|assistant|system|critic|
    discriminator|developer|tool, and InputItemParamExtensions.cs:376 passes the
    role through untouched. Replaying an assistant turn does NOT invoke a model.
  * conversation ids are always server-minted (ConversationManager.cs:90), so the
    target ids differ. This tool emits an id map.
  * conversations.create rejects more than 20 items (ConversationManager.cs:68);
    the remainder is chunked through items.create, which has no such cap.
  * conversation items carry no per-item created_at (OutputItem.cs), so message
    timestamps cannot be preserved. Original ids are recorded in metadata.
  * agents are bound to a conversation at responses.create time, not on the
    conversation object (ResponseStorageManager.cs:505), so binding a migrated
    conversation to a different copy of the agent needs no extra step.

Usage:

  # pull one conversation, or every conversation in the project
  python foundry_conv_migrate.py export \
      --endpoint https://acct.services.ai.azure.com/api/projects/proj \
      --conversation conv_abc --out history.json
  python foundry_conv_migrate.py export --endpoint ... --all --out history.json

  # replay into another project, in any region
  python foundry_conv_migrate.py import \
      --endpoint https://other.services.ai.azure.com/api/projects/proj2 \
      --in history.json --map idmap.json

  # confirm the replayed copy matches the source
  python foundry_conv_migrate.py verify --endpoint ... --in history.json --map idmap.json

Auth uses the Azure CLI login by default (scope https://ai.azure.com/.default).
Set FOUNDRY_TOKEN to supply a bearer token directly.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

SCOPE = "https://ai.azure.com/.default"
API_ROOT = "openai/v1"

# ConversationManager.cs:68 - "Cannot create conversation with more than 20 items"
MAX_ITEMS_ON_CREATE = 20
# Chunk size for items.create. No server cap found, kept modest for payload size.
ITEMS_PER_BATCH = 20
# ConversationController.cs:129 - limit is clamped to 100 server-side.
MAX_PAGE = 100

# Fields the server owns. They are dropped before replay.
SERVER_OWNED = {"id", "created_at", "object", "response_id", "agent_reference", "created_by"}

TEXT_PART_TYPES = {"input_text", "output_text", "text", "summary_text"}


class FoundryError(RuntimeError):
    pass


def get_token() -> str:
    tok = os.environ.get("FOUNDRY_TOKEN")
    if tok:
        return tok if tok.startswith("Bearer ") else "Bearer " + tok
    try:
        out = subprocess.run(
            ["az", "account", "get-access-token", "--scope", SCOPE, "--query", "accessToken", "-o", "tsv"],
            capture_output=True, text=True, check=True, shell=(os.name == "nt"),
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise FoundryError(
            "could not acquire a token; run 'az login' or set FOUNDRY_TOKEN"
        ) from exc
    return "Bearer " + out.stdout.strip()


def request(method: str, url: str, token: str, body: dict | None = None, retries: int = 4) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            # 429 and 5xx are worth another go; 4xx is the caller's problem.
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise FoundryError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise FoundryError(f"{method} {url} failed: {exc.reason}") from exc
    raise FoundryError(f"{method} {url}: exhausted retries")


def base(endpoint: str) -> str:
    return f"{endpoint.rstrip('/')}/{API_ROOT}"


# --------------------------------------------------------------------------- export


def paginate(url_base: str, token: str, extra: str = "") -> list[dict]:
    """Walk a cursor-paginated list endpoint. Foundry uses after/before, not offsets."""
    collected: list[dict] = []
    after = None
    while True:
        url = f"{url_base}?limit={MAX_PAGE}&order=asc{extra}"
        if after:
            url += f"&after={after}"
        page = request("GET", url, token)
        batch = page.get("data", [])
        collected.extend(batch)
        if not page.get("has_more") or not batch:
            break
        after = page.get("last_id") or batch[-1].get("id")
        if not after:
            break
    return collected


def export_conversation(endpoint: str, token: str, conv_id: str) -> dict:
    root = base(endpoint)
    conv = request("GET", f"{root}/conversations/{conv_id}", token)
    items = paginate(f"{root}/conversations/{conv_id}/items", token)
    return {
        "source_id": conv.get("id", conv_id),
        "created_at": conv.get("created_at"),
        "metadata": conv.get("metadata") or {},
        "items": items,
    }


def cmd_export(args: argparse.Namespace) -> int:
    token = get_token()
    root = base(args.endpoint)

    if args.all:
        conv_ids = [c["id"] for c in paginate(f"{root}/conversations", token)]
        print(f"found {len(conv_ids)} conversation(s)", file=sys.stderr)
    else:
        conv_ids = args.conversation

    bundle = {
        "source_endpoint": args.endpoint,
        "exported_at": int(time.time()),
        "conversations": [],
    }
    for cid in conv_ids:
        conv = export_conversation(args.endpoint, token, cid)
        bundle["conversations"].append(conv)
        print(f"exported {cid}: {len(conv['items'])} item(s)", file=sys.stderr)

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(bundle, fh, indent=2)
    total = sum(len(c["items"]) for c in bundle["conversations"])
    print(f"wrote {args.out}: {len(bundle['conversations'])} conversation(s), {total} item(s)")
    return 0


# --------------------------------------------------------------------------- import


def to_input_item(item: dict, include_tool_items: bool = False) -> dict | None:
    """Reduce a stored item to the shape items.create accepts.

    Roles are preserved verbatim, including assistant and tool. The service
    accepts them without invoking a model, so replayed history stays faithful.
    Returns None for items that cannot be replayed (reasoning traces and other
    server-generated artifacts).

    Tool items are skipped by default. Replaying a function_call /
    function_call_output pair is accepted by the conversations API but then makes
    every subsequent responses.create on that conversation fail with HTTP 500,
    reproducibly, even when the target agent declares the matching tool. Pass
    include_tool_items=True only if you want an archival copy you will never run
    inference against.
    """
    itype = item.get("type")

    if itype in ("message", "output_message"):
        parts = []
        content = item.get("content")
        if isinstance(content, str):
            parts = [{"type": "input_text", "text": content}]
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype in TEXT_PART_TYPES:
                    # Keep the original part type where the API round-trips it,
                    # so assistant turns stay output_text.
                    keep = ptype if ptype in ("input_text", "output_text") else "input_text"
                    new_part = {"type": keep, "text": part.get("text", "")}
                    if keep == "output_text":
                        # Sweden Central rejects output_text without annotations
                        # while East US 2 accepts it, so always send the field.
                        new_part["annotations"] = part.get("annotations") or []
                    parts.append(new_part)
                elif ptype in ("input_image", "input_file"):
                    parts.append({k: v for k, v in part.items() if v is not None})
        if not parts:
            return None
        return {"type": "message", "role": item.get("role", "user"), "content": parts}

    if itype == "function_call":
        if not include_tool_items:
            return None
        return {
            "type": "function_call",
            "name": item.get("name"),
            "arguments": item.get("arguments", ""),
            "call_id": item.get("call_id"),
        }

    if itype == "function_call_output":
        if not include_tool_items:
            return None
        return {
            "type": "function_call_output",
            "call_id": item.get("call_id"),
            "output": item.get("output", ""),
        }

    # reasoning items and tool-specific call records are produced at runtime and
    # are not accepted as input params (InputItemParamExtensions.cs:186).
    return None


def import_conversation(endpoint: str, token: str, conv: dict, tag: bool,
                        include_tool_items: bool = False) -> dict:
    root = base(endpoint)

    replayable, skipped, tool_skipped = [], 0, 0
    for item in conv["items"]:
        mapped = to_input_item(item, include_tool_items=include_tool_items)
        if mapped is None:
            skipped += 1
            if item.get("type") in ("function_call", "function_call_output"):
                tool_skipped += 1
        else:
            replayable.append(mapped)

    metadata = dict(conv.get("metadata") or {})
    if tag:
        # Metadata is the only place the original id survives; conversation ids
        # are server-minted and cannot be supplied on create.
        metadata["migrated_from"] = conv["source_id"]
        if conv.get("created_at"):
            metadata["migrated_source_created_at"] = str(conv["created_at"])

    head, tail = replayable[:MAX_ITEMS_ON_CREATE], replayable[MAX_ITEMS_ON_CREATE:]

    created = request("POST", f"{root}/conversations", token,
                      {"metadata": metadata, "items": head})
    new_id = created["id"]

    for start in range(0, len(tail), ITEMS_PER_BATCH):
        chunk = tail[start:start + ITEMS_PER_BATCH]
        request("POST", f"{root}/conversations/{new_id}/items", token, {"items": chunk})

    return {
        "source_id": conv["source_id"],
        "target_id": new_id,
        "items_source": len(conv["items"]),
        "items_replayed": len(replayable),
        "items_skipped": skipped,
        "tool_items_skipped": tool_skipped,
    }


def cmd_import(args: argparse.Namespace) -> int:
    token = get_token()
    with open(args.infile, encoding="utf-8") as fh:
        bundle = json.load(fh)

    results = []
    for conv in bundle["conversations"]:
        res = import_conversation(args.endpoint, token, conv, tag=not args.no_tag,
                                  include_tool_items=args.include_tool_items)
        results.append(res)
        note = f", {res['items_skipped']} not replayable" if res["items_skipped"] else ""
        print(f"{res['source_id']} -> {res['target_id']} "
              f"({res['items_replayed']} item(s){note})", file=sys.stderr)
        if res["tool_items_skipped"] and not args.include_tool_items:
            print(f"  note: skipped {res['tool_items_skipped']} tool item(s); replaying them "
                  f"makes responses.create fail with HTTP 500 on this conversation. "
                  f"Use --include-tool-items to force.", file=sys.stderr)

    mapping = {
        "source_endpoint": bundle.get("source_endpoint"),
        "target_endpoint": args.endpoint,
        "imported_at": int(time.time()),
        "conversations": results,
    }
    with open(args.map, "w", encoding="utf-8") as fh:
        json.dump(mapping, fh, indent=2)
    print(f"wrote {args.map}: {len(results)} conversation(s) migrated")
    return 0


# --------------------------------------------------------------------------- verify


def cmd_verify(args: argparse.Namespace) -> int:
    token = get_token()
    with open(args.infile, encoding="utf-8") as fh:
        bundle = json.load(fh)
    with open(args.map, encoding="utf-8") as fh:
        mapping = json.load(fh)

    by_source = {c["source_id"]: c for c in bundle["conversations"]}
    failures = 0

    for entry in mapping["conversations"]:
        src = by_source[entry["source_id"]]
        target = export_conversation(args.endpoint, token, entry["target_id"])

        expected = [to_input_item(i, args.include_tool_items) for i in src["items"]]
        expected = [e for e in expected if e is not None]
        actual = [to_input_item(i, args.include_tool_items) for i in target["items"]]
        actual = [a for a in actual if a is not None]

        def sig(items):
            return [(i.get("role") or i.get("type"),
                     "".join(p.get("text", "") for p in i.get("content", []))
                     if isinstance(i.get("content"), list) else "")
                    for i in items]

        exp_sig, act_sig = sig(expected), sig(actual)
        if exp_sig == act_sig:
            roles = sorted({r for r, _ in act_sig})
            print(f"OK   {entry['source_id']} -> {entry['target_id']}: "
                  f"{len(act_sig)} item(s), roles={roles}")
        else:
            failures += 1
            print(f"FAIL {entry['source_id']} -> {entry['target_id']}: "
                  f"expected {len(exp_sig)} item(s), found {len(act_sig)}")
            for i, (e, a) in enumerate(zip(exp_sig, act_sig)):
                if e != a:
                    print(f"       first difference at {i}: {e!r} != {a!r}")
                    break

    if failures:
        print(f"\n{failures} conversation(s) did not match", file=sys.stderr)
        return 1
    print(f"\nall {len(mapping['conversations'])} conversation(s) matched")
    return 0


# --------------------------------------------------------------------------- cli


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Move Foundry conversation history between projects or regions.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    exp = sub.add_parser("export", help="read conversations out of a project")
    exp.add_argument("--endpoint", required=True, help="project endpoint URL")
    exp.add_argument("--conversation", action="append", default=[],
                     help="conversation id (repeatable)")
    exp.add_argument("--all", action="store_true", help="export every conversation")
    exp.add_argument("--out", required=True)
    exp.set_defaults(func=cmd_export)

    imp = sub.add_parser("import", help="replay conversations into a project")
    imp.add_argument("--endpoint", required=True, help="target project endpoint URL")
    imp.add_argument("--in", dest="infile", required=True)
    imp.add_argument("--map", required=True, help="where to write the id map")
    imp.add_argument("--no-tag", action="store_true",
                     help="do not record the source id in metadata")
    imp.add_argument("--include-tool-items", action="store_true",
                     help="replay function_call/function_call_output items. Off by "
                          "default: the conversations API accepts them, but "
                          "responses.create then fails with HTTP 500 on that "
                          "conversation. Archive-only.")
    imp.set_defaults(func=cmd_import)

    ver = sub.add_parser("verify", help="compare a migrated copy against the export")
    ver.add_argument("--endpoint", required=True, help="target project endpoint URL")
    ver.add_argument("--in", dest="infile", required=True)
    ver.add_argument("--map", required=True)
    ver.add_argument("--include-tool-items", action="store_true",
                     help="match the flag used at import time")
    ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    if args.cmd == "export" and not args.all and not args.conversation:
        parser.error("export needs --conversation or --all")

    try:
        return args.func(args)
    except FoundryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
