"""Prices from retrieved listings only. Every amount comes from a web-search listing with its link and date (websearch.py).

Books: replacement = median matching new offer in the sweep country; used = median matching second-hand offer there.
       Either one missing locally: the US listing converted at the ECB rate, labelled converted. Nothing anywhere: blank.
Items: one priced offer when brand/model matches, else a 25th-75th percentile range of matching offers.
Appraisal lines get no amounts at all.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from statistics import median

import httpx

from pipeline import jev, websearch
from pipeline.fetch import cached_get
from pipeline.identify import _has, tokens

FX = "https://api.frankfurter.dev/v1/latest"
NOT_ONE_BOOK = re.compile(r"\b(set|sets|collection|combo|box|boxed|lot|bundle|ebook|e-book|kindle|audiobook|audio cd|audible"
                          r"|signed|autographed|leather|leather-bound|collector'?s|first edition|1st edition)\b", re.I)
NOT_A_SELLER = ("play.google", "books.google", "audible", "kobo")  # ebook/audio stores: never a print copy


def _matches(title: str, offer_title: str) -> bool:
    need = tokens(title.split(":")[0])
    have = set(tokens(offer_title))
    return bool(need) and all(_has(t, have) for t in need) and not NOT_ONE_BOOK.search(offer_title)


async def _verify(client, what: str, titles: list[str], row: dict) -> list[int]:
    """Indexes of listings Jev agrees are `what`. The regex prefilter already ran; this catches the wrong book with the right words."""
    if not titles:
        return []
    state = "Shopping listings:\n" + "\n".join(f"Listing {i}: {t}" for i, t in enumerate(titles))
    try:
        probs = await jev.ask(client, state, {f"l{i}": f"Listing {i} is {what}" for i in range(len(titles))}, row)
    except httpx.HTTPError:
        return []  # verifier down: no confirmed listing, so no price (the packet excludes and queues the line)
    return [i for i in range(len(titles)) if probs.get(f"l{i}", 0) >= 0.5]


def _middle(offers: list[dict], key) -> dict:
    """The offer at the median price (lower middle for even counts), so the amount is a real listing, not an average."""
    return sorted(offers, key=key)[(len(offers) - 1) // 2]


def _empty(condition: str) -> dict:
    return {"amount": 0, "source": "", "url": "", "retrieved_at": "", "converted": False, "condition_assumed": condition}


async def _offers(client, b: dict, country: str, currency: str, row: dict, extra: str = "") -> tuple[list[dict], list[dict], str]:
    """(new, used, retrieved_at): listings in `country` that are one ordinary copy of this book."""
    query = f"{b['title']} {b['author'].split(',')[0]} book{extra}"
    found, retrieved_at = await websearch.listings(client, query, country, currency, row)
    offers = [o for o in found
              if o.get("extracted_price") and _matches(b["title"], o.get("title", "")) and not any(x in o["source"] for x in NOT_A_SELLER)][:15]
    one_copy = f"one ordinary copy of the book \"{b['title']}\" by {b['author'] or 'its author'} (any normal print edition; not a different book, set, summary, workbook or signed/collector copy)"
    offers = [offers[i] for i in await _verify(client, one_copy, [o["title"] for o in offers], row)]
    return [o for o in offers if not o.get("second_hand_condition")], [o for o in offers if o.get("second_hand_condition")], retrieved_at


async def _fx(client, base: str, to: str, row: dict) -> dict:
    res = await cached_get(client, FX, {"base": base, "symbols": to}, row)
    return {"rate": res["json"]["rates"][to], "source": f"ECB reference rate via frankfurter.dev ({res['json']['date']})"}


def _fill(slot: dict, offers: list[dict], country: str, retrieved_at: str, **extra) -> bool:
    if not offers:
        return False
    o = _middle(offers, lambda o: o["extracted_price"])
    slot.update(amount=o["extracted_price"], source=f"{o.get('source', '')} via web search ({country})", url=o["product_link"],
                retrieved_at=retrieved_at, **extra)
    return True


async def _book_prices(client, b: dict, country: str, currency: str, row: dict) -> dict:
    out = {"replacement_cost": _empty("new"), "used_value": _empty("used")}
    new, used, at = await _offers(client, b, country, currency, row)
    used_at = at
    if not used:  # a plain search finds shops selling new copies; second-hand listings need their own search
        _, used, used_at = await _offers(client, b, country, currency, row, " used second hand")
    missing = [k for k, offers, when in (("replacement_cost", new, at), ("used_value", used, used_at))
               if not _fill(out[k], offers, country, when)]
    if not missing or currency == "USD":
        return out
    # brief: no local price -> convert from another market and label it. The US is the deepest book market.
    new_us, used_us, at_us = await _offers(client, b, "US", "USD", row, " used" if missing == ["used_value"] else "")
    fx = None
    for k in missing:
        slot = out[k]
        if _fill(slot, new_us if k == "replacement_cost" else used_us, "US", at_us):
            fx = fx or await _fx(client, "USD", currency, row)
            usd = slot["amount"]
            slot.update(amount=round(usd * fx["rate"], 2), converted=True, original_amount=usd, original_currency="USD",
                        fx_rate=fx["rate"], fx_source=fx["source"])
    return out


def _percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = int(pos)
    return round(s[lo] + (s[min(lo + 1, len(s) - 1)] - s[lo]) * (pos - lo), 2)


async def _item_price(client, it: dict, country: str, currency: str, row: dict) -> dict:
    # Long model descriptions ("wooden bookcase shelving unit with multiple...") match nothing; the first few words are the product.
    query = it["brand_model"] or " ".join(f"{it['material']} {it['description']}".split()[:5])
    found, retrieved_at = await websearch.listings(client, query, country, currency, row)
    want = tokens(query)
    offers = [o for o in found if o.get("extracted_price") and not o.get("second_hand_condition")
              and sum(_has(t, set(tokens(o.get("title", "")))) for t in want) >= max(1, len(want) / 2)][:15]
    kind = f"a {it['description']} ({it['category']}), the same kind of product, sold new as a single unit"
    offers = [offers[i] for i in await _verify(client, kind, [o["title"] for o in offers], row)]
    empty = {"status": "range", "replacement_cost": {"low": 0, "high": 0, "source": "", "url": "", "retrieved_at": ""}, "query": query}
    if not offers:
        return empty
    brand = tokens(it["brand_model"])
    exact = [o for o in offers if brand and all(_has(t, set(tokens(o["title"]))) for t in brand)]
    if exact:
        o = _middle(exact, lambda o: o["extracted_price"])
        return {"status": "priced", "query": query, "replacement_cost": {"low": o["extracted_price"], "high": o["extracted_price"],
                "source": f"{o.get('source', '')} via web search ({country})", "url": o["product_link"], "retrieved_at": retrieved_at}}
    prices = [o["extracted_price"] for o in offers]
    low, high = _percentile(prices, 0.25), _percentile(prices, 0.75)
    lo_offer = min(offers, key=lambda o: abs(o["extracted_price"] - low))
    hi_offer = min(offers, key=lambda o: abs(o["extracted_price"] - high))
    return {"status": "range", "query": query, "replacement_cost": {
        "low": low, "high": high, "source": f"{len(offers)} matching offers via web search ({country}), 25th-75th percentile",
        "url": lo_offer["product_link"], "url_high": hi_offer["product_link"], "retrieved_at": retrieved_at}}


async def price(run_dir: Path, sweep: dict, books: list[dict], items: list[dict], appraise: dict[str, str], prints: set[str], row: dict) -> dict:
    """books: identified, non-excluded book lines. appraise: book id -> reason (from corrections). prints: art item ids the policyholder called prints."""
    sem = asyncio.Semaphore(5)
    out = {"books": {}, "items": {}}

    async with httpx.AsyncClient() as client:
        # Set once in USD and converted, so "expensive" means the same thing in every country.
        threshold = float(os.getenv("APPRAISAL_THRESHOLD_USD", "60"))
        if sweep["currency"] != "USD":
            threshold = round(threshold * (await _fx(client, "USD", sweep["currency"], row))["rate"])
        async def book(b, second: bool):
            reason = appraise.get(b["id"]) or (f"first published {b['first_publish_year']} (before 1950)"
                                              if b.get("first_publish_year") and b["first_publish_year"] < 1950 else "")
            entry = out["books"].setdefault(b["id"], {"status_override": None, "appraisal_reason": ""})
            if reason:
                entry.update(status_override="needs_appraisal", appraisal_reason=reason)
                return
            country, currency = (sweep["second_country"], sweep["second_currency"]) if second else (sweep["country"], sweep["currency"])
            async with sem:
                try:
                    p = await _book_prices(client, b, country, currency, row)
                except httpx.HTTPError:  # no listing retrieved = no price; the packet excludes it and queues it
                    p = {"replacement_cost": _empty("new"), "used_value": _empty("used")}
            if second:
                entry["prices_second_country"] = {"country": country, "currency": currency, **p}
                return
            entry.update(p)
            top = max(p["replacement_cost"]["amount"], p["used_value"]["amount"])
            if top > threshold:
                entry.update(status_override="needs_appraisal", replacement_cost=_empty("new"), used_value=_empty("used"),
                             appraisal_reason=f"sourced price {top} {currency} is above the {threshold:g} {currency} appraisal threshold "
                                              f"({os.getenv('APPRAISAL_THRESHOLD_USD', '60')} USD at the ECB rate)")

        async def item(it):
            if it["category"] == "art" and it["id"] not in prints:
                out["items"][it["id"]] = {"status": "needs_appraisal", "replacement_cost": {"low": 0, "high": 0, "source": "", "url": "", "retrieved_at": ""},
                                          "appraisal_reason": "art defaults to appraisal unless the policyholder says it is a print"}
                return
            async with sem:
                try:
                    out["items"][it["id"]] = await _item_price(client, it, sweep["country"], sweep["currency"], row)
                except httpx.HTTPError:
                    out["items"][it["id"]] = {"status": "range", "replacement_cost": {"low": 0, "high": 0, "source": "", "url": "", "retrieved_at": ""}}

        await asyncio.gather(*(book(b, False) for b in books), *(item(i) for i in items))
        # Same 10 books in the second country, to show locale is a setting.
        second = [b for b in books if out["books"][b["id"]]["status_override"] is None][:10]
        await asyncio.gather(*(book(b, True) for b in second))
    Path(run_dir, "prices.json").write_text(json.dumps(out, indent=1))
    return out
