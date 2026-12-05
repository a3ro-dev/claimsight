"""GET with a disk cache, so re-running a stage never re-spends a SerpAPI search."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

CACHE = Path(__file__).resolve().parent.parent / ".cache"
SECRET_PARAMS = {"api_key", "key"}


async def cached_get(client: httpx.AsyncClient, url: str, params: dict, row: dict | None = None) -> dict:
    """Returns {"json": ..., "retrieved_at": ISO time of the real request}. Cached forever: prices carry their own date."""
    public = {k: v for k, v in sorted(params.items()) if k not in SECRET_PARAMS}
    key = hashlib.sha256(json.dumps([url, public]).encode()).hexdigest()[:32]
    path = CACHE / f"{key}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    for attempt in range(3):
        try:
            r = await client.get(url, params=params, timeout=40)
            if r.status_code < 500 and r.status_code != 429:
                break
        except httpx.TransportError:
            if attempt == 2:
                raise
        await asyncio.sleep(2 * (attempt + 1))
    r.raise_for_status()
    out = {"json": r.json(), "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if row is not None and "serpapi.com" in url:
        row["searches"] += 1
    row and row.update(calls=row["calls"] + 1)
    error = out["json"].get("error", "") if isinstance(out["json"], dict) else ""
    if error and "returned any results" not in error:  # quota/bad-key replies would otherwise be served forever
        return out
    CACHE.mkdir(exist_ok=True)
    path.write_text(json.dumps(out), encoding="utf-8")
    return out
