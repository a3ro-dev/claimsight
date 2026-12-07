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

from pipeline import jev
from pipeline.fetch import cached_get

OL = "https://openlibrary.org"
NOT_A_WORK = re.compile(r"\b(collection|box ?set|boxed set|summary|study guide|sparknotes|cliffsnotes|graphic novel)\b", re.I)
POSSESSIVE = re.compile(r"^(\w[\w.\-]*(?:\s+[\w.\-]+)+?)['\u2019]s?\s")
STOP = {"the", "a", "an", "of", "and", "or", "by", "in", "on", "to", "for", "with", "edition", "paperback", "hardcover", "vol", "volume"}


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
    if title_cov < 1:
        # Every catalogue title word must be on the spine: "Man's Search for Meaning" is not "Man's Search for Ultimate Meaning".
        return round(0.6 * title_cov, 3)
    return round(0.6 + 0.25 * author_hit + 0.15 * explained, 3)


def author_on_spine(spine: str, authors: list[str]) -> bool:
    spine_tok = set(tokens(spine))
    return any(_has(t, spine_tok) for a in authors[:2] for t in tokens(a))


def _adaptation(doc: dict) -> bool:
    """'Albert Camus' The Plague' by Thomas Merton is a study of the book, not the book."""
    # shortcut: heuristic for "<Full Name>'s <Title>" records; a real title like "The Hitchhiker's Guide" starts with an article and passes.
    m = POSSESSIVE.match(doc.get("title", ""))
    if not m or m.group(1).split()[0].lower() in ("the", "a", "an"):
        return False
    owner = set(tokens(m.group(1)))
    return not owner & {t for a in doc.get("author_name") or [] for t in tokens(a)}


def parse_dims(text: str) -> dict | None:
    """Open Library physical_dimensions, e.g. '19.8 x 12.9 x 2.4 centimeters' (height x width x thickness)."""
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text or "")]
    if len(nums) < 3:
        return None
    k = 2.54 if "inch" in text.lower() else 1.0
    return {"h": round(nums[0] * k, 1), "t": round(nums[2] * k, 1)}


def _blank(book: dict) -> dict:
    return {"id": book["id"], "status": "unidentified", "title": "", "author": "", "publisher": "", "edition": "", "isbn": "",
           "id_confidence": 0.0, "first_publish_year": None, "catalog": {"source": "", "url": ""}, "catalog_dims_cm": None,
           "spine_height_cm": book["spine_height_cm"], "spine_thickness_cm": book["spine_thickness_cm"], "dims_method": book["dims_method"]}


async def _identify_one(client, book: dict, min_conf: float, row: dict) -> dict:
    out = _blank(book)
    if not book["legible"] or len(tokens(book["spine_text"])) < 1:
        return out
    # Open Library ANDs every query word, so cover blurbs or an owner's name on the spine return nothing; then retry with OR
    # and let confidence() (every title word on the spine) and Jev keep precision.
    queries = [(book["spine_text"], 10), (" OR ".join(dict.fromkeys(tokens(book["spine_text"]))), 20)]
    for q, limit in queries[:1 if len(set(tokens(book["spine_text"]))) < 2 else 2]:
        params = {"q": q, "limit": limit, "fields": "key,title,author_name,publisher,first_publish_year,isbn,edition_count"}
        res = await cached_get(client, f"{OL}/search.json", params, row)
        if " OR " in q and not res["json"].get("docs"):  # an OR of common words always matches something: 0 is overload
            await asyncio.sleep(3)
            res = await cached_get(client, f"{OL}/search.json", params, row)
        docs = [d for d in res["json"].get("docs") or [] if not NOT_A_WORK.search(d.get("title", "") + " " + " ".join(d.get("author_name") or [])) and not _adaptation(d)]
        # Equal scores: the work with the most editions is the canonical one, not a study guide or a mislabelled record.
        scored = sorted(((confidence(book["spine_text"], d.get("title", ""), d.get("author_name") or []), d) for d in docs),
                        key=lambda x: (-x[0], -(x[1].get("edition_count") or 0)))
        if scored and scored[0][0] >= min_conf:
            break
    if not scored:
        return out
    candidates = []
    for conf, doc in scored:
        if conf >= min_conf and not author_on_spine(book["spine_text"], doc.get("author_name") or []):
            # Title only on the spine: accept it only if one work owns that title ("Emma" -> Austen), not "At All Costs" (many books).
            rivals = [d.get("edition_count") or 0 for c, d in scored if d is not doc and c >= 0.6]
            editions = doc.get("edition_count") or 0
            if editions < 5 or editions < 3 * max(rivals, default=0):
                conf = round(min(conf, min_conf - 0.01), 3)
        candidates.append((conf, doc))
    passing = [(c, d) for c, d in candidates if c >= min_conf][:5]
    out["id_confidence"] = max(c for c, _ in candidates)
    if not passing:
        return out
    # Second opinion from Jev: a match needs both the spine words (code) and "same work, not a guide or quote book" (Jev).
    state = f'Spine text read from a photo of a bookshelf: "{book["spine_text"]}". Publisher text on spine: "{book.get("publisher_text", "")}".\n' + "\n".join(
        f'Candidate {i}: "{d.get("title", "")}" by {", ".join((d.get("author_name") or [])[:2]) or "unknown"}, first published {d.get("first_publish_year", "?")}'
        for i, (_, d) in enumerate(passing))
    try:
        probs = await jev.ask(client, state, {f"c{i}": f"Candidate {i} is the same book as the spine (same work; not a study guide, summary, "
                                                         "quote collection, companion, adaptation or a different book with a similar title)"
                                              for i in range(len(passing))}, row)
        ranked = sorted(((min(c, probs.get(f"c{i}", 0)), d, probs.get(f"c{i}", 0)) for i, (c, d) in enumerate(passing)), key=lambda x: -x[0])
        conf, doc, out["verifier_p"] = ranked[0]
    except httpx.HTTPError:  # no second opinion, no title: a blank costs less than a confidently wrong one
        out["verifier_unavailable"] = True
        return out
    out["id_confidence"] = round(conf, 3)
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
    sem = asyncio.Semaphore(12)
    async with httpx.AsyncClient(headers={"User-Agent": "ClaimSight/0.1 (insurance inventory research)"}) as client:
        async def one(b):
            async with sem:
                try:
                    return await _identify_one(client, b, min_conf, row)
                except httpx.HTTPError:  # one flaky catalogue call must not sink the sweep; the line goes to review instead
                    return {**_blank(b), "lookup_failed": True}
        results = await asyncio.gather(*(one(b) for b in measured["books"]))
    ids = {r["id"]: r for r in results}
    _backfill_dims(measured["books"], ids)
    out = {"books": results}
    Path(run_dir, "identify.json").write_text(json.dumps(out, indent=1))
    return out
