"""Seeds a Foundry project with a realistic agent conversation.

Creates a prompt agent, drives real turns through responses.create so the
conversation contains genuine model-generated assistant items, then appends a
tool-call pair directly so the export/import path is exercised against every
replayable item type.

Request shapes are taken from the service's own E2E tests, not inferred:
  agent create  -> Tests/E2E.Tests/http/V2/agentEndpoint/endpoint-update.http:30-40
  responses     -> Tests/E2E.Tests/http/V2/promptAgents/basic-tool-choice.http:590-608

Usage:
    python seed_history.py --endpoint <project-endpoint> --model gpt-5-mini --turns 6
"""

import argparse
import json
import sys
import uuid

from foundry_conv_migrate import get_token, request

PROMPTS = [
    "I'm planning a 3-day trip to Lisbon. Give me a one-line summary of day 1.",
    "What neighbourhood should I stay in? One sentence.",
    "Is a Navegante card worth it for 3 days? Answer in one sentence.",
    "Name one day trip outside the city. One sentence.",
    "What's one dish I must try? One sentence.",
    "Summarise everything you've told me so far in two lines.",
    "How much cash should I carry per day? One sentence.",
    "What's the weather like in October? One sentence.",
]


def create_agent(token, endpoint, model):
    name = f"convtest-{uuid.uuid4().hex[:12]}"
    body = {
        "name": name,
        "displayName": "Conversation migration test agent",
        "description": "Seeds conversation history for export/import verification.",
        "definition": {
            "kind": "prompt",
            "model": model,
            "instructions": (
                "You are a concise travel assistant. Always answer in one or two "
                "short sentences. Never use bullet points."
            ),
        },
    }
    return request("POST", f"{endpoint}/agents?api-version=v1", token, body)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--model", default="gpt-5-mini")
    ap.add_argument("--turns", type=int, default=6)
    ap.add_argument("--out", default="seeded.json")
    args = ap.parse_args()

    token = get_token()

    agent = create_agent(token, args.endpoint, args.model)
    agent_name = agent.get("name")
    # POST /agents returns the agent envelope; the version lives under versions.latest.
    agent_version = (agent.get("versions", {}).get("latest", {}) or {}).get("version") \
        or agent.get("version")
    print(f"agent {agent_name} version {agent_version}")

    conv = request("POST", f"{args.endpoint}/openai/v1/conversations", token,
                   {"metadata": {"seed": "travel"}})
    cid = conv["id"]
    print(f"conversation {cid}")

    for i, prompt in enumerate(PROMPTS[: args.turns], 1):
        body = {
            "agent_reference": {
                "type": "agent_reference",
                "name": agent_name,
                "version": agent_version,
            },
            "conversation": cid,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                }
            ],
            "stream": False,
        }
        resp = request("POST", f"{args.endpoint}/openai/v1/responses", token, body)
        texts = [
            c.get("text", "")
            for o in resp.get("output", [])
            for c in (o.get("content") or [])
            if c.get("type") == "output_text"
        ]
        print(f"  turn {i}: {resp.get('status')} -> {' '.join(texts)[:80]}")

    # Append a tool-call pair directly so the export covers function_call and
    # function_call_output, which a prompt agent without tools would never emit.
    call_id = f"call_{uuid.uuid4().hex[:16]}"
    request(
        "POST",
        f"{args.endpoint}/openai/v1/conversations/{cid}/items",
        token,
        {
            "items": [
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": "get_weather",
                    "arguments": json.dumps({"city": "Lisbon", "month": "October"}),
                },
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps({"high_c": 22, "low_c": 15, "rain_days": 8}),
                },
            ]
        },
    )
    print("  appended function_call + function_call_output")

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "endpoint": args.endpoint,
                "agent_name": agent_name,
                "agent_version": agent_version,
                "conversation_id": cid,
                "model": args.model,
            },
            fh,
            indent=2,
        )
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
