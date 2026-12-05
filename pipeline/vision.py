"""One vision call per selected frame: spine boxes + the text actually printed on them, and non-book items.

The model only reads and boxes. It never names a book it cannot read and never gives sizes or prices.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path

import httpx

GATEWAY = "https://ai-gateway.vercel.sh/v1"
CATEGORIES = "shelving, furniture, lighting, art, rug, electronics, appliance, decor, other"

PROMPT = f"""You are reading one photo from a sweep of a home library for an insurance inventory.
Return JSON: {{"spines": [...], "items": [...]}}.

spines: one entry per individual book whose spine or edge is visible, including books lying flat or stacked.
  {{"box_2d": [ymin, xmin, ymax, xmax] (0-1000, tight around that one spine),
    "text": exact text printed on the spine as you can read it (title, author, publisher marks), "" if unreadable,
    "publisher": publisher name or logo text on the spine if readable else "",
    "orientation": "upright" or "flat",
    "legible": true only if you can read the title letters}}
  Never complete, correct or guess text from your knowledge of books. Copy only letters you can see. A blurry spine is "" and legible false.
  Box every book separately, even unreadable ones. Do not box books cut off by the image edge by more than half.

items: every visible object that is not a book: {{"box_2d": [...], "category": one of {CATEGORIES},
  "description": short plain description, "material": main visible material or "",
  "brand_model": brand/model ONLY if printed text or a logo is legible in the photo, else ""}}.
  Shelving units and bookcases are items (category shelving). Framed pictures, posters and portraits are art.
Output JSON only."""

_prices: dict[str, tuple[float, float]] = {}


async def model_prices(client: httpx.AsyncClient, model: str) -> tuple[float, float]:
    """USD per input/output token, read from the gateway's own model list, not hardcoded."""
    if model not in _prices:
        r = await client.get(f"{GATEWAY}/models")
        p = next((m.get("pricing", {}) for m in r.json()["data"] if m["id"] == model), {})
        _prices[model] = (float(p.get("input", 0)), float(p.get("output", 0)))
    return _prices[model]


async def read_frame(client: httpx.AsyncClient, model: str, jpeg: bytes) -> tuple[dict, dict]:
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
        ]}],
    }
    for attempt in range(3):
        r = await client.post(f"{GATEWAY}/chat/completions", json=body)
        if r.status_code < 500 and r.status_code != 429:
            break
        await asyncio.sleep(2 * (attempt + 1))
    r.raise_for_status()
    data = r.json()
    text = data["choices"][0]["message"]["content"].strip()
    text = text.removeprefix("```json").removeprefix("```").removesuffix("```")
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        out = {"spines": [], "items": [], "error": "unparseable model output"}
    return out, data.get("usage", {})


def box_to_px(box_2d, w: int, h: int) -> list[float] | None:
    try:
        y0, x0, y1, x1 = (float(v) for v in box_2d)
    except (TypeError, ValueError):
        return None
    if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
        return None
    return [x0 / 1000 * w, y0 / 1000 * h, x1 / 1000 * w, y1 / 1000 * h]


async def vision(run_dir: Path, frames: list[dict], row: dict) -> dict:
    model = os.getenv("VISION_MODEL", "google/gemini-3.8-flash")
    headers = {"Authorization": f"Bearer {os.environ['AI_GATEWAY_API_KEY']}"}
    sem = asyncio.Semaphore(6)
    async with httpx.AsyncClient(headers=headers, timeout=90) as client:
        price_in, price_out = await model_prices(client, model)

        async def one(f):
            async with sem:
                out, usage = await read_frame(client, model, (Path(run_dir) / f["file"]).read_bytes())
            row["calls"] += 1
            row["in_tokens"] += usage.get("prompt_tokens", 0)
            row["out_tokens"] += usage.get("completion_tokens", 0)
            row["usd"] += usage.get("prompt_tokens", 0) * price_in + usage.get("completion_tokens", 0) * price_out
            for key in ("spines", "items"):
                kept = []
                for d in out.get(key) or []:
                    px = box_to_px(d.get("box_2d"), f["w"], f["h"])
                    if px:
                        kept.append({**d, "box_px": px})
                out[key] = kept
            return f["frame_id"], out

        results = dict(await asyncio.gather(*(one(f) for f in frames)))
    row["model"] = model
    (Path(run_dir) / "vision.json").write_text(json.dumps(results, indent=1))
    return results
