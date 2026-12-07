"""claim_packet.json: joins the stage files. Every total is summed here, in code, from the lines."""

from __future__ import annotations

import json
import time
from pathlib import Path


def _counted(price: dict, status: str) -> bool:
    """A price counts only with a source link and a retrieval date, and never on an appraisal line."""
    return status != "needs_appraisal" and bool(price.get("url")) and bool(price.get("retrieved_at")) and (price.get("amount") or price.get("high") or 0) > 0


def _read(run_dir: Path, name: str):
    """Every stage writes its file before the packet runs; a missing one is a crash, not an empty stage."""
    return json.loads(Path(run_dir, name).read_text(encoding="utf-8"))


def build_packet(run_dir: Path, corr: dict) -> dict:
    sweep = _read(run_dir, "sweep.json")
    measured = _read(run_dir, "measure.json")
    items_in = _read(run_dir, "items.json")["items"]
    room = _read(run_dir, "room.json")
    ids = {b["id"]: b for b in _read(run_dir, "identify.json")["books"]}
    prices = _read(run_dir, "prices.json")
    currency = sweep.get("currency", "")
    review: list[dict] = []

    def queue(ref, reason, severity="medium"):
        review.append({"ref_id": ref, "reason": reason, "severity": severity})

    books = []
    for m in measured["books"]:
        if m["id"] in corr["excluded_books"]:
            continue
        i = ids.get(m["id"], {})
        p = prices["books"].get(m["id"], {})
        status = p.get("status_override") or i.get("status", "unidentified")
        rc = p.get("replacement_cost") or {"amount": 0, "source": "", "url": "", "retrieved_at": "", "converted": False}
        uv = p.get("used_value") or {"amount": 0, "source": "", "url": "", "retrieved_at": "", "condition_assumed": ""}
        line = {
            "id": m["id"], "shelf": m["shelf"], "position": m["position"], "frame_ref": m["frame_ref"], "status": status,
            "title": i.get("title", ""), "author": i.get("author", ""), "edition": i.get("edition", ""), "isbn": i.get("isbn", ""),
            "spine_height_cm": i.get("spine_height_cm") or 0, "spine_thickness_cm": i.get("spine_thickness_cm") or 0,
            "id_confidence": i.get("id_confidence", 0), "replacement_cost": rc, "used_value": uv,
            "spine_text": m["spine_text"], "publisher": i.get("publisher", ""), "dims_method": i.get("dims_method") or "",
            "orientation": m["orientation"], "catalog_url": (i.get("catalog") or {}).get("url", ""),
        }
        if p.get("prices_second_country"):
            line["prices_second_country"] = p["prices_second_country"]
        books.append(line)
        if i.get("verifier_unavailable"):
            queue(m["id"], "Jev verifier was unreachable, so the catalogue match was not confirmed: left unidentified, re-run identify", "high")
        elif i.get("lookup_failed"):
            queue(m["id"], "catalogue lookup failed (network), re-run identify for this line", "high")
        elif status == "unidentified":
            queue(m["id"], "spine unreadable, logged without a title" if not m["spine_text"]
                  else f"spine text '{m['spine_text']}' did not match the catalogue well enough (confidence {line['id_confidence']})", "low")
        if status == "needs_appraisal":
            queue(m["id"], f"needs human appraisal: {p.get('appraisal_reason', '')}", "high")
        elif status == "identified" and not _counted(rc, status):
            queue(m["id"], "no sourced local price found, excluded from totals")
        if _counted(uv, status) and _counted(rc, status) and uv["amount"] > rc["amount"]:
            queue(m["id"], f"used value {uv['amount']} is above the new price {rc['amount']}: different sellers or editions, check both links")
        for label, v in (("replacement cost", rc), ("used value", uv)):
            if v.get("converted"):
                queue(m["id"], f"{label} converted from {v['original_amount']} {v['original_currency']} at {v['fx_rate']}", "low")
        if m.get("dims_rejected") and not line["spine_height_cm"]:
            queue(m["id"], f"depth gave {m['dims_rejected']}, which is not a book: dimensions left blank (bad depth frame)")
        elif not line["spine_height_cm"]:
            queue(m["id"], "no metric scale for this spine, dimensions unknown")
        elif line["dims_method"] == "reference_object":
            queue(m["id"], "dimensions scaled from catalogue-sized books in the same frame, not measured depth", "low")

    items = []
    for it in items_in:
        if it["id"] in corr["excluded_items"]:
            continue
        p = prices["items"].get(it["id"], {"status": "range", "replacement_cost": {"low": 0, "high": 0, "source": "", "url": "", "retrieved_at": ""}})
        dims = it.get("dimensions_cm") or {"w": 0, "h": 0, "d": 0}
        items.append({"id": it["id"], "category": it["category"], "description": it["description"], "brand_model": it["brand_model"],
                      "frame_ref": it["frame_ref"], "dimensions_cm": dims, "status": p["status"], "replacement_cost": p["replacement_cost"],
                      "confidence": round(min(1.0, it.get("sightings", 1) / 3), 2),  # seen in 3+ selected frames = 1.0; one glimpse = 0.33
                      "sightings": it.get("sightings", 1), "material": it["material"], "dims_method": it.get("dims_method") or ""})
        if p["status"] == "needs_appraisal":
            queue(it["id"], p.get("appraisal_reason", "needs appraisal"), "high")
        elif not _counted(p["replacement_cost"], p["status"]):
            queue(it["id"], "no matching local listing found, excluded from totals")
        if not it.get("dimensions_cm"):
            queue(it["id"], "no metric scale for this item, dimensions unknown", "low")

    for fid in measured.get("unread_frames", []):
        queue(f"frames/{fid}.jpg", "vision model output for this frame could not be read twice: its books and items are missing from the counts", "high")
    for note in room.get("notes", []):
        queue("room", note, "high" if not room.get("floor_area_m2") else "medium")
    for c in corr["applied"]:
        queue("correction", f"policyholder said '{c.get('kind')}' about '{c.get('target', '')}' at {c.get('t_s')} s: {c['result']}", "low")

    book_rc = [b for b in books if _counted(b["replacement_cost"], b["status"])]
    book_uv = [b for b in books if _counted(b["used_value"], b["status"])]
    item_ok = [i for i in items if _counted(i["replacement_cost"], i["status"])]
    totals = {
        "book_count": len(books),
        "books_identified": sum(b["status"] == "identified" for b in books),
        "books_unidentified": sum(b["status"] == "unidentified" for b in books),
        # shortcut: upright spines only; a flat stack's footprint is left out after exclusions, add it if stacks are common.
        "shelf_run_m": round(sum(b["spine_thickness_cm"] for b in books if b["orientation"] == "upright") / 100, 2),
        "books_replacement_cost": round(sum(b["replacement_cost"]["amount"] for b in book_rc), 2),
        "books_used_value": round(sum(b["used_value"]["amount"] for b in book_uv), 2),
        "items_replacement_cost_low": round(sum(i["replacement_cost"]["low"] for i in item_ok), 2),
        "items_replacement_cost_high": round(sum(i["replacement_cost"]["high"] for i in item_ok), 2),
        "excluded_from_totals": (len(books) - len(book_rc)) + (len(items) - len(item_ok)),
        "currency": currency,
    }
    for line in books + items:
        assert Path(run_dir, line["frame_ref"]).exists(), f"frame_ref {line['frame_ref']} of {line['id']} is not a saved frame"

    room_out = {k: room.get(k, 0) for k in ("length_m", "width_m", "height_m", "floor_area_m2", "wall_area_m2", "shelved_wall_area_m2", "scale_method", "confidence")}
    room_out.update({k: v for k, v in room.items() if k not in room_out and k != "notes"})
    return {
        "sweep": {k: sweep.get(k, "") for k in ("id", "captured_at", "device", "duration_s", "country", "currency", "second_country", "second_currency")},
        "room": room_out, "books": books, "items": items, "totals": totals, "review_queue": review,
        "meta": {"corrections": corr["applied"], "excluded_by_policyholder": {"books": len(corr["excluded_books"]), "items": len(corr["excluded_items"])}},
    }


def finish(run_dir: Path, packet: dict, ledger_summary: dict) -> dict:
    sweep = _read(run_dir, "sweep.json")
    packet["meta"]["ledger"] = ledger_summary
    if sweep.get("sweep_ended_at"):
        packet["meta"]["packet_ready_s"] = round(time.time() - sweep["sweep_ended_at"], 1)
    Path(run_dir, "claim_packet.json").write_text(json.dumps(packet, indent=1, ensure_ascii=False), encoding="utf-8")
    return packet


def _money(x: float, currency: str) -> str:
    words = {"INR": "rupees", "USD": "dollars", "GBP": "pounds", "EUR": "euros"}
    return f"{x:,.0f} {words.get(currency, currency)}"


def voice_summary(packet: dict) -> str:
    """What the live agent reads aloud, word for word. Every number comes from the packet."""
    t, r, cur = packet["totals"], packet["room"], packet["totals"].get("currency", "")
    parts = [
        f"Your claim packet is ready. I counted {t['book_count']} books, {t['books_identified']} identified from their spines"
        + (f", on about {t['shelf_run_m']} metres of shelf." if t["shelf_run_m"] else "."),
        f"Sourced replacement cost for the priced books is {_money(t['books_replacement_cost'], cur)}, and their used value is {_money(t['books_used_value'], cur)}.",
    ]
    if t["items_replacement_cost_high"]:
        parts.append(f"The other items come to between {_money(t['items_replacement_cost_low'], cur)} and {_money(t['items_replacement_cost_high'], cur)}.")
    if r.get("floor_area_m2"):
        wall = f" and {r['wall_area_m2']} square metres of wall" if r.get("wall_area_m2") else ""
        parts.append(f"The room measures about {r['floor_area_m2']} square metres of floor{wall}.")
    parts.append(f"{t['excluded_from_totals']} lines are left out of the totals and {len(packet['review_queue'])} notes need a human to review them.")
    return " ".join(parts)
