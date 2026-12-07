"""Camera maths shared by measure and room. WebXR convention: camera looks down -Z, x right, y up, metres."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np


def load_frames(run_dir: Path) -> list[dict]:
    """Frames in capture order. Frames where ARCore had lost the room keep their photo and, if it is sane, their depth
    (depth is measured from the camera, so it still sizes spines), but lose pose and hits (their room position is wrong)."""
    path = Path(run_dir) / "frames.jsonl"
    if not path.exists():
        return []
    frames, prev = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        f = json.loads(line)
        if f.get("pose") and f.get("K"):
            lost = lost_tracking(f, prev)
            prev = f
            if lost:
                f = {**f, "pose": None, "depth": f.get("depth") if _sane_depth(f.get("depth")) else None, "hits": None, "tracking_lost": True}
        frames.append(f)
    return frames


def _sane_depth(d: dict | None) -> bool:
    """A depth map is usable on its own if most of its readings are inside a room (under 8 m)."""
    if not d:
        return False
    z = np.asarray(d["m"], dtype=float)
    z = z[z > 0]
    return z.size > 0 and float(np.mean(z > 8)) <= 0.2


def lost_tracking(f: dict, prev: dict | None) -> bool:
    """Physical checks in local-floor space (floor at y = 0): a lost ARCore session puts the room below the floor or far away."""
    p = np.asarray(f["pose"]["p"], dtype=float)
    if not -0.2 < p[1] < 2.5:  # the phone is never under the floor or above head height
        return True
    dt = f["t_s"] - prev["t_s"] if prev else 0
    if dt > 0 and np.linalg.norm(p - prev["pose"]["p"]) / dt > 2:  # faster than a person walks with a phone
        return True
    d = f.get("depth")
    if not d:
        return False
    gy, gx = np.mgrid[0:d["h"]:8, 0:d["w"]:8]
    z = np.asarray(d["m"], dtype=float).reshape(d["h"], d["w"])[gy, gx]
    ok = z > 0
    if not ok.any():
        return False
    K, z = f["K"], z[ok]
    u, v = (gx[ok] + 0.5) / d["w"] * f["w"], (gy[ok] + 0.5) / d["h"] * f["h"]
    world_y = (quat_to_matrix(f["pose"]["q"]) @ np.stack([(u - K["cx"]) / K["fx"] * z, -(v - K["cy"]) / K["fy"] * z, -z]))[1] + p[1]
    return float(np.mean((world_y < -0.3) | (world_y > 4) | (z > 8))) > 0.2


def quat_to_matrix(q) -> np.ndarray:
    x, y, z, w = q
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def depth_in_box(frame: dict, box_px) -> float | None:
    """Median metric depth (along the optical axis) inside a pixel box, else a hit-test point inside the box, else None."""
    d = frame.get("depth")
    if d:
        grid = np.asarray(d["m"], dtype=float).reshape(d["h"], d["w"])
        sx, sy = d["w"] / frame["w"], d["h"] / frame["h"]
        x0, y0, x1, y1 = box_px
        # Shrink the box a little so the median is not pulled by the shelf or neighbours behind the edges.
        cx0, cx1 = int(x0 * sx + (x1 - x0) * sx * 0.2), int(np.ceil(x1 * sx - (x1 - x0) * sx * 0.2))
        cy0, cy1 = int(y0 * sy + (y1 - y0) * sy * 0.2), int(np.ceil(y1 * sy - (y1 - y0) * sy * 0.2))
        cells = grid[max(cy0, 0):max(cy1, cy0 + 1), max(cx0, 0):max(cx1, cx0 + 1)]
        cells = cells[cells > 0]
        if cells.size:
            return float(np.median(cells))
    # Only a hit that lands on the box itself: the nearest one elsewhere may be the wall behind the shelf.
    x0, y0, x1, y1 = box_px[0] / frame["w"], box_px[1] / frame["h"], box_px[2] / frame["w"], box_px[3] / frame["h"]
    hits = [h for h in frame.get("hits") or [] if x0 <= h["u"] <= x1 and y0 <= h["v"] <= y1]
    if not hits or not frame.get("pose"):
        return None
    u, v = (x0 + x1) / 2, (y0 + y1) / 2
    hit = min(hits, key=lambda h: (h["u"] - u) ** 2 + (h["v"] - v) ** 2)
    cam = quat_to_matrix(frame["pose"]["q"]).T @ (np.asarray(hit["p"]) - np.asarray(frame["pose"]["p"]))
    return float(-cam[2]) if cam[2] < 0 else None


def pixel_to_world(frame: dict, u_px: float, v_px: float, depth_m: float) -> np.ndarray:
    K = frame["K"]
    cam = np.array([(u_px - K["cx"]) / K["fx"] * depth_m, -(v_px - K["cy"]) / K["fy"] * depth_m, -depth_m])
    return quat_to_matrix(frame["pose"]["q"]) @ cam + np.asarray(frame["pose"]["p"])


def facing_cos(frame: dict) -> float:
    """cos of the angle between the camera axis and the surface normal at image centre (1 = square on)."""
    hits = [h for h in frame.get("hits") or [] if h.get("n")]
    if not hits or not frame.get("pose"):
        return 1.0
    centre = min(hits, key=lambda h: (h["u"] - 0.5) ** 2 + (h["v"] - 0.5) ** 2)
    forward = -quat_to_matrix(frame["pose"]["q"])[:, 2]
    # shortcut: clamped at 0.5 (60°): steeper views are rare and the correction blows up; frames that oblique should be skipped instead.
    return max(abs(float(np.dot(forward, centre["n"]))), 0.5)
