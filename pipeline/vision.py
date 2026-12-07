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
Return compact JSON: {{"s": [...], "i": [...]}}.

"s": one array per individual book whose spine or edge is visible, including books lying flat or stacked:
  [ymin, xmin, ymax, xmax, "text", "publisher", "u" or "f"]
  Box in 0-1000 image coordinates, tight around that one spine. "u" = upright, "f" = lying flat.
  "text" = the words printed on the spine exactly as you can read them (title and author), "" if you cannot read them.
  "publisher" = publisher name or logo text if readable, else "".
  Never complete, correct or guess text from your knowledge of books. Copy only letters you can see. A blurry spine is "".
  Box every book separately, readable or not. Skip books cut off by the image edge by more than half.

"i": one array per visible object that is not a book:
  [ymin, xmin, ymax, xmax, "category", "description", "material", "brand_model"]
  category is one of {CATEGORIES}. brand_model only if printed text or a logo is legible, else "".
  Bookcases and shelving units are category shelving. Framed pictures, posters and portraits are art.
Output JSON only, no spaces."""

_prices: dict[str, tuple[float, float]] = {}


async def model_prices(client: httpx.AsyncClient, model: str) -> tuple[float, float]:
    """USD per input/output token, read from the gateway's own model list, not hardcoded."""
    if model not in _prices:
        r = await client.get(f"{GATEWAY}/models")
        r.raise_for_status()
        p = next((m.get("pricing") for m in r.json()["data"] if m["id"] == model), None)
        if not p:  # a $0 vision line in the cost table would be a wrong number, not a missing one
            raise RuntimeError(f"{model} has no price in the gateway model list; set VISION_MODEL to a listed model")
        _prices[model] = (float(p["input"]), float(p["output"]))
    return _prices[model]


async def read_frame(client: httpx.AsyncClient, model: str, jpeg: bytes) -> tuple[dict, dict]:
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "reasoning": {"effort": "minimal"},  # reading text off spines needs eyes, not thinking; thinking tokens were 1/3 of the bill
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
        ]}],
    }
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    for _ in range(2):  # cut-off or broken JSON gets one more try; still broken -> the packet queues the frame
        for attempt in range(3):
            r = await client.post(f"{GATEWAY}/chat/completions", json=body)
            if r.status_code < 500 and r.status_code != 429:
                break
            await asyncio.sleep(2 * (attempt + 1))
        r.raise_for_status()
        data = r.json()
        for k in usage:
            usage[k] += (data.get("usage") or {}).get(k, 0)
        text = data["choices"][0]["message"]["content"].strip()
        text = text.removeprefix("```json").removeprefix("```").removesuffix("```")
        try:
            out = json.loads(text)
            if isinstance(out, dict):
                return out, usage
        except json.JSONDecodeError:
            pass
    return {"error": "unparseable model output"}, usage


def box_to_px(box_2d, w: int, h: int) -> list[float] | None:
    try:
        y0, x0, y1, x1 = (float(v) for v in box_2d)
    except (TypeError, ValueError):
        return None
    if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
        return None
    return [x0 / 1000 * w, y0 / 1000 * h, x1 / 1000 * w, y1 / 1000 * h]


def parse(out: dict, w: int, h: int) -> dict:
    """Compact arrays from the model -> the dicts measure.py reads. Malformed rows are dropped, not repaired."""
    spines, items = [], []
    rows = [r for r in (out.get("s") or []) + (out.get("i") or []) if isinstance(r, list)]
    # The model sometimes files an item under "s": a spine row ends in "u"/"f", an item row has a category there instead.
    for r in [r for r in rows if len(r) == 7 and r[6] in ("u", "f")]:
        if (px := box_to_px(r[:4], w, h)):
            text = str(r[4] or "").strip()
            spines.append({"box_px": px, "text": text, "publisher": str(r[5] or "").strip(),
                           "orientation": "flat" if r[6] == "f" else "upright", "legible": bool(text)})
    for r in [r for r in rows if len(r) >= 8]:
        if (px := box_to_px(r[:4], w, h)):
            items.append({"box_px": px, "category": str(r[4]), "description": str(r[5]), "material": str(r[6]), "brand_model": str(r[7] or "")})
    return {"spines": spines, "items": items}


async def vision(run_dir: Path, frames: list[dict], row: dict) -> dict:
    model = os.getenv("VISION_MODEL", "google/gemini-3.8-flash")
    headers = {"Authorization": f"Bearer {os.environ['AI_GATEWAY_API_KEY']}"}
    sem = asyncio.Semaphore(10)
    async with httpx.AsyncClient(headers=headers, timeout=90) as client:
        price_in, price_out = await model_prices(client, model)

        async def one(f):
            async with sem:
                out, usage = await read_frame(client, model, (Path(run_dir) / f["file"]).read_bytes())
            row["calls"] += 1
            row["in_tokens"] += usage.get("prompt_tokens", 0)
            row["out_tokens"] += usage.get("completion_tokens", 0)
            row["usd"] += usage.get("prompt_tokens", 0) * price_in + usage.get("completion_tokens", 0) * price_out
            return f["frame_id"], out  # raw model output; measure parses it, so a parser fix never re-pays for vision

        results = dict(await asyncio.gather(*(one(f) for f in frames)))
    row["model"] = model
    (Path(run_dir) / "vision.json").write_text(json.dumps(results, indent=1))
    return results
