import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from pipeline import fetch as fetch_mod
from pipeline.corrections import apply_corrections
from pipeline import identify as identify_mod, packet as packet_mod, price as price_mod, run as run_mod
from tests.test_pipeline_geometry import frame

NOW = "2026-12-05T12:00:00+00:00"

OL_DOCS = {
    "SAPIENS YUVAL NOAH HARARI": [{"key": "/works/OL1W", "title": "Sapiens", "author_name": ["Yuval Noah Harari"], "first_publish_year": 2011}],
    "XQZT BLURB": [{"key": "/works/OL2W", "title": "The Blurb Handbook", "author_name": ["Ann Other"], "first_publish_year": 2001}],
}
SHOP = {
    "Sapiens Yuval Noah Harari book": [
        {"title": "Sapiens [Paperback] Yuval Noah Harari", "source": "Amazon.in", "extracted_price": 400, "product_link": "https://shop/a"},
        {"title": "Sapiens", "source": "Shop B", "extracted_price": 500, "product_link": "https://shop/b"},
        {"title": "Sapiens | Harari", "source": "Shop C", "extracted_price": 600, "product_link": "https://shop/c"},
        {"title": "Harari 3 Book Set Collection: Sapiens, Homo Deus", "source": "Shop D", "extracted_price": 1500, "product_link": "https://shop/d"},
        {"title": "Sapiens", "source": "play.google.com", "extracted_price": 100, "product_link": "https://shop/e"},
        {"title": "Sapiens Workbook: Study Companion", "source": "Shop F", "extracted_price": 90, "product_link": "https://shop/f"},
        {"title": "Sapiens (Signed Edition)", "source": "Shop G", "extracted_price": 9000, "product_link": "https://shop/g"},
    ],
    "brass floor lamp": [{"title": f"Brass Floor Lamp {i}", "source": "Lamps", "extracted_price": p, "product_link": f"https://lamp/{p}"}
                         for i, p in enumerate([1000, 2000, 3000, 4000])],
}
US_USED = [{"title": "Sapiens: A Brief History of Humankind", "source": "ebay.com", "extracted_price": 10.0,
            "product_link": "https://www.ebay.com/itm/1", "second_hand_condition": "used"},
           {"title": "Sapiens & Homo Deus 2 Book Lot", "source": "ebay.com", "extracted_price": 30.0,
            "product_link": "https://www.ebay.com/itm/2", "second_hand_condition": "used"}]


async def fake_get(client, url, params, row=None):
    if row is not None:
        row["calls"] += 1
    if "openlibrary" in url:
        return {"json": {"docs": OL_DOCS.get(params.get("q"), []), "entries": []}, "retrieved_at": NOW}
    assert "frankfurter" in url, url
    return {"json": {"rates": {params["symbols"]: 90.0}, "date": "2026-12-04"}, "retrieved_at": NOW}


async def fake_listings(client, query, country, currency, row):
    """India has new copies only, so the used value must come from the US, converted. The US has used copies only."""
    row["searches"] += 1
    return (US_USED if "Sapiens" in query else []) if country == "US" else SHOP.get(query, []), NOW


async def fake_vision(run_dir, frames, row):
    return {"f0000000": {
        "s": [[400, 500, 600, 530, "SAPIENS YUVAL NOAH HARARI", "", "u"],
              [400, 540, 610, 565, "", "", "u"],
              [400, 570, 600, 590, "XQZT BLURB", "", "u"],
              [100, 700, 300, 900, "art", "framed portrait", "oil on canvas", ""]],  # an item filed under "s" by the model
        "i": [[100, 100, 900, 300, "lighting", "floor lamp", "brass", ""]]}}


def make_run(extra_corrections: list[dict] | None = None) -> Path:
    run = Path(tempfile.mkdtemp())
    (run / "frames").mkdir()
    (run / "frames" / "f0000000.jpg").write_bytes(b"\xff\xd8\xff")
    f = frame("f0000000", 0)
    f["file"] = "frames/f0000000.jpg"
    (run / "frames.jsonl").write_text(json.dumps(f) + "\n")
    (run / "sweep.json").write_text(json.dumps({"id": "t", "captured_at": NOW, "device": "test", "duration_s": 60, "country": "IN", "currency": "INR",
                                                "second_country": "US", "second_currency": "USD", "xr": True}))
    (run / "corrections.jsonl").write_text("".join(json.dumps(c) + "\n" for c in extra_corrections or []))
    return run


async def fake_jev(client, state, questions, row):
    lines = state.splitlines()
    return {k: 0.02 if "Workbook" in next((l for l in lines if l.startswith(("Listing " + k[1:] + ":", "Candidate " + k[1:] + ":"))), "") else 0.97
            for k in questions}


def run_pipeline(run: Path, vision=fake_vision) -> dict:
    with mock.patch.object(identify_mod, "cached_get", fake_get), mock.patch.object(price_mod, "cached_get", fake_get), mock.patch("pipeline.websearch.listings", fake_listings), \
            mock.patch("pipeline.jev.ask", fake_jev), \
            mock.patch.object(run_mod, "vision", vision), mock.patch.object(run_mod, "load_dotenv"), \
            mock.patch.dict("os.environ", {"AI_GATEWAY_API_KEY": "test"}):
        asyncio.run(run_mod.main(run, "select"))
    return json.loads((run / "claim_packet.json").read_text(encoding="utf-8"))


class MoneyTest(unittest.TestCase):
    def test_end_to_end_totals_come_from_sourced_lines(self):
        p = run_pipeline(make_run())
        by_text = {b["spine_text"]: b for b in p["books"]}
        sapiens, blank, junk = by_text["SAPIENS YUVAL NOAH HARARI"], by_text[""], by_text["XQZT BLURB"]
        self.assertEqual(sapiens["status"], "identified")
        self.assertEqual(sapiens["replacement_cost"]["amount"], 500)          # median of 400/500/600; set and ebook rejected
        self.assertEqual(sapiens["replacement_cost"]["url"], "https://shop/b")
        self.assertTrue(sapiens["used_value"]["converted"])                  # no used copy in India: the US one, converted; lot rejected
        self.assertEqual(sapiens["used_value"]["amount"], 900.0)
        self.assertEqual(sapiens["used_value"]["url"], "https://www.ebay.com/itm/1")
        self.assertEqual(sapiens["prices_second_country"]["used_value"]["amount"], 10.0)
        for b in (blank, junk):                                                # never a guessed title
            self.assertEqual((b["status"], b["title"]), ("unidentified", ""))
        art = next(i for i in p["items"] if i["category"] == "art")
        lamp = next(i for i in p["items"] if i["category"] == "lighting")
        self.assertEqual(art["status"], "needs_appraisal")
        self.assertEqual((lamp["replacement_cost"]["low"], lamp["replacement_cost"]["high"]), (1750, 3250))
        t = p["totals"]
        self.assertEqual((t["books_replacement_cost"], t["books_used_value"]), (500, 900))
        self.assertEqual((t["items_replacement_cost_low"], t["items_replacement_cost_high"]), (1750, 3250))
        self.assertEqual(t["excluded_from_totals"], 3)                         # two unidentified books + the art
        self.assertIn("500 rupees", packet_mod.voice_summary(p))

    def test_jev_down_means_no_price(self):
        async def down(client, state, questions, row):  # only the listing check fails; the catalogue check still answers
            if state.startswith("Shopping listings"):
                raise httpx.ConnectError("gateway down")
            return await fake_jev(client, state, questions, row)
        run = make_run()
        with mock.patch.object(identify_mod, "cached_get", fake_get), mock.patch.object(price_mod, "cached_get", fake_get),                 mock.patch("pipeline.websearch.listings", fake_listings), mock.patch("pipeline.jev.ask", down), mock.patch.object(run_mod, "vision", fake_vision),                 mock.patch.object(run_mod, "load_dotenv"), mock.patch.dict("os.environ", {"AI_GATEWAY_API_KEY": "test"}):
            asyncio.run(run_mod.main(run, "select"))
        p = json.loads((run / "claim_packet.json").read_text(encoding="utf-8"))
        self.assertEqual((p["totals"]["books_replacement_cost"], p["totals"]["items_replacement_cost_high"]), (0, 0))
        self.assertTrue(any("no sourced local price" in q["reason"] for q in p["review_queue"]))

    def test_unreadable_vision_frame_is_queued(self):
        async def broken(run_dir, frames, row):
            return {"f0000000": {"error": "unparseable model output"}}
        p = run_pipeline(make_run(), broken)
        self.assertEqual(p["totals"]["book_count"], 0)
        self.assertTrue(any(q["ref_id"] == "frames/f0000000.jpg" and q["severity"] == "high" for q in p["review_queue"]))

    def test_print_correction_prices_art_and_signed_goes_to_appraisal(self):
        p = run_pipeline(make_run([{"t_s": 3, "frame_id": "f0000000", "kind": "print", "target": "portrait"},
                                   {"t_s": 4, "frame_id": "f0000000", "kind": "signed", "target": "this one"}]))
        art = next(i for i in p["items"] if i["category"] == "art")
        self.assertNotEqual(art["status"], "needs_appraisal")
        appraised = [b for b in p["books"] if b["status"] == "needs_appraisal"]
        self.assertEqual(len(appraised), 1)
        self.assertEqual(appraised[0]["replacement_cost"]["amount"], 0)

    def test_threshold_sends_expensive_books_to_appraisal(self):
        with mock.patch.dict("os.environ", {"APPRAISAL_THRESHOLD_USD": "5"}):
            p = run_pipeline(make_run())
        sapiens = next(b for b in p["books"] if b["spine_text"].startswith("SAPIENS"))
        self.assertEqual(sapiens["status"], "needs_appraisal")
        self.assertEqual(p["totals"]["books_replacement_cost"], 0)

    def test_skip_shelf_drops_only_the_shelf_nearest_the_centre(self):
        run = make_run([{"t_s": 3, "frame_id": "f0", "kind": "exclude", "target": "that shelf"}])
        ref = "frames/f0.jpg"
        books = [{"id": "b1", "shelf": 1, "frame_ref": ref, "box_px": [400, 450, 600, 550]},   # centre of a 1000x1000 frame
                 {"id": "b2", "shelf": 1, "frame_ref": "frames/f9.jpg", "box_px": [0, 0, 10, 10], "frames": ["f9"]},
                 {"id": "b3", "shelf": 2, "frame_ref": ref, "box_px": [400, 850, 600, 950]}]
        out = apply_corrections(run, books, [], {"f0": {"file": ref, "w": 1000, "h": 1000}})
        self.assertEqual(out["excluded_books"], {"b1", "b2"})

    def test_from_keeps_cost_of_skipped_stages(self):
        run = make_run()
        run_pipeline(run)
        (run / "vision.json").write_text(json.dumps(asyncio.run(fake_vision(run, [], {}))))  # the real stage writes this; the fake does not
        with mock.patch.object(identify_mod, "cached_get", fake_get), mock.patch.object(price_mod, "cached_get", fake_get), mock.patch("pipeline.websearch.listings", fake_listings),                 mock.patch("pipeline.jev.ask", fake_jev), mock.patch.object(run_mod, "load_dotenv"),                 mock.patch.dict("os.environ", {"AI_GATEWAY_API_KEY": "test"}):
            asyncio.run(run_mod.main(run, "identify"))
        stages = json.loads((run / "claim_packet.json").read_text(encoding="utf-8"))["meta"]["ledger"]["stages"]
        self.assertEqual([s["stage"] for s in stages], run_mod.STAGES)
        self.assertTrue(all(s.get("reused") for s in stages[:4]))

    def test_api_error_is_not_cached(self):
        bodies = iter([{"error": "Your account has run out of searches."}, {"shopping_results": []}])
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(bodies))))
        with mock.patch.object(fetch_mod, "CACHE", Path(tempfile.mkdtemp())):
            get = lambda: asyncio.run(fetch_mod.cached_get(client, "https://serpapi.com/search", {"q": "x"}))
            self.assertIn("error", get()["json"])
            self.assertEqual(get()["json"], {"shopping_results": []})
            self.assertEqual(get()["json"], {"shopping_results": []})  # now served from the cache

    def test_cache_expires_after_a_day(self):
        bodies = iter([{"v": 1}, {"v": 2}])
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(bodies))))
        with mock.patch.object(fetch_mod, "CACHE", Path(tempfile.mkdtemp())):
            get = lambda: asyncio.run(fetch_mod.cached_get(client, "https://x.test/a", {"q": "x"}))
            self.assertEqual(get()["json"], {"v": 1})
            self.assertEqual(get()["json"], {"v": 1})                     # same day: cache
            (path,) = fetch_mod.CACHE.glob("*.json")
            old = json.loads(path.read_text()); old["retrieved_at"] = "2020-01-01T00:00:00+00:00"
            path.write_text(json.dumps(old))
            self.assertEqual(get()["json"], {"v": 2})                     # stale: fetched again

    def test_cover_blurb_falls_back_to_an_or_query(self):
        spine = "THE INTERNATIONAL BESTSELLER ZERO TO ONE PETER THIEL AKSHAT 12-A"
        doc = {"key": "/works/OL3W", "title": "Zero to One", "author_name": ["Peter Thiel"], "edition_count": 14}

        async def ol(client, url, params, row=None):  # Open Library ANDs words: only the OR retry can match
            return {"json": {"docs": [doc] if " OR " in params.get("q", "") else [], "entries": []}, "retrieved_at": NOW}

        book = {"id": "b1", "spine_text": spine, "legible": True, "spine_height_cm": 20.0, "spine_thickness_cm": 2.5, "dims_method": "arcore_depth", "orientation": "upright",
                "frame_ref": "frames/f0.jpg", "box_px": [0, 0, 10, 100]}
        row = {"usd": 0.0, "calls": 0, "searches": 0, "in_tokens": 0, "out_tokens": 0}
        with mock.patch.object(identify_mod, "cached_get", ol), mock.patch("pipeline.jev.ask", fake_jev):
            out = asyncio.run(identify_mod.identify(Path(tempfile.mkdtemp()), {"books": [book]}, row))
        self.assertEqual((out["books"][0]["status"], out["books"][0]["title"]), ("identified", "Zero to One"))

    def test_frame_ref_must_exist(self):
        run = make_run()
        run_pipeline(run)
        (run / "frames" / "f0000000.jpg").unlink()
        with self.assertRaises(AssertionError):
            packet_mod.build_packet(run, {"excluded_books": set(), "excluded_items": set(), "applied": []})

    def test_jev_down_leaves_the_book_unidentified(self):
        async def down(*a, **k):
            raise httpx.ConnectError("gateway down")
        book = {"id": "b1", "spine_text": "SAPIENS YUVAL NOAH HARARI", "legible": True, "spine_height_cm": 20.0, "spine_thickness_cm": 2.5,
                "dims_method": "arcore_depth", "orientation": "upright", "frame_ref": "frames/f0.jpg", "box_px": [0, 0, 10, 100]}
        with mock.patch.object(identify_mod, "cached_get", fake_get), mock.patch("pipeline.jev.ask", down):
            out = asyncio.run(identify_mod.identify(Path(tempfile.mkdtemp()), {"books": [book]}, {"calls": 0, "searches": 0, "usd": 0.0}))
        b = out["books"][0]
        self.assertEqual((b["status"], b["title"], b["verifier_unavailable"]), ("unidentified", "", True))

    def test_confidence(self):
        self.assertGreaterEqual(identify_mod.confidence("ATOMIC HABITS JAMES CLEAR", "Atomic Habits", ["James Clear"]), 0.95)
        self.assertLess(identify_mod.confidence("THE HOBBIT TOLKIEN", "The Hobbit Companion", ["David Day"]), 0.75)
        self.assertFalse(identify_mod.author_on_spine("EMMA", ["Jane Austen"]))  # title-only spines go through the dominance check


if __name__ == "__main__":
    unittest.main()


class JevVetoTest(unittest.TestCase):
    def test_quote_book_loses_to_the_biography(self):
        docs = [{"key": "/works/OL9W", "title": "I, Steve", "author_name": ["Steven Jobs"], "edition_count": 3},
                {"key": "/works/OL8W", "title": "Steve Jobs", "author_name": ["Walter Isaacson"], "edition_count": 40}]

        async def ol(client, url, params, row=None):
            return {"json": {"docs": docs, "entries": []}, "retrieved_at": NOW}

        async def jev(client, state, questions, row):
            return {k: 0.07 if "I, Steve" in next(l for l in state.splitlines() if l.startswith(f"Candidate {k[1:]}:")) else 0.84 for k in questions}

        book = {"id": "b001", "spine_text": "STEVE JOBS", "publisher_text": "", "legible": True, "spine_height_cm": 20, "spine_thickness_cm": 4,
                "dims_method": "arcore_depth", "frame_ref": "frames/x.jpg", "box_px": [0, 0, 1, 1], "orientation": "upright"}
        with mock.patch.object(identify_mod, "cached_get", ol), mock.patch("pipeline.jev.ask", jev):
            out = asyncio.run(identify_mod.identify(Path(tempfile.mkdtemp()), {"books": [book]}, {"calls": 0, "searches": 0, "usd": 0.0}))
        b = out["books"][0]
        self.assertEqual((b["status"], b["title"]), ("identified", "Steve Jobs"))
        self.assertEqual(b["verifier_p"], 0.84)


class WebSearchTest(unittest.TestCase):
    def test_amount_needs_the_sweep_currency(self):
        from pipeline.websearch import amount
        self.assertEqual(amount("₹1,299.00", "INR"), 1299.0)
        self.assertEqual(amount("Rs. 450", "INR"), 450.0)
        self.assertEqual(amount("$12.99", "USD"), 12.99)
        self.assertIsNone(amount("$12.99", "INR"))   # a dollar price is never read as rupees
        self.assertIsNone(amount("price on request", "INR"))

    def test_listings_drop_rows_without_url_or_local_price(self):
        from pipeline import websearch
        answer = {"listings": [
            {"url": "https://www.amazon.in/dp/1", "title": "Sapiens", "price": "₹499", "condition": "new"},
            {"url": "https://shop.in/2", "title": "Sapiens", "price": "₹250", "condition": "used"},
            {"url": "", "title": "Sapiens", "price": "₹300", "condition": "new"},            # no link: no evidence
            {"url": "https://shop.com/3", "title": "Sapiens", "price": "$9", "condition": "new"}]}  # wrong currency
        body = {"choices": [{"message": {"content": "```json\n" + json.dumps(answer) + "\n```",  # live reply shape, 2026-12-07
                                         "provider_metadata": {"gateway": {"gatewayToolCalls": {"perplexity_search": 1}}}}}],
                "usage": {"cost": 0.0127}}
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
        row = {"usd": 0.0, "calls": 0, "searches": 0}
        with mock.patch.object(fetch_mod, "CACHE", Path(tempfile.mkdtemp())), mock.patch.dict("os.environ", {"AI_GATEWAY_API_KEY": "k"}):
            offers, at = asyncio.run(websearch.listings(client, "Sapiens book", "IN", "INR", row))
            again, _ = asyncio.run(websearch.listings(client, "Sapiens book", "IN", "INR", row))  # cache hit costs nothing
        self.assertEqual([(o["source"], o["extracted_price"], o["second_hand_condition"]) for o in offers],
                         [("amazon.in", 499.0, None), ("shop.in", 250.0, "used")])
        self.assertEqual(again, offers)
        self.assertEqual((row["usd"], row["searches"]), (0.0127, 1))
        self.assertTrue(at)


class FetchTest(unittest.TestCase):
    def test_empty_body_is_retried_and_zero_hits_not_cached(self):
        replies = iter([httpx.Response(200, content=b""), httpx.Response(200, json={"numFound": 0, "docs": []}),
                        httpx.Response(200, json={"numFound": 1, "docs": [{"title": "Zero to One"}]})])
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: next(replies)))
        with mock.patch.object(fetch_mod, "CACHE", Path(tempfile.mkdtemp())), mock.patch.object(fetch_mod.asyncio, "sleep", mock.AsyncMock()):
            get = lambda: asyncio.run(fetch_mod.cached_get(client, "https://openlibrary.org/search.json", {"q": "zero OR one"}))
            self.assertEqual(get()["json"]["numFound"], 0)          # empty body retried; the overload answer is returned...
            self.assertEqual(get()["json"]["docs"][0]["title"], "Zero to One")  # ...but not cached, so the next call is live
