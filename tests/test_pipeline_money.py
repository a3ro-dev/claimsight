import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        {"title": "Sapiens", "source": "Google Play", "extracted_price": 100, "product_link": "https://shop/e"},
    ],
    "brass floor lamp": [{"title": f"Brass Floor Lamp {i}", "source": "Lamps", "extracted_price": p, "product_link": f"https://lamp/{p}"}
                         for i, p in enumerate([1000, 2000, 3000, 4000])],
}
EBAY = [{"title": "Sapiens: A Brief History of Humankind", "condition": "Pre-Owned", "price": {"extracted": 10.0}, "link": "https://www.ebay.com/itm/1?track=x"},
        {"title": "Sapiens & Homo Deus 2 Book Lot", "condition": "Pre-Owned", "price": {"extracted": 30.0}, "link": "https://www.ebay.com/itm/2"}]


async def fake_get(client, url, params, row=None):
    if row is not None:
        row["calls"] += 1
    if "openlibrary" in url:
        return {"json": {"docs": OL_DOCS.get(params.get("q"), []), "entries": []}, "retrieved_at": NOW}
    if "frankfurter" in url:
        return {"json": {"rates": {params["symbols"]: 90.0}, "date": "2026-12-04"}, "retrieved_at": NOW}
    row["searches"] += 1
    if params["engine"] == "ebay":
        return {"json": {"organic_results": EBAY}, "retrieved_at": NOW}
    return {"json": {"shopping_results": SHOP.get(params["q"], [])}, "retrieved_at": NOW}


async def fake_vision(run_dir, frames, row):
    return {"f0000000": {
        "spines": [{"text": "SAPIENS YUVAL NOAH HARARI", "orientation": "upright", "legible": True, "box_px": [500, 400, 530, 600]},
                   {"text": "", "orientation": "upright", "legible": False, "box_px": [540, 400, 565, 610]},
                   {"text": "XQZT BLURB", "orientation": "upright", "legible": True, "box_px": [570, 400, 590, 600]}],
        "items": [{"category": "lighting", "description": "floor lamp", "material": "brass", "brand_model": "", "box_px": [100, 100, 300, 900]},
                  {"category": "art", "description": "framed portrait", "material": "oil on canvas", "brand_model": "", "box_px": [700, 100, 900, 300]}]}}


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


def run_pipeline(run: Path) -> dict:
    with mock.patch.object(identify_mod, "cached_get", fake_get), mock.patch.object(price_mod, "cached_get", fake_get), \
            mock.patch.object(run_mod, "vision", fake_vision), mock.patch.object(run_mod, "load_dotenv"), \
            mock.patch.dict("os.environ", {"SERPAPI_KEY": "test"}):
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
        self.assertTrue(sapiens["used_value"]["converted"])                  # eBay US pre-owned, lot rejected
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

    def test_print_correction_prices_art_and_signed_goes_to_appraisal(self):
        p = run_pipeline(make_run([{"t_s": 3, "frame_id": "f0000000", "kind": "print", "target": "portrait"},
                                   {"t_s": 4, "frame_id": "f0000000", "kind": "signed", "target": "this one"}]))
        art = next(i for i in p["items"] if i["category"] == "art")
        self.assertNotEqual(art["status"], "needs_appraisal")
        appraised = [b for b in p["books"] if b["status"] == "needs_appraisal"]
        self.assertEqual(len(appraised), 1)
        self.assertEqual(appraised[0]["replacement_cost"]["amount"], 0)

    def test_threshold_sends_expensive_books_to_appraisal(self):
        with mock.patch.dict("os.environ", {"APPRAISAL_THRESHOLD": "450"}):
            p = run_pipeline(make_run())
        sapiens = next(b for b in p["books"] if b["spine_text"].startswith("SAPIENS"))
        self.assertEqual(sapiens["status"], "needs_appraisal")
        self.assertEqual(p["totals"]["books_replacement_cost"], 0)

    def test_frame_ref_must_exist(self):
        run = make_run()
        run_pipeline(run)
        (run / "frames" / "f0000000.jpg").unlink()
        with self.assertRaises(AssertionError):
            packet_mod.build_packet(run, {"excluded_books": set(), "excluded_items": set(), "applied": []})

    def test_confidence(self):
        self.assertGreaterEqual(identify_mod.confidence("ATOMIC HABITS JAMES CLEAR", "Atomic Habits", ["James Clear"]), 0.95)
        self.assertLess(identify_mod.confidence("THE HOBBIT TOLKIEN", "The Hobbit Companion", ["David Day"]), 0.75)
        self.assertLess(identify_mod.confidence("EMMA", "Emma", ["Jane Austen"]), 0.75)  # one word, no author: stay blank


if __name__ == "__main__":
    unittest.main()
