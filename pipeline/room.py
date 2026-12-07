"""Room size from the ARCore points seen during the sweep (local-floor space: y up, floor at y ≈ 0)."""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from pipeline.geometry import pixel_to_world, quat_to_matrix

M2_TO_SQFT, M_TO_FT = 10.7639, 3.28084
WALL_BAND_LOW = 1.2  # above most furniture, so table and sofa points do not pull the walls inwards


def world_points(frames: list[dict], stride: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """All metric points: hit-test points plus a sparse sample of each depth map. Also returns ceiling candidates."""
    pts, ceiling = [], []
    for f in frames:
        if not f.get("pose") or not f.get("K"):
            continue
        looking_up = -quat_to_matrix(f["pose"]["q"])[1, 2] > 0.7  # camera forward is -Z; its y part > 0.7 = tilted up past ~45°
        for h in f.get("hits") or []:
            pts.append(h["p"])
            if h.get("n") and h["n"][1] < -0.7:  # surface facing down = ceiling
                ceiling.append(h["p"])
        d = f.get("depth")
        if not d:
            continue
        grid = np.asarray(d["m"], dtype=float).reshape(d["h"], d["w"])
        for gy in range(0, d["h"], stride):
            for gx in range(0, d["w"], stride):
                z = grid[gy, gx]
                if 0.2 < z < 8:
                    p = pixel_to_world(f, (gx + 0.5) / d["w"] * f["w"], (gy + 0.5) / d["h"] * f["h"], z)
                    pts.append(p)
                    if looking_up:
                        ceiling.append(p)
    return np.asarray(pts, dtype=float).reshape(-1, 3), np.asarray(ceiling, dtype=float).reshape(-1, 3)


def room(run_dir: Path, frames: list[dict], measured: dict, items: dict) -> dict:
    out = {"length_m": 0, "width_m": 0, "height_m": 0, "floor_area_m2": 0, "wall_area_m2": 0, "shelved_wall_area_m2": 0,
           "scale_method": "", "confidence": 0, "shape_method": "", "notes": []}
    pts, ceiling = world_points(frames)
    if len(pts) < 50:
        out["notes"].append("No ARCore depth in this sweep, so the room has no metric scale. Room size left empty for a tape measure.")
        return _write(run_dir, out)
    out["scale_method"] = "ARCore depth + hit-test points in WebXR local-floor space (metres)"

    height = float(np.percentile(ceiling[:, 1], 90)) if len(ceiling) >= 5 else 0.0
    if not height:
        out["notes"].append("Ceiling never seen (no upward look during the sweep): height and wall area left empty.")
    # No ceiling seen: the highest points actually measured, never an assumed ceiling (a tall bookcase would hide its wall).
    top = height - 0.3 if height else float(np.percentile(pts[:, 1], 99))
    wall = pts[(pts[:, 1] > WALL_BAND_LOW) & (pts[:, 1] < top)][:, [0, 2]].astype(np.float32)
    if len(wall) < 30:
        out["notes"].append("Too few wall points above furniture height to place the walls.")
        return _write(run_dir, out)

    (cx, cz), _, angle = cv2.minAreaRect(wall)
    # Trim stray points (window glare, doorways) with percentiles along the rectangle's own axes.
    a = np.radians(angle)
    axes = np.array([[np.cos(a), np.sin(a)], [-np.sin(a), np.cos(a)]])
    local = (wall - [cx, cz]) @ axes.T
    lo, hi = np.percentile(local, 1, axis=0), np.percentile(local, 99, axis=0)
    dims = hi - lo
    length, width = float(max(dims)), float(min(dims))
    inside = wall[np.all((local >= lo) & (local <= hi), axis=1)]
    hull = cv2.convexHull(inside)
    hull_area, rect_area = float(cv2.contourArea(hull)), length * width
    if hull_area / rect_area < 0.9:
        floor, perimeter = hull_area, float(cv2.arcLength(hull, True))
        out["shape_method"] = (f"non-rectangular: wall points cover {hull_area / rect_area:.0%} of their bounding rectangle, "
                               "so floor = convex hull of wall points. A concave room (L-shape) is overestimated by the hull.")
        out["notes"].append("Non-rectangular room: floor area is a convex-hull estimate, check with a tape.")
    else:
        floor, perimeter = rect_area, 2 * (length + width)
        out["shape_method"] = "rectangle: minimum-area rectangle around wall points (1st-99th percentile along each axis)"

    # Coverage: share of 10° sectors around the room centre that contain wall points.
    ang = np.degrees(np.arctan2(inside[:, 1] - cz, inside[:, 0] - cx)) % 360
    coverage = len(set((ang // 10).astype(int))) / 36

    shelving = [i for i in items.get("items", []) if i["category"] == "shelving" and i.get("dimensions_cm")]
    if shelving:
        shelved = sum(i["dimensions_cm"]["w"] * i["dimensions_cm"]["h"] for i in shelving) / 1e4
        shelved_how = "shelving items measured from depth"
    else:
        shelved = sum(u["width_m"] * u["height_m"] for u in measured.get("units", []))
        shelved_how = "extent of the books on each bookcase"
    out.update({
        "length_m": round(length, 2), "width_m": round(width, 2), "height_m": round(height, 2),
        "floor_area_m2": round(floor, 2), "wall_area_m2": round(perimeter * height, 2) if height else 0,
        "shelved_wall_area_m2": round(shelved, 2), "shelved_wall_method": shelved_how,
        "confidence": round(coverage * (1.0 if height else 0.6), 2),
        "length_ft": round(length * M_TO_FT, 1), "width_ft": round(width * M_TO_FT, 1), "height_ft": round(height * M_TO_FT, 1),
    })
    out["floor_area_sqft"] = round(out["floor_area_m2"] * M2_TO_SQFT, 1)
    out["wall_area_sqft"] = round(out["wall_area_m2"] * M2_TO_SQFT, 1)
    out["shelved_wall_area_sqft"] = round(out["shelved_wall_area_m2"] * M2_TO_SQFT, 1)
    if coverage < 0.75:
        out["notes"].append(f"Walls only seen in {coverage:.0%} of directions; unseen walls make the room look smaller.")
    return _write(run_dir, out)


def _write(run_dir: Path, out: dict) -> dict:
    Path(run_dir, "room.json").write_text(json.dumps(out, indent=1))
    return out
