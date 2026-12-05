import csv
import tempfile
import unittest
from pathlib import Path

from eval.score import same_title, score


def write(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


class ScoreTest(unittest.TestCase):
    def test_pass_bars(self):
        gt = Path(tempfile.mkdtemp())
        write(gt / "books.csv", ["shelf", "position", "legible", "title", "author", "height_cm", "thickness_cm", "price_new", "price_new_url", "price_used", "price_used_url"], [
            ["U1-S1", 1, "y", "Dune", "Herbert", 20, 4, 500, "", "", ""],
            ["U1-S1", 2, "y", "Emma", "Austen", 18, 2, "", "", "", ""],
            ["U1-S1", 3, "n", "", "", 22, 3, "", "", "", ""],
        ])
        write(gt / "items.csv", ["name", "category"], [["lamp", "lighting"], ["rug", "rug"]])
        write(gt / "room.csv", ["key", "value"], [["length_m", 4], ["width_m", 3], ["height_m", 2.5]])
        packet = {
            "books": [
                {"status": "identified", "title": "Dune: Deluxe Edition", "shelf": "U1-S1", "position": 1, "spine_height_cm": 21, "spine_thickness_cm": 4, "replacement_cost": {"amount": 450}},
                {"status": "identified", "title": "Middlemarch", "shelf": "U1-S1", "position": 2, "spine_height_cm": 17, "spine_thickness_cm": 2.2},
                {"status": "unidentified", "title": "", "shelf": "U1-S1", "position": 3, "spine_height_cm": 22, "spine_thickness_cm": 3},
            ],
            "items": [{"category": "Lighting"}],
            "room": {"floor_area_m2": 12.5, "wall_area_m2": 33},
            "totals": {"book_count": 3},
            "meta": {"packet_ready_s": 120},
        }
        r = {row["measure"]: row["pass"] for row in score(packet, gt)}
        self.assertTrue(r["Book count"])
        self.assertFalse(r["Title ID correct"])           # 1 of 2 legible right = 50%
        self.assertFalse(r["Title ID confidently wrong"])  # Middlemarch is not on the shelf
        self.assertTrue(r["Spine dimensions"])            # matched by title and by shelf+position
        self.assertTrue(r["Book prices"])                 # 10% off
        self.assertFalse(r["Non-book items"])             # 1 of 2
        self.assertTrue(r["Floor area"])                  # 12.5 vs 12
        self.assertTrue(r["Wall area"])                   # 33 vs 35
        self.assertTrue(r["Time to packet"])

    def test_same_title(self):
        self.assertTrue(same_title("The Hobbit", "hobbit"))
        self.assertFalse(same_title("Emma", "Middlemarch"))
        self.assertFalse(same_title("", ""))


if __name__ == "__main__":
    unittest.main()
