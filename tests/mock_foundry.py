#!/usr/bin/env python3
"""A minimal stand-in for the Foundry conversations API, for offline testing.

Implements only what foundry_conv_migrate touches, and enforces the same
server-side rules the real service does, so the tool's chunking and pagination
can be exercised without network access:

  * conversation ids are server-minted (client cannot supply one)
  * conversations.create rejects >20 items
  * list endpoints are cursor-paginated and clamp limit to 100
  * items carry no created_at
  * assistant / tool roles are accepted on write

Run: python mock_foundry.py [port]
"""

import json
import re
import sys
import itertools
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

MAX_ITEMS_ON_CREATE = 20
MAX_PAGE = 100
VALID_ROLES = {"unknown", "user", "assistant", "system",
               "critic", "discriminator", "developer", "tool"}

_lock = threading.Lock()
_counter = itertools.count(1)
CONVERSATIONS: dict[str, dict] = {}


def new_id(prefix: str) -> str:
    with _lock:
        return f"{prefix}_{next(_counter):08x}"


def store_items(conv_id: str, items: list) -> list:
    stored = []
    for item in items:
        role = item.get("role")
        if item.get("type") in ("message", None) and role not in VALID_ROLES:
            raise ValueError(f"role '{role}' is not valid")
        rec = dict(item)
        rec["id"] = new_id("msg" if item.get("type", "message") == "message" else "item")
        rec["object"] = "conversation.item"
        rec.setdefault("status", "completed")
        # deliberately no created_at - matches the real server response
        stored.append(rec)
    CONVERSATIONS[conv_id]["items"].extend(stored)
    return stored


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        self._send(code, {"error": {"message": msg}})

    def _paged(self, records, query):
        limit = min(int(query.get("limit", ["100"])[0]), MAX_PAGE)
        after = query.get("after", [None])[0]
        order = query.get("order", ["desc"])[0]
        data = list(records) if order == "asc" else list(reversed(records))
        if after:
            ids = [r["id"] for r in data]
            if after not in ids:
                return self._error(400, f"cursor '{after}' not found")
            data = data[ids.index(after) + 1:]
        page = data[:limit]
        self._send(200, {
            "object": "list", "data": page,
            "has_more": len(data) > limit,
            "first_id": page[0]["id"] if page else None,
            "last_id": page[-1]["id"] if page else None,
        })

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if re.fullmatch(r"/openai/v1/conversations", path):
            convs = [{"id": c["id"], "object": "conversation",
                      "created_at": c["created_at"], "metadata": c["metadata"]}
                     for c in CONVERSATIONS.values()]
            return self._paged(convs, query)

        m = re.fullmatch(r"/openai/v1/conversations/([^/]+)", path)
        if m:
            conv = CONVERSATIONS.get(m.group(1))
            if not conv:
                return self._error(404, "conversation not found")
            return self._send(200, {"id": conv["id"], "object": "conversation",
                                    "created_at": conv["created_at"],
                                    "metadata": conv["metadata"]})

        m = re.fullmatch(r"/openai/v1/conversations/([^/]+)/items", path)
        if m:
            conv = CONVERSATIONS.get(m.group(1))
            if not conv:
                return self._error(404, "conversation not found")
            return self._paged(conv["items"], query)

        self._error(404, "no such route")

    def do_POST(self):
        from urllib.parse import urlparse
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")

        if re.fullmatch(r"/openai/v1/conversations", path):
            items = body.get("items") or []
            if len(items) > MAX_ITEMS_ON_CREATE:
                return self._error(
                    400, "Cannot create conversation with more than 20 items in single request")
            if "id" in body:
                return self._error(400, "id is not an accepted property on create")
            cid = new_id("conv")
            CONVERSATIONS[cid] = {"id": cid, "created_at": 1700000000,
                                  "metadata": body.get("metadata") or {}, "items": []}
            try:
                store_items(cid, items)
            except ValueError as exc:
                del CONVERSATIONS[cid]
                return self._error(400, str(exc))
            return self._send(200, {"id": cid, "object": "conversation",
                                    "created_at": CONVERSATIONS[cid]["created_at"],
                                    "metadata": CONVERSATIONS[cid]["metadata"]})

        m = re.fullmatch(r"/openai/v1/conversations/([^/]+)/items", path)
        if m:
            conv = CONVERSATIONS.get(m.group(1))
            if not conv:
                return self._error(404, "conversation not found")
            try:
                stored = store_items(conv["id"], body.get("items") or [])
            except ValueError as exc:
                return self._error(400, str(exc))
            return self._send(200, {"object": "list", "data": stored})

        self._error(404, "no such route")


def seed(n_items: int) -> str:
    """Create a source conversation with a realistic mixed transcript."""
    cid = new_id("conv")
    CONVERSATIONS[cid] = {"id": cid, "created_at": 1699990000,
                          "metadata": {"env": "staging", "team": "contoso"}, "items": []}
    items = []
    for i in range(n_items // 2):
        items.append({"type": "message", "role": "user",
                      "content": [{"type": "input_text", "text": f"user turn {i}"}]})
        items.append({"type": "message", "role": "assistant",
                      "content": [{"type": "output_text", "text": f"assistant turn {i}",
                                   "annotations": []}]})
    items.append({"type": "function_call", "name": "lookup_patient",
                  "arguments": '{"id":"p-1"}', "call_id": "call_1"})
    items.append({"type": "function_call_output", "call_id": "call_1", "output": "found"})
    items.append({"type": "reasoning", "summary": []})  # must be skipped by the tool
    store_items(cid, items)
    return cid


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    source = seed(int(sys.argv[2]) if len(sys.argv) > 2 else 46)
    print(f"mock listening on {port}; seeded source conversation {source} "
          f"with {len(CONVERSATIONS[source]['items'])} items", flush=True)
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
