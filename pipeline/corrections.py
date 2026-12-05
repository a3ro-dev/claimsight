"""Apply what the policyholder said during the sweep, by the frame that was on screen when they said it."""

from __future__ import annotations

import json
from pathlib import Path


def _nearest(lines: list[dict], frame_ref: str, w: float, h: float) -> dict | None:
    here = [x for x in lines if x["frame_ref"] == frame_ref and x.get("box_px")]
    centre = lambda x: ((x["box_px"][0] + x["box_px"][2]) / 2 - w / 2) ** 2 + ((x["box_px"][1] + x["box_px"][3]) / 2 - h / 2) ** 2
    return min(here, key=centre, default=None)


def apply_corrections(run_dir: Path, books: list[dict], items: list[dict], frames_by_id: dict[str, dict]) -> dict:
    """books/items: measure.json lines (need frame_ref, box_px, shelf). Returns what changed; inputs are not mutated."""
    out = {"excluded_books": set(), "excluded_items": set(), "appraise": {}, "prints": set(), "title_hints": {}, "applied": []}
    path = Path(run_dir, "corrections.jsonl")
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        c = json.loads(line)
        frame = frames_by_id.get(c.get("frame_id") or "")
        if not frame:
            out["applied"].append({**c, "result": "no frame was on screen, recorded only"})
            continue
        ref, w, h = frame["file"], frame["w"], frame["h"]
        # A book seen in several frames counts as "in" this frame if any of its sightings was here.
        seen_books = [{**b, "frame_ref": ref} for b in books if c["frame_id"] in b.get("frames", []) or b["frame_ref"] == ref]
        book = _nearest(seen_books, ref, w, h)
        kind, result = c.get("kind"), ""
        if kind == "exclude":
            if book:
                gone = {b["id"] for b in books if b["shelf"] == book["shelf"]}
                out["excluded_books"] |= gone
                result = f"excluded shelf {book['shelf']} ({len(gone)} books)"
            else:
                gone = {i["id"] for i in items if i["frame_ref"] == ref}
                out["excluded_items"] |= gone
                result = f"excluded {len(gone)} items in {ref}"
        elif kind in ("first_edition", "signed") and book:
            out["appraise"][book["id"]] = f"policyholder says it is {kind.replace('_', ' ')}"
            result = f"{book['id']} sent to appraisal"
        elif kind in ("print", "original"):
            art = _nearest([i for i in items if i["category"] == "art"], ref, w, h)
            if art and kind == "print":
                out["prints"].add(art["id"])
            result = f"{art['id']} marked {kind}" if art else "no art in that frame, recorded only"
        elif kind == "title" and book:
            out["title_hints"][book["id"]] = c.get("value") or c.get("target", "")
            result = f"title hint for {book['id']} (still checked against the catalogue)"
        out["applied"].append({**c, "result": result or "recorded only"})
    return out
