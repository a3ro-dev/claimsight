"""Per-stage latency and cost, appended to runs/<id>/ledger.jsonl. The failure log reads this."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path


class Ledger:
    def __init__(self, run_dir: Path):
        self.path = Path(run_dir) / "ledger.jsonl"
        self.rows: list[dict] = []

    @contextmanager
    def stage(self, name: str):
        row = {"stage": name, "ms": 0, "usd": 0.0, "calls": 0, "searches": 0, "in_tokens": 0, "out_tokens": 0, "model": ""}
        start = time.perf_counter()
        try:
            yield row
        finally:
            row["ms"] = round((time.perf_counter() - start) * 1000)
            row["usd"] = round(row["usd"], 6)
            self.rows.append(row)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")

    def reuse(self, names: list[str]) -> None:
        """--from skips these stages; their cost still belongs to this packet, so take each one's latest logged row."""
        last = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    last[row["stage"]] = row
        self.rows += [{**last[n], "reused": True} for n in names if n in last]

    def summary(self) -> dict:
        return {
            "stages": self.rows,
            "total_ms": sum(r["ms"] for r in self.rows),
            "total_usd": round(sum(r["usd"] for r in self.rows), 6),
            "total_searches": sum(r["searches"] for r in self.rows),
            "unpriced_calls": sum(r.get("unpriced_calls", 0) for r in self.rows),  # calls the gateway did not report a cost for
        }
