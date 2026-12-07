"""Shopping listings from a web search the Vercel AI Gateway runs (Perplexity, filtered to the sweep country), in the offer shape price.py filters.

The gateway hands search results to a model and returns only its answer, so a model transcribes the listings.
Code keeps a listing only if it has a URL and a price written in the sweep currency; price.py then requires the
title to match and Jev to agree it is the same product. shortcut: the transcribed price is not re-read from the
page itself; upgrade by fetching each URL once shops stop blocking plain HTTP clients.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit

import httpx

from pipeline.fetch import cached_post

URL = "https://ai-gateway.vercel.sh/v1/chat/completions"
CURRENCY = {"INR": r"₹|\brs\.?|\binr\b", "USD": r"\bus\$|\$|\busd\b", "GBP": r"£|\bgbp\b", "EUR": r"€|\beur\b"}
PROMPT = """Search results for: {query}
From the search results only, list every listing that shows a price for this product.
Copy the price text exactly as the page shows it, with its currency sign. Skip results without a price.
condition is "used" only if the listing says used, pre-owned or second hand; otherwise "new".
Never add a listing, URL or price that is not in the search results.
JSON: {{"listings": [{{"url": "...", "title": "...", "price": "...", "condition": "new|used"}}]}}"""


def amount(text: str, currency: str) -> float | None:
    """The number right after (or before) the sweep currency's sign; None if the price is in another currency."""
    sym = CURRENCY.get(currency, re.escape(currency))
    m = re.search(rf"(?:{sym})\s*([0-9][0-9,]*(?:\.[0-9]+)?)|([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:{sym})", text or "", re.I)
    if not m:
        return None
    value = float((m.group(1) or m.group(2)).replace(",", ""))
    return value or None


async def listings(client: httpx.AsyncClient, query: str, country: str, currency: str, row: dict) -> tuple[list[dict], str]:
    """(offers, retrieved_at). Offers: {title, source, extracted_price, product_link, second_hand_condition}."""
    body = {"model": os.getenv("SEARCH_MODEL", "google/gemini-3.8-flash"),
            "messages": [{"role": "user", "content": PROMPT.format(query=query)}],
            # Perplexity, not Exa: only Perplexity takes a country, and Exa returned US/UK shops for an Indian sweep.
            # 600 tokens a page keeps the price block and keeps a lookup near $0.01 (Exa pages ran 31k tokens, $0.03).
            "tools": [{"type": "vercel:perplexity_search", "config": {"query": f"{query} price buy", "country": country,
                                                                       "max_results": 10, "max_tokens_per_page": 600}}],
            "tool_choice": "required", "reasoning": {"effort": "minimal"}, "max_tokens": 1500}
    res = await cached_post(client, URL, body, {"Authorization": f"Bearer {os.environ['AI_GATEWAY_API_KEY']}"}, row)
    data = res["json"]
    if res.get("fresh"):
        cost = (data.get("usage") or {}).get("cost")
        if cost is None:
            row["unpriced_calls"] = row.get("unpriced_calls", 0) + 1  # shown in the ledger instead of booked as $0
        row["usd"] += float(cost or 0)
        calls = ((((data.get("choices") or [{}])[0].get("message") or {}).get("provider_metadata") or {})
                 .get("gateway", {}).get("gatewayToolCalls"))  # the live gateway sends {"perplexity_search": 1}
        row["searches"] += sum(calls.values()) if isinstance(calls, dict) else int(calls or 1)
    text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    try:
        found = json.loads(text[text.index("{"):text.rindex("}") + 1]).get("listings") or []
    except ValueError:
        found = []
    offers = []
    for item in found:
        url, price = str(item.get("url") or ""), amount(str(item.get("price") or ""), currency)
        if price and url.startswith(("https://", "http://")):
            offers.append({"title": str(item.get("title") or ""), "source": urlsplit(url).netloc.removeprefix("www."),
                           "extracted_price": price, "product_link": url,
                           "second_hand_condition": "used" if item.get("condition") == "used" else None})
    return offers, res["retrieved_at"]
