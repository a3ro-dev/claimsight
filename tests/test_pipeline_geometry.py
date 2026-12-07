import tempfile
import unittest
from pathlib import Path

import numpy as np

import json

from pipeline.geometry import load_frames
from pipeline.measure import measure
from pipeline.room import room

IDENTITY = {"p": [0, 1.4, 0], "q": [0, 0, 0, 1]}  # camera 1.4 m up, looking down -Z
K = {"fx": 1000, "fy": 1000, "cx": 500, "cy": 500}


def frame(fid, t, pose=IDENTITY, depth_m=1.0, hits=None):
    return {"frame_id": fid, "t_s": t, "file": f"frames/{fid}.jpg", "w": 1000, "h": 1000, "blur": 100, "glare": 0,
            "pose": pose, "K": K, "depth": {"w": 10, "h": 10, "m": [depth_m] * 100}, "hits": hits or []}


def wall_hits(corners, step=0.1):
    """Hit-test points along the walls of a floor polygon, 1.3-2.3 m up, plus a few ceiling hits at 2.6 m."""
    hits = []
    for (x0, z0), (x1, z1) in zip(corners, corners[1:] + corners[:1]):
        n = int(np.hypot(x1 - x0, z1 - z0) / step)
        for i in range(n):
            x, z = x0 + (x1 - x0) * i / n, z0 + (z1 - z0) * i / n
            for y in (1.3, 1.8, 2.3):
                hits.append({"u": 0.5, "v": 0.5, "p": [x, y, z], "n": [0, 0, 1]})
    hits += [{"u": 0.5, "v": 0.5, "p": [1, 2.6, 1], "n": [0, -1, 0]} for _ in range(6)]
    return hits


def no_depth(f):
    f["depth"] = None
    return f


class RoomTest(unittest.TestCase):
    def test_rectangle(self):
        corners = [(0, 0), (4, 0), (4, 3), (0, 3)]
        r = room(Path(tempfile.mkdtemp()), [no_depth(frame("f1", 0, hits=wall_hits(corners)))], {"units": []}, {"items": []})
        self.assertAlmostEqual(r["floor_area_m2"], 12.0, delta=12 * 0.02)
        self.assertAlmostEqual(r["wall_area_m2"], 2 * 7 * 2.6, delta=36.4 * 0.02)
        self.assertTrue(r["shape_method"].startswith("rectangle"))

    def test_l_shape_flagged(self):
        corners = [(0, 0), (4, 0), (4, 2), (2, 2), (2, 4), (0, 4)]
        r = room(Path(tempfile.mkdtemp()), [no_depth(frame("f1", 0, hits=wall_hits(corners)))], {"units": []}, {"items": []})
        self.assertTrue(r["shape_method"].startswith("non-rectangular"))

    def test_no_arcore_leaves_room_empty(self):
        f = frame("f1", 0)
        f.update(pose=None, K=None, depth=None)
        r = room(Path(tempfile.mkdtemp()), [f], {"units": []}, {"items": []})
        self.assertEqual(r["floor_area_m2"], 0)
        self.assertTrue(r["notes"])


class MeasureTest(unittest.TestCase):
    def test_depth_scale_and_dedupe(self):
        run = Path(tempfile.mkdtemp())
        # Second frame: camera 0.5 cm to the right, so the same spine sits 5 px further left.
        moved = {"p": [0.005, 1.4, 0], "q": [0, 0, 0, 1]}
        frames = {"f1": frame("f1", 0), "f2": frame("f2", 1, pose=moved)}
        # Raw model rows: [ymin, xmin, ymax, xmax, text, publisher, u|f] in 0-1000 (these frames are 1000 px, so also pixels).
        vision = {
            "f1": {"s": [[400, 500, 600, 530, "DUNE HERBERT", "", "u"], [400, 540, 610, 565, "", "", "u"]], "i": []},
            "f2": {"s": [[400, 495, 600, 525, "DUNE HERBERT", "", "u"]], "i": []},
        }
        books = measure(run, frames, vision)[0]["books"]
        self.assertEqual(len(books), 2)  # Dune seen twice is one book; the blank spine next to it is another
        dune = next(b for b in books if b["spine_text"])
        self.assertAlmostEqual(dune["spine_height_cm"], 20.0, delta=0.4)    # 200 px at 1 m with fx 1000
        self.assertAlmostEqual(dune["spine_thickness_cm"], 3.0, delta=0.06)
        self.assertEqual(sorted(dune["frames"]), ["f1", "f2"])
        self.assertEqual([b["position"] for b in books], [1, 2])
        self.assertTrue(all(b["shelf"] == "U1-S1" for b in books))

    def test_lost_tracking_frames_lose_their_metric_data(self):
        run = Path(tempfile.mkdtemp())
        frames = [frame("f1", 0),                                                    # 1.4 m up, wall 1 m away: fine
                  frame("f2", 1, pose={"p": [0, -0.18, 0], "q": [0, 0, 0, 1]}),      # phone under the floor
                  frame("f3", 2, depth_m=30.0),                                      # a 30 m wall in a home
                  frame("f4", 2.5, pose={"p": [3, 1.4, 0], "q": [0, 0, 0, 1]})]      # 3 m in half a second
        (run / "frames.jsonl").write_text("".join(json.dumps(f) + "\n" for f in frames))
        loaded = load_frames(run)
        self.assertEqual([bool(f.get("tracking_lost")) for f in loaded], [False, True, True, True])
        self.assertTrue(all(f["pose"] is None and f["hits"] is None for f in loaded[1:]))
        # Depth is camera-relative, so it survives lost tracking and still sizes spines; the 30 m map is not sane and goes.
        self.assertEqual([f["depth"] is not None for f in loaded[1:]], [True, False, True])
        vision = {"f2": {"s": [[400, 500, 600, 530, "DUNE", "", "u"]], "i": []}}
        book = measure(run, {f["frame_id"]: f for f in loaded}, vision)[0]["books"][0]
        self.assertAlmostEqual(book["spine_height_cm"], 20.0, delta=0.4)
        self.assertIsNone(book["world"])

    def test_items_without_positions_merge_by_name(self):
        run = Path(tempfile.mkdtemp())
        frames = {"f1": no_depth(frame("f1", 0)), "f2": no_depth(frame("f2", 1))}
        vision = {"f1": {"s": [], "i": [[100, 100, 900, 300, "electronics", "laptop", "", ""],
                                        [100, 400, 300, 600, "electronics", "power extension strip", "", ""]]},
                  "f2": {"s": [], "i": [[100, 100, 900, 300, "electronics", "laptop edge/side", "", ""]]}}
        items = measure(run, frames, vision)[1]["items"]
        self.assertEqual(sorted(i["description"] for i in items), ["laptop", "power extension strip"])


if __name__ == "__main__":
    unittest.main()


class HitDepthTest(unittest.TestCase):
    def test_hit_outside_the_box_gives_no_depth(self):
        from pipeline.geometry import depth_in_box
        f = no_depth(frame("f1", 0, hits=[{"u": 0.9, "v": 0.5, "p": [0, 0, -3.0]}]))  # a wall hit far from the spine
        self.assertIsNone(depth_in_box(f, [0, 0, 0.2 * f["w"], f["h"]]))
        f["hits"].append({"u": 0.1, "v": 0.5, "p": [0, 0, -0.6]})                     # a hit on the spine itself
        self.assertAlmostEqual(depth_in_box(f, [0, 0, 0.2 * f["w"], f["h"]]), 0.6)


class TextMergeTest(unittest.TestCase):
    def test_cut_short_readings_merge_across_frames_not_within_one(self):
        run = Path(tempfile.mkdtemp())
        frames = {"f1": no_depth(frame("f1", 0)), "f2": no_depth(frame("f2", 1))}
        vision = {"f1": {"s": [[400, 100, 600, 130, "Prism A Collection Of ISC Short Stories For Clas", "", "u"],
                               [400, 140, 600, 170, "ZERO TO ONE PETER THIEL", "", "u"],
                               [400, 180, 600, 210, "ZERO TO ONE PETER THIEL", "", "u"]], "i": []},   # two copies, one frame
                  "f2": {"s": [[400, 500, 600, 530, "Prism A Collection Of ISC Short Stories", "", "u"]], "i": []}}
        books = measure(run, frames, vision)[0]["books"]
        self.assertEqual(sorted(b["spine_text"] for b in books),
                         ["Prism A Collection Of ISC Short Stories For Clas", "ZERO TO ONE PETER THIEL", "ZERO TO ONE PETER THIEL"])


    def test_a_merged_book_takes_its_size_from_the_sighting_with_depth(self):
        run = Path(tempfile.mkdtemp())
        frames = {"f1": {**no_depth(frame("f1", 0)), "blur": 200, "pose": None}, "f2": frame("f2", 1)}  # sharpest frame lost tracking
        vision = {"f1": {"s": [[400, 100, 600, 130, "ZERO TO ONE PETER THIEL", "", "u"]], "i": []},
                  "f2": {"s": [[400, 500, 600, 530, "ZERO TO ONE", "", "u"]], "i": []}}
        (book,) = measure(run, frames, vision)[0]["books"]
        self.assertEqual(book["frame_ref"], "frames/f1.jpg")
        self.assertAlmostEqual(book["spine_height_cm"], 20, delta=1)


class SanityTest(unittest.TestCase):
    def test_impossible_spine_size_is_blanked_and_orientation_does_not_split_a_text_match(self):
        run = Path(tempfile.mkdtemp())
        frames = {"f1": frame("f1", 0, depth_m=4.0), "f2": no_depth(frame("f2", 1))}
        vision = {"f1": {"s": [[100, 100, 900, 600, "THE INTERNATIONAL BESTSELLER ZERO TO ONE", "", "u"]], "i": []},  # 4 m away: 320 cm tall
                  "f2": {"s": [[400, 500, 600, 530, "ZERO TO ONE", "", "f"]], "i": []}}   # read flat in another frame
        (book,) = measure(run, frames, vision)[0]["books"]
        self.assertIsNone(book["spine_height_cm"])
        self.assertEqual(book["dims_rejected"], "320 x 200 cm")
