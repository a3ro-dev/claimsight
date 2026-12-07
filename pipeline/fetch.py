"""HTTP with a one-day disk cache: re-running a stage the same day never re-spends a search, and prices stay live."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

CACHE = Path(__file__).resolve().parent.parent / ".cache"
SECRET_PARAMS = {"api_key", "key"}
MAX_AGE = timedelta(days=1)


async def cached_get(client: httpx.AsyncClient, url: str, params: dict, row: dict | None = None) -> dict:
    """Returns {"json": ..., "retrieved_at": ISO time of the real request}. Cached for MAX_AGE."""
    public = {k: v for k, v in sorted(params.items()) if k not in SECRET_PARAMS}
    return await _cached(lambda: client.get(url, params=params, timeout=40), [url, public], row)


async def cached_post(client: httpx.AsyncClient, url: str, body: dict, headers: dict, row: dict | None = None) -> dict:
    """POST twin for the gateway's search tools (the key travels in headers, never in the cached body).
    A live call also returns "fresh": True so the caller can book its cost; cache hits cost nothing."""
    return await _cached(lambda: client.post(url, json=body, headers=headers, timeout=120), [url, body], row)


async def _cached(send, key_parts: list, row: dict | None) -> dict:
    key = hashlib.sha256(json.dumps(key_parts, sort_keys=True).encode()).hexdigest()[:32]
    path = CACHE / f"{key}.json"
    if path.exists():
        hit = json.loads(path.read_text(encoding="utf-8"))
        if datetime.now(timezone.utc) - datetime.fromisoformat(hit["retrieved_at"]) < MAX_AGE:
            return hit
    data = None
    for attempt in range(3):
        try:
            r = await send()
            if r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
                data = r.json()  # Open Library under load answers 200 with an empty body: retried like a 5xx
                break
        except httpx.TransportError:
            if attempt == 2:
                raise
        except ValueError:
            pass
        await asyncio.sleep(2 * (attempt + 1))
    if data is None:
        r.raise_for_status()
        raise httpx.DecodingError(f"no JSON from {r.request.url.host} after 3 tries")
    out = {"json": data, "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    row and row.update(calls=row["calls"] + 1)
    error = out["json"].get("error", "") if isinstance(out["json"], dict) else ""
    if error and "returned any results" not in error:  # quota/bad-key replies would otherwise be served forever
        return out
    if isinstance(out["json"], dict) and out["json"].get("numFound") == 0:  # an overloaded Open Library also says "0 found"
        return out
    CACHE.mkdir(exist_ok=True)
    path.write_text(json.dumps(out), encoding="utf-8")
    return {**out, "fresh": True}
