"""Spine text -> a catalogued work (Open Library), only when the spine itself supports the match.

Confidence is computed here, from words on the spine, never by a model. Below ID_MIN_CONF the book stays
unidentified with an empty title: a blank costs less than a confidently wrong title.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

import httpx

from pipeline.fetch import cached_get

OL = "https://openlibrary.org"
STOP = {"the", "a", "an", "of", "and", "by", "in", "on", "to", "for", "with", "edition", "paperback", "hardcover", "vol", "volume"}


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if t not in STOP and len(t) > 1]


def _has(token: str, pool: set[str]) -> bool:
    # Spine OCR drops or swaps a letter now and then; 0.85 still rejects different words.
    return token in pool or any(len(p) > 3 and SequenceMatcher(None, token, p).ratio() >= 0.85 for p in pool)


def confidence(spine: str, title: str, authors: list[str]) -> float:
    spine_tok = set(tokens(spine))
    title_tok = tokens(title.split(":")[0])
    if not spine_tok or not title_tok:
        return 0.0
    title_cov = sum(_has(t, spine_tok) for t in title_tok) / len(title_tok)
    author_tok = {t for a in authors[:2] for t in tokens(a)}
    author_hit = any(_has(t, spine_tok) for t in author_tok)
    explained = sum(_has(t, set(title_tok) | author_tok) for t in spine_tok) / len(spine_tok)
    score = 0.6 * title_cov + 0.25 * author_hit + 0.15 * explained
    if len(title_tok) == 1 and not author_hit:
        score *= 0.8  # one-word titles ("Emma", "Dune") match too many works without the author on the spine
    return round(score, 3)


def parse_dims(text: str) -> dict | None:
    """Open Library physical_dimensions, e.g. '19.8 x 12.9 x 2.4 centimeters' (height x width x thickness)."""
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text or "")]
    if len(nums) < 3:
        return None
    k = 2.54 if "inch" in text.lower() else 1.0
    return {"h": round(nums[0] * k, 1), "t": round(nums[2] * k, 1)}


async def _identify_one(client, book: dict, min_conf: float, row: dict) -> dict:
    out = {"id": book["id"], "status": "unidentified", "title": "", "author": "", "publisher": "", "edition": "", "isbn": "",
           "id_confidence": 0.0, "first_publish_year": None, "catalog": {"source": "", "url": ""}, "catalog_dims_cm": None,
           "spine_height_cm": book["spine_height_cm"], "spine_thickness_cm": book["spine_thickness_cm"], "dims_method": book["dims_method"]}
    if not book["legible"] or len(tokens(book["spine_text"])) < 1:
        return out
    res = await cached_get(client, f"{OL}/search.json", {"q": book["spine_text"], "limit": 5,
                                                         "fields": "key,title,author_name,publisher,first_publish_year,isbn"}, row)
    docs = res["json"].get("docs") or []
    scored = sorted(((confidence(book["spine_text"], d.get("title", ""), d.get("author_name") or []), d) for d in docs),
                    key=lambda x: -x[0])
    if not scored:
        return out
    conf, doc = scored[0]
    out["id_confidence"] = conf
    if conf < min_conf:
        return out
    out.update(status="identified", title=doc.get("title", ""), author=", ".join((doc.get("author_name") or [])[:2]),
               first_publish_year=doc.get("first_publish_year"),
               catalog={"source": "Open Library", "url": f"{OL}{doc['key']}"})
    pub = set(tokens(book.get("publisher_text", "")))
    if pub or book["spine_height_cm"] is None:
        eds = (await cached_get(client, f"{OL}{doc['key']}/editions.json", {"limit": 50}, row))["json"].get("entries") or []
        match = next((e for e in eds if pub and any(pub & set(tokens(p)) for p in e.get("publishers") or [])), None)
        if match:
            # Edition only when the publisher printed on the spine matches; otherwise stay at work level.
            out.update(publisher=(match.get("publishers") or [""])[0],
                       edition=" ".join(x for x in [(match.get("publishers") or [""])[0], match.get("publish_date", "")] if x),
                       isbn=((match.get("isbn_13") or match.get("isbn_10") or [""])[0]),
                       catalog_dims_cm=parse_dims(match.get("physical_dimensions", "")))
        elif book["spine_height_cm"] is None:
            sizes = [d for d in (parse_dims(e.get("physical_dimensions", "")) for e in eds) if d]
            if sizes:  # shortcut: median over editions when the edition is unknown; formats vary ~15%, so only a fallback scale.
                out["catalog_dims_cm"] = {"h": median(d["h"] for d in sizes), "t": median(d["t"] for d in sizes)}
    return out


def _backfill_dims(books: list[dict], ids: dict[str, dict]) -> None:
    """No ARCore: books of known catalog size in the same frame are the reference object."""
    by_frame: dict[str, list[float]] = {}
    for b in books:
        i = ids[b["id"]]
        if i["catalog_dims_cm"] and b["orientation"] == "upright":
            by_frame.setdefault(b["frame_ref"], []).append((b["box_px"][3] - b["box_px"][1]) / i["catalog_dims_cm"]["h"])
    for b in books:
        i = ids[b["id"]]
        if i["spine_height_cm"] is None and by_frame.get(b["frame_ref"]):
            px_per_cm = median(by_frame[b["frame_ref"]])
            w, h = b["box_px"][2] - b["box_px"][0], b["box_px"][3] - b["box_px"][1]
            tall, thin = (h, w) if b["orientation"] == "upright" else (w, h)
            i.update(spine_height_cm=round(tall / px_per_cm, 1), spine_thickness_cm=round(thin / px_per_cm, 1), dims_method="reference_object")


async def identify(run_dir: Path, measured: dict, row: dict) -> dict:
    min_conf = float(os.getenv("ID_MIN_CONF", "0.75"))
    sem = asyncio.Semaphore(8)
    async with httpx.AsyncClient(headers={"User-Agent": "ClaimSight/0.1 (insurance inventory research)"}) as client:
        async def one(b):
            async with sem:
                return await _identify_one(client, b, min_conf, row)
        results = await asyncio.gather(*(one(b) for b in measured["books"]))
    ids = {r["id"]: r for r in results}
    _backfill_dims(measured["books"], ids)
    out = {"books": results}
    Path(run_dir, "identify.json").write_text(json.dumps(out, indent=1))
    return out
