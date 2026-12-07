"""Metric scale, de-duplication and shelf layout for spines and items.

Scale comes from ARCore: a spine box of w px at depth d metres is w * d / fx metres wide (pinhole model).
Without ARCore, dims stay null here; identify.py back-fills them from catalog-sized books in the same frame.
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

from pipeline.vision import parse
from pipeline.identify import _has, tokens
from pipeline.geometry import depth_in_box, facing_cos, pixel_to_world, quat_to_matrix


def _metric(frame: dict, box: list[float]) -> tuple[float, float, list[float]] | None:
    """(width_cm, height_cm, world centre or None) of a box, or None without metric data.
    Size needs only depth and intrinsics; the world centre also needs a trusted pose."""
    if not frame.get("K"):
        return None
    d = depth_in_box(frame, box)
    if not d:
        return None
    K = frame["K"]
    w_cm = (box[2] - box[0]) * d * 100 / K["fx"] / facing_cos(frame)
    h_cm = (box[3] - box[1]) * d * 100 / K["fy"]
    if not frame.get("pose"):
        return w_cm, h_cm, None
    centre = pixel_to_world(frame, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2, d)
    return w_cm, h_cm, centre.round(4).tolist()


def _text_sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _same_spine(a: dict, b: dict) -> bool:
    if a["world"] and b["world"]:
        if a["orientation"] != b["orientation"] or (a["text"] and b["text"] and _text_sim(a["text"], b["text"]) < 0.5):
            return False
        # Neighbouring spines sit one thickness apart, so the merge radius must stay under half a thickness.
        thick = min(a["spine_thickness_cm"] or 3, b["spine_thickness_cm"] or 3)
        return np.linalg.norm(np.subtract(a["world"], b["world"])) * 100 < max(1.2, 0.5 * thick)
    # No positions: the same spine read again in another frame. OCR cuts readings short ("...Stories For Clas" vs
    # "...Stories"), so every word of the shorter reading on the longer one counts as the same book. Never within one
    # frame: two copies side by side are two books.
    if not (a["text"] and b["text"]) or a["frame_id"] == b["frame_id"]:
        return False
    short, long_ = sorted((tokens(a["text"]), tokens(b["text"])), key=len)
    return _text_sim(a["text"], b["text"]) > 0.9 or (len(short) >= 2 and all(_has(t, set(long_)) for t in short))


def _merge(spines: list[dict]) -> list[dict]:
    kept: list[dict] = []
    for s in sorted(spines, key=lambda s: -s["blur"]):
        twin = next((k for k in kept if _same_spine(k, s)), None)
        if twin is None:
            kept.append({**s, "frames": [s["frame_id"]]})
            continue
        twin["frames"].append(s["frame_id"])
        # Sharper frame wins the box; the text keeps every word either reading saw, so a cover blurb in one frame
        # does not erase the author's name read in another.
        have = set(tokens(twin["text"]))
        extra = [w for w in s["text"].split() if (t := tokens(w)) and not all(_has(x, have) for x in t)]
        if extra:
            twin["text"] = f"{twin['text']} {' '.join(extra)}".strip()
            twin["legible"] = True
        twin["publisher_text"] = twin["publisher_text"] or s["publisher_text"]
        if not twin["dims_method"] and s["dims_method"]:
            # The sharpest frame can be one where ARCore had lost the room; a later sighting with good depth sizes it.
            # Size only: the world position belongs to the other frame's pose, which layout reads by frame_id.
            twin.update({k: s[k] for k in ("spine_height_cm", "spine_thickness_cm", "dims_method", "dims_rejected")})
    return kept


def _cluster_1d(values: list[float], gap: float) -> list[int]:
    """Single-linkage clusters along one axis; returns a cluster index per value, ordered by value."""
    order = np.argsort(values)
    labels, current = [0] * len(values), 0
    for prev, nxt in zip(order, order[1:]):
        if values[nxt] - values[prev] > gap:
            current += 1
        labels[nxt] = current
    return labels


def _layout(books: list[dict], frames: dict[str, dict]) -> None:
    """Fill shelf ids U<unit>-S<row> and positions from world geometry (or frame order without it)."""
    placed = [b for b in books if b["world"]]
    for b in [b for b in books if not b["world"]]:
        # shortcut: without poses each frame is treated as one shelf, positions left to right in that frame.
        b["shelf"], b["box_x"] = f"F{b['frame_id']}", b["box_px"][0]
    if placed:
        # Units: books further than 40 cm apart on the floor plan belong to different bookcases.
        xz = np.array([[b["world"][0], b["world"][2]] for b in placed])
        unit_of = _units(xz, 0.4)
        first_seen: dict[int, float] = {}
        for b, u in zip(placed, unit_of):
            first_seen[u] = min(first_seen.get(u, 1e9), frames[b["frame_id"]]["t_s"])
        unit_name = {u: f"U{i + 1}" for i, u in enumerate(sorted(first_seen, key=first_seen.get))}
        for u in set(unit_of):
            members = [b for b, k in zip(placed, unit_of) if k == u]
            # Rows: books on one board share a bottom edge; a gap over 8 cm starts a new shelf.
            bottoms = [b["world"][1] - (b["spine_height_cm"] if b["orientation"] == "upright" else b["spine_thickness_cm"] or 0) / 200 for b in members]
            rows = _cluster_1d(bottoms, 0.08)
            n_rows = max(rows) + 1
            right = np.mean([quat_to_matrix(frames[b["frame_id"]]["pose"]["q"])[:, 0] for b in members], axis=0)
            for b, r in zip(members, rows):
                b["shelf"] = f"{unit_name[u]}-S{n_rows - r}"  # rows were sorted bottom-up; shelves count from the top
                b["box_x"] = float(np.dot(b["world"], right))
    by_shelf: dict[str, list[dict]] = {}
    for b in books:
        by_shelf.setdefault(b["shelf"], []).append(b)
    for row in by_shelf.values():
        # Left to right; a flat stack shares one x, so the top book comes first.
        row.sort(key=lambda b: (round(b["box_x"], 2), -(b["world"] or [0, 0, 0])[1]))
        for i, b in enumerate(row, 1):
            b["position"] = i


def _units(xz: np.ndarray, gap: float) -> list[int]:
    parent = list(range(len(xz)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    close = np.linalg.norm(xz[:, None] - xz[None], axis=2) < gap  # n^2 is fine for a few hundred books
    for i, j in zip(*np.nonzero(np.triu(close, 1))):
        parent[root(i)] = root(j)
    roots = [root(i) for i in range(len(xz))]
    remap = {r: k for k, r in enumerate(dict.fromkeys(roots))}
    return [remap[r] for r in roots]


def measure(run_dir: Path, frames_by_id: dict[str, dict], vision: dict) -> tuple[dict, dict]:
    spines, raw_items = [], []
    for fid, raw in vision.items():
        f = frames_by_id[fid]
        out = parse(raw, f["w"], f["h"])
        for s in out.get("spines", []):
            m = _metric(f, s["box_px"])
            upright = s.get("orientation", "upright") != "flat"
            w_cm, h_cm, world = m if m else (None, None, None)
            tall, thin = (h_cm, w_cm) if upright else (w_cm, h_cm)
            # Physical sanity, not tuning: no book spine is over 60 cm tall or 15 cm thick. Bad depth (a phone's first
            # depth frames, a box around a whole cover) lands here and is blanked and queued, never reported.
            rejected = bool(m) and not (5 <= tall <= 60 and 0.3 <= thin <= 15)
            if rejected:
                m = None
            spines.append({
                "frame_id": fid, "blur": f["blur"], "box_px": [round(v, 1) for v in s["box_px"]],
                "text": (s.get("text") or "").strip(), "publisher_text": (s.get("publisher") or "").strip(),
                "orientation": "upright" if upright else "flat", "legible": bool(s.get("legible")) and bool(s.get("text")),
                # Upright: the spine's long side is vertical. Flat: it lies horizontally.
                "spine_height_cm": round(h_cm if upright else w_cm, 1) if m else None,
                "spine_thickness_cm": round(w_cm if upright else h_cm, 1) if m else None,
                "dims_method": "arcore_depth" if m else None, "world": world if m else None,
                "dims_rejected": f"{tall:.0f} x {thin:.0f} cm" if rejected else "",
            })
        for it in out.get("items", []):
            m = _metric(f, it["box_px"])
            raw_items.append({**{k: it.get(k, "") for k in ("category", "description", "material", "brand_model")},
                              "frame_id": fid, "blur": f["blur"], "box_px": [round(v, 1) for v in it["box_px"]],
                              "dimensions_cm": {"w": round(m[0]), "h": round(m[1]), "d": 0} if m else None,
                              "dims_method": "arcore_depth" if m else None, "world": m[2] if m else None})

    books = _merge(spines)
    _layout(books, frames_by_id)
    books.sort(key=lambda b: (b["shelf"], b["position"]))
    out_books = [{
        "id": f"b{i:03d}", "shelf": b["shelf"], "position": b["position"], "frame_ref": f"frames/{b['frame_id']}.jpg",
        "frames": b["frames"], "box_px": b["box_px"], "spine_text": b["text"], "publisher_text": b["publisher_text"],
        "orientation": b["orientation"], "legible": b["legible"], "spine_height_cm": b["spine_height_cm"],
        "spine_thickness_cm": b["spine_thickness_cm"], "dims_method": b["dims_method"], "world": b["world"],
        "dims_rejected": b["dims_rejected"],
    } for i, b in enumerate(books, 1)]

    run = sum(b["spine_thickness_cm"] or 0 for b in out_books if b["orientation"] == "upright")
    stacks: dict[tuple, float] = {}
    for b in out_books:
        if b["orientation"] == "flat" and b["spine_height_cm"]:
            key = (b["shelf"], round(b["world"][0], 1) if b["world"] else b["position"])
            stacks[key] = max(stacks.get(key, 0), b["spine_height_cm"])
    measured = {"books": out_books, "shelf_run_m": round((run + sum(stacks.values())) / 100, 2), "units": _unit_sizes(out_books),
                "unread_frames": sorted(fid for fid, raw in vision.items() if "error" in raw)}

    items = _merge_items(raw_items)
    out_items = {"items": [{"id": f"i{i:03d}", **{k: it[k] for k in ("category", "description", "material", "brand_model", "box_px", "dimensions_cm", "dims_method", "world", "sightings")},
                            "frame_ref": f"frames/{it['frame_id']}.jpg"} for i, it in enumerate(items, 1)]}
    Path(run_dir, "measure.json").write_text(json.dumps(measured, indent=1))
    Path(run_dir, "items.json").write_text(json.dumps(out_items, indent=1))
    return measured, out_items


def _unit_sizes(books: list[dict]) -> list[dict]:
    """Bookcase footprint on the wall from where its books sit: used for shelved wall area if no shelving item was measured."""
    units: dict[str, list[dict]] = {}
    for b in books:
        if b["world"] and b["shelf"].startswith("U"):
            units.setdefault(b["shelf"].split("-")[0], []).append(b)
    out = []
    for name, members in sorted(units.items()):
        pts = np.array([b["world"] for b in members])
        xz = pts[:, [0, 2]]
        span = float(np.linalg.norm(xz.max(axis=0) - xz.min(axis=0)))
        half_h = max(b["spine_height_cm"] or 0 for b in members) / 100
        out.append({"id": name, "width_m": round(span + 0.05, 2), "height_m": round(float(pts[:, 1].max() - pts[:, 1].min()) + half_h, 2)})
    return out


def _same_name(a: str, b: str) -> bool:
    """'laptop' and 'laptop edge/side' are one laptop seen twice. shortcut: without positions two lamps of one kind
    merge into one line, an undercount; upgrade by matching on image crops when sweeps without AR matter."""
    wa, wb = (set(re.findall(r"[a-z]+", s.lower())) - {"a", "an", "the", "of", "or", "and", "on", "in", "with"} for s in (a, b))
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def _merge_items(items: list[dict]) -> list[dict]:
    kept: list[dict] = []
    for it in sorted(items, key=lambda i: -i["blur"]):
        same = next((k for k in kept if k["category"] == it["category"] and (
            np.linalg.norm(np.subtract(k["world"], it["world"])) < 0.5 if k["world"] and it["world"]
            else _same_name(k["description"], it["description"]))), None)
        if same is None:
            kept.append({**it, "sightings": 1})
            continue
        same["sightings"] += 1
        if not same["brand_model"] and it["brand_model"]:
            same["brand_model"] = it["brand_model"]
    return kept
