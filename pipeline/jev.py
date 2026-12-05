"""Yes/no checks with TypeSafe Jev through the Vercel AI Gateway (/v1/evaluate).

Jev returns a calibrated probability per question, never text, so it can veto a match but cannot invent a title or a price.
One call per decision, all options of that decision batched as separate questions.
"""

from __future__ import annotations

import os

import httpx

URL = "https://ai-gateway.vercel.sh/v1/evaluate"
MODEL = "typesafe-ai/jev"


async def ask(client: httpx.AsyncClient, state: str, questions: dict[str, str], row: dict) -> dict[str, float]:
    """{name: instruction} -> {name: probability that the statement is true}. Raises httpx.HTTPError on failure."""
    body = {"model": MODEL, "state": state,
            "questions": {k: {"type": "boolean", "instructions": v} for k, v in questions.items()}}
    r = await client.post(URL, json=body, headers={"Authorization": f"Bearer {os.environ['AI_GATEWAY_API_KEY']}"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    row["jev_calls"] = row.get("jev_calls", 0) + 1
    row["usd"] += float(((data.get("providerMetadata") or {}).get("gateway") or {}).get("cost") or 0)  # the gateway reports the exact charge
    return {k: float(v.get("probability", 0)) for k, v in data["answers"].items()}
