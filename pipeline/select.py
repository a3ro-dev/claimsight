"""Pick the frames worth sending to the vision model: sharp, not washed out, and not near-duplicates."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np

from pipeline.geometry import load_frames, quat_to_matrix

MIN_MOVE_M, MIN_TURN_DEG = 0.10, 8.0


def select(run_dir: Path) -> list[dict]:
    frames = load_frames(run_dir)
    if not frames:
        return []
    cap = int(os.getenv("MAX_FRAMES", "40"))
    median_blur = float(np.median([f["blur"] for f in frames]))
    # Relative to this run: phones and lighting differ too much for an absolute blur threshold.
    ok = [f for f in frames if f["blur"] >= 0.5 * median_blur and f["glare"] <= 0.05] or frames
    chosen: list[dict] = []
    if all(f.get("pose") for f in ok):
        for f in sorted(ok, key=lambda f: -f["blur"]):
            if all(not _same_view(f, c) for c in chosen):
                chosen.append(f)
    else:
        # No poses: the sharpest frame in each 1.5 s window.
        best: dict[int, dict] = {}
        for f in ok:
            k = int(f["t_s"] // 1.5)
            if k not in best or f["blur"] > best[k]["blur"]:
                best[k] = f
        chosen = list(best.values())
    # shortcut: over the cap we keep the sharpest, so a long sweep can lose coverage; raise MAX_FRAMES if a shelf goes missing.
    chosen = sorted(sorted(chosen, key=lambda f: -f["blur"])[:cap], key=lambda f: f["t_s"])
    (Path(run_dir) / "select.json").write_text(json.dumps({"frames": [f["frame_id"] for f in chosen]}, indent=1))
    return chosen


def _same_view(a: dict, b: dict) -> bool:
    move = np.linalg.norm(np.subtract(a["pose"]["p"], b["pose"]["p"]))
    fa, fb = quat_to_matrix(a["pose"]["q"])[:, 2], quat_to_matrix(b["pose"]["q"])[:, 2]
    turn = np.degrees(np.arccos(np.clip(np.dot(fa, fb), -1, 1)))
    return move < MIN_MOVE_M and turn < MIN_TURN_DEG
