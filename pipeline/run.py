"""python -m pipeline.run runs/<id> [--from <stage>]

Runs every stage in order; each writes its own file, so --from re-runs the tail without paying for earlier stages again.
Prints one JSON line per stage start/finish: the live server forwards them to the phone as progress.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv

from pipeline.corrections import apply_corrections
from pipeline.geometry import load_frames
from pipeline.identify import identify
from pipeline.ledger import Ledger
from pipeline.measure import measure
from pipeline.packet import build_packet, finish
from pipeline.price import price
from pipeline.report import write_report
from pipeline.room import room
from pipeline.select import select
from pipeline.vision import vision

STAGES = ["select", "vision", "measure", "room", "identify", "price", "packet"]


def say(**msg) -> None:
    print(json.dumps(msg), flush=True)


def read(run_dir: Path, name: str):
    return json.loads(Path(run_dir, name).read_text(encoding="utf-8"))


async def main(run_dir: Path, start: str) -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    ledger = Ledger(run_dir)
    first = STAGES.index(start)
    ledger.reuse(STAGES[:first])

    @contextmanager
    def stage(name):
        say(stage=name, status="start")
        with ledger.stage(name) as row:
            yield row
        say(stage=name, status="done", ms=row["ms"])

    frames = load_frames(run_dir)
    if not frames:
        raise SystemExit("no frames in this run")
    by_id = {f["frame_id"]: f for f in frames}
    sweep = read(run_dir, "sweep.json")
    run = lambda name: STAGES.index(name) >= first

    if run("select"):
        with stage("select"):
            chosen = select(run_dir)
    else:
        chosen = [by_id[i] for i in read(run_dir, "select.json")["frames"]]
    if run("vision"):
        with stage("vision") as row:
            seen = await vision(run_dir, chosen, row)
    else:
        seen = read(run_dir, "vision.json")
    if run("measure"):
        with stage("measure"):
            measured, items = measure(run_dir, by_id, seen)
    else:
        measured, items = read(run_dir, "measure.json"), read(run_dir, "items.json")
    if run("room"):
        with stage("room"):
            room(run_dir, frames, measured, items)

    corr = apply_corrections(run_dir, measured["books"], items["items"], by_id)
    for b in measured["books"]:  # what the policyholder said is extra evidence for the catalogue match, never a title by itself
        if b["id"] in corr["title_hints"]:
            b["spine_text"] = f"{b['spine_text']} {corr['title_hints'][b['id']]}".strip()
            b["legible"] = True
    kept = [b for b in measured["books"] if b["id"] not in corr["excluded_books"]]
    if run("identify"):
        with stage("identify") as row:
            ids = await identify(run_dir, {**measured, "books": kept}, row)
    else:
        ids = read(run_dir, "identify.json")
    if run("price"):
        with stage("price") as row:
            known = [b for b in ids["books"] if b["status"] == "identified"]
            await price(run_dir, sweep, known, [i for i in items["items"] if i["id"] not in corr["excluded_items"]],
                        corr["appraise"], corr["prints"], row)
    with stage("packet"):
        packet = build_packet(run_dir, corr)
    finish(run_dir, packet, ledger.summary())
    write_report(run_dir)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--from", dest="start", default="select", choices=STAGES)
    args = ap.parse_args()
    try:
        asyncio.run(main(args.run_dir, args.start))
    except Exception as error:  # one line for the server log; the stage files on disk show how far it got
        print(json.dumps({"stage": "pipeline", "status": "error", "error": f"{type(error).__name__}: {error}"}), flush=True)
        sys.exit(1)
