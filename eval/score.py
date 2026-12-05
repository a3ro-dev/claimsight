"""Score a claim packet against hand-collected ground truth, per the brief's pass bars.

    python -m eval.score runs/<sweep_id>/claim_packet.json [eval/ground_truth]

Conventions the ground-truth sheet must follow (same as the pipeline):
- shelf ids are U<unit>-S<shelf>: units numbered in sweep order, shelves from the top, position from the left.
- wall area is gross (2·(L+W)·H for a rectangle), doors and windows not subtracted.
- every book on the shelves gets a row in books.csv, illegible ones too (legible = n, title empty).
"""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

TITLE_MATCH = 0.8  # normalised similarity for "same title"


def norm(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return " ".join(s.split())


def same_title(a: str, b: str) -> bool:
    # "Dune" vs "Dune: Deluxe Edition": a subtitle is still the same work.
    a, b = norm((a or "").split(":")[0]), norm((b or "").split(":")[0])
    if not a or not b:
        return False
    return a == b or SequenceMatcher(None, a, b).ratio() >= TITLE_MATCH


def num(v) -> float | None:
    try:
        return float(v) if v is not None and str(v).strip() != "" else None
    except ValueError:
        return None


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [r for r in csv.DictReader(f) if any((v or "").strip() for v in r.values())]


def pct_err(got, true) -> float | None:
    return None if got in (None, 0) or not true else abs(got - true) / true


def mape(errs: list[float]) -> float | None:
    return sum(errs) / len(errs) if errs else None


def match_book(gt: dict, books: list[dict]) -> dict | None:
    if gt.get("title"):
        for b in books:
            if b.get("status") == "identified" and same_title(b.get("title", ""), gt["title"]):
                return b
    for b in books:
        if b.get("shelf") == gt["shelf"] and str(b.get("position")) == str(gt["position"]):
            return b
    return None


def score(packet: dict, gt_dir: Path) -> list[dict]:
    gt_books = read_csv(gt_dir / "books.csv")
    gt_items = read_csv(gt_dir / "items.csv")
    room_gt = {r["key"]: r["value"] for r in read_csv(gt_dir / "room.csv")}
    books, items, room = packet.get("books", []), packet.get("items", []), packet.get("room", {})
    rows = []

    def row(measure, got, bar, ok, detail=""):
        rows.append({"measure": measure, "result": got, "bar": bar, "pass": ok, "detail": detail})

    true_n, sys_n = len(gt_books), packet.get("totals", {}).get("book_count", len(books))
    e = pct_err(sys_n, true_n)
    row("Book count", f"{sys_n} vs {true_n} true ({e:.1%} off)" if e is not None else "n/a", "within 5%", e is not None and e <= 0.05)

    legible = [g for g in gt_books if g.get("legible", "").strip().lower().startswith("y") and g.get("title")]
    identified = [b for b in books if b.get("status") == "identified"]
    correct = sum(1 for g in legible if any(same_title(b.get("title", ""), g["title"]) for b in identified))
    wrong = sum(1 for b in identified if not any(same_title(b.get("title", ""), g.get("title", "")) for g in gt_books))
    if legible:
        c, w = correct / len(legible), wrong / len(legible)
        row("Title ID correct", f"{c:.1%} ({correct}/{len(legible)} legible)", ">= 70%", c >= 0.70)
        row("Title ID confidently wrong", f"{w:.1%} ({wrong} identified titles not on the shelves)", "<= 3% of legible", w <= 0.03)

    errs, misses = [], 0
    for g in [g for g in gt_books if num(g.get("height_cm")) and num(g.get("thickness_cm"))]:
        b = match_book(g, books)
        if not b or not b.get("spine_height_cm") or not b.get("spine_thickness_cm"):
            misses += 1
            continue
        errs += [pct_err(b["spine_height_cm"], num(g["height_cm"])), pct_err(b["spine_thickness_cm"], num(g["thickness_cm"]))]
    m = mape(errs)
    row("Spine dimensions", f"mean error {m:.1%} over {len(errs)//2} spines" if m is not None else "n/a", "<= 15% (hand-measured 20)",
        m is not None and m <= 0.15 and misses == 0, f"{misses} measured spines not matched or not measured (counted as fail)")

    errs, misses = [], 0
    for g in [g for g in gt_books if num(g.get("price_new"))]:
        b = match_book(g, books)
        got = ((b or {}).get("replacement_cost") or {}).get("amount")
        if not got:
            misses += 1
            continue
        errs.append(pct_err(got, num(g["price_new"])))
    m = mape(errs)
    row("Book prices", f"mean error {m:.1%} over {len(errs)} books" if m is not None else "n/a", "<= 25% (hand-checked 15)",
        m is not None and m <= 0.25, f"{misses} hand-checked books had no system price (excluded or unmatched)")

    want = Counter(i["category"].strip().lower() for i in gt_items)
    have = Counter((i.get("category") or "").strip().lower() for i in items)
    found = sum(min(n, have[c]) for c, n in want.items())
    if want:
        r = found / sum(want.values())
        row("Non-book items", f"{r:.1%} ({found}/{sum(want.values())}) found with right category", ">= 80%", r >= 0.80)

    L, W, H = (num(room_gt.get(k)) for k in ("length_m", "width_m", "height_m"))
    floor_true = num(room_gt.get("floor_area_m2")) or (L * W if L and W else None)
    wall_true = num(room_gt.get("wall_area_m2")) or (2 * (L + W) * H if L and W and H else None)
    for name, got, true, bar in (("Floor area", room.get("floor_area_m2"), floor_true, 0.10), ("Wall area", room.get("wall_area_m2"), wall_true, 0.15)):
        e = pct_err(got, true)
        row(name, f"{got} vs {true:.2f} m2 ({e:.1%} off)" if e is not None else "n/a", f"within {bar:.0%}", e is not None and e <= bar)

    t = (packet.get("meta") or {}).get("packet_ready_s")
    row("Time to packet", f"{t:.0f} s after sweep end" if t is not None else "n/a", "< 300 s", t is not None and t < 300)
    return rows


def to_markdown(rows: list[dict]) -> str:
    out = ["| measure | result | pass bar | pass |", "| --- | --- | --- | --- |"]
    for r in rows:
        out.append(f"| {r['measure']} | {r['result']}{' (' + r['detail'] + ')' if r['detail'] else ''} | {r['bar']} | {'PASS' if r['pass'] else 'FAIL'} |")
    return "\n".join(out)


if __name__ == "__main__":
    packet_path = Path(sys.argv[1])
    gt = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).parent / "ground_truth"
    md = to_markdown(score(json.loads(packet_path.read_text(encoding="utf-8")), gt))
    (packet_path.parent / "results.md").write_text(md + "\n", encoding="utf-8")
    print(md)
