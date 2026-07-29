#!/usr/bin/env python3
"""Offline checks for the item-mapping logic in foundry_conv_migrate.

These use payload shapes taken from the service's own E2E tests
(Tests/E2E.Tests/http/V2/conversation-items*.http, memory/memory-*.http)
so the mapping is validated against the real wire format rather than a guess.

Run: python tests/test_mapping.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from foundry_conv_migrate import MAX_ITEMS_ON_CREATE, to_input_item

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"{name}\n     got:  {got!r}\n     want: {want!r}")


# A user turn as returned by conversations/{id}/items.
check(
    "user message",
    to_input_item({
        "id": "msg_1", "type": "message", "role": "user", "status": "completed",
        "content": [{"type": "input_text", "text": "Hello!"}],
    }),
    {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "Hello!"}]},
)

# The important one: an assistant turn must survive replay with its role intact
# and must not be rewritten into a user turn.
check(
    "assistant message keeps role and output_text",
    to_input_item({
        "id": "msg_2", "type": "message", "role": "assistant", "status": "completed",
        "response_id": "resp_x", "agent_reference": {"name": "a", "version": "1"},
        "content": [{"type": "output_text", "text": "Hi, how can I help?", "annotations": []}],
    }),
    {"type": "message", "role": "assistant",
     "content": [{"type": "output_text", "text": "Hi, how can I help?", "annotations": []}]},
)

# memory-operations.http stores content as a bare string.
check(
    "string content",
    to_input_item({"type": "message", "role": "assistant", "content": "Seattle has a great music scene."}),
    {"type": "message", "role": "assistant",
     "content": [{"type": "input_text", "text": "Seattle has a great music scene."}]},
)

check(
    "tool role preserved",
    to_input_item({"type": "message", "role": "tool",
                   "content": [{"type": "output_text", "text": "42"}]}),
    {"type": "message", "role": "tool",
     "content": [{"type": "output_text", "text": "42", "annotations": []}]},
)

# Sweden Central rejects output_text without annotations while East US 2 accepts
# it, so annotations must always be emitted even when the source omitted them.
check(
    "annotations injected when source omits them",
    to_input_item({"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "x"}]})["content"][0],
    {"type": "output_text", "text": "x", "annotations": []},
)

check(
    "existing annotations preserved",
    to_input_item({"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "x",
                                "annotations": [{"type": "url_citation", "url": "https://e.com"}]}]})["content"][0],
    {"type": "output_text", "text": "x",
     "annotations": [{"type": "url_citation", "url": "https://e.com"}]},
)

# input_text must not gain annotations; only output_text is validated that way.
check(
    "input_text has no annotations",
    "annotations" in to_input_item({"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": "x"}]})["content"][0],
    False,
)

check(
    "function call skipped by default",
    to_input_item({"id": "fc_1", "type": "function_call", "name": "get_weather",
                   "arguments": '{"city":"Seattle"}', "call_id": "call_1", "status": "completed"}),
    None,
)

check(
    "function call mapped when explicitly included",
    to_input_item({"id": "fc_1", "type": "function_call", "name": "get_weather",
                   "arguments": '{"city":"Seattle"}', "call_id": "call_1", "status": "completed"},
                  include_tool_items=True),
    {"type": "function_call", "name": "get_weather",
     "arguments": '{"city":"Seattle"}', "call_id": "call_1"},
)

check(
    "function call output skipped by default",
    to_input_item({"id": "fco_1", "type": "function_call_output",
                   "call_id": "call_1", "output": "18C"}),
    None,
)

check(
    "function call output mapped when explicitly included",
    to_input_item({"id": "fco_1", "type": "function_call_output",
                   "call_id": "call_1", "output": "18C"}, include_tool_items=True),
    {"type": "function_call_output", "call_id": "call_1", "output": "18C"},
)

# Reasoning traces are runtime-only; InputItemParamExtensions.cs:186 rejects
# unsupported input types, so they must be dropped rather than replayed.
check("reasoning dropped", to_input_item({"id": "rs_1", "type": "reasoning", "summary": []}), None)
check("empty content dropped", to_input_item({"type": "message", "role": "user", "content": []}), None)

# Server-owned fields must never leak into the replay payload.
mapped = to_input_item({
    "id": "msg_9", "created_at": 123, "object": "conversation.item",
    "response_id": "resp_1", "created_by": "x", "agent_reference": {"name": "a"},
    "type": "message", "role": "assistant",
    "content": [{"type": "output_text", "text": "t"}],
})
leaked = {"id", "created_at", "object", "response_id", "created_by", "agent_reference"} & set(mapped)
check("no server-owned fields leak", leaked, set())

# Chunking must respect the documented create cap.
items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": str(i)}]}
         for i in range(47)]
head, tail = items[:MAX_ITEMS_ON_CREATE], items[MAX_ITEMS_ON_CREATE:]
check("create batch within cap", len(head) <= 20, True)
check("remainder chunked", len(head) + len(tail), 47)

if failures:
    print(f"{len(failures)} check(s) failed:\n")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("all mapping checks passed")
