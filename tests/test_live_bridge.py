import asyncio
import base64
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
from fastapi.testclient import TestClient
from google.genai import types
import numpy as np

import server


HEADERS = {"origin": "http://testserver", "user-agent": "ClaimSight test"}


class FakeLive:
    def __init__(self):
        self.video = []
        self.text = []
        self.responses = []
        self.incoming = asyncio.Queue()

    async def send_client_content(self, turns, turn_complete):
        text = turns.parts[0].text
        self.text.append(text)
        if text == "The portrait is a print":
            calls = [
                types.FunctionCall(id="observe", name="log_observation", args={"kind": "item", "text": "Portrait"}),
                types.FunctionCall(id="correct", name="record_correction", args={"kind": "print", "target": "portrait"}),
            ]
            await self.incoming.put(types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=calls)))
        if "word for word" in text:
            # Ensure the test can wait for the readback path to finish.
            content = types.LiveServerContent(output_transcription=types.Transcription(text="Readback", finished=True))
            await self.incoming.put(types.LiveServerMessage(server_content=content))

    async def send_realtime_input(self, **media):
        if "video" in media:
            self.video.append(media["video"].data)

    async def send_tool_response(self, function_responses):
        self.responses.extend(function_responses)
        if function_responses[0].id == "correct":
            content = types.LiveServerContent(output_transcription=types.Transcription(text="Recorded", finished=True))
            await self.incoming.put(types.LiveServerMessage(server_content=content))

    async def receive(self):
        yield await self.incoming.get()


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.temp)
        self.runs = self.root / "runs"
        self.fake = FakeLive()

        @asynccontextmanager
        async def connect(selection):
            yield self.fake

        self.enterContext(patch.multiple(server, ROOT=self.root, RUNS=self.runs))
        self.enterContext(patch.object(server.live, "connection", connect))
        self.spawned = []

        async def spawn(*args, **kwargs):  # a dropped socket now starts the pipeline; never run the real one here
            self.spawned.append(args)

            async def lines():
                return
                yield

            async def wait():
                return 1

            return SimpleNamespace(stdout=lines(), wait=wait)

        self.enterContext(patch.object(server.asyncio, "create_subprocess_exec", spawn))
        self.client = self.enterContext(TestClient(server.app))

    def open(self):
        return self.client.websocket_connect("/ws/live?country=GB&currency=GBP", headers=HEADERS)

    def frame(self, socket, **geometry):
        _, jpeg = cv2.imencode(".jpg", np.zeros((720, 1280, 3), np.uint8))
        socket.send_json({
            "type": "frame", "jpeg": base64.b64encode(jpeg).decode("ascii"),
            "meta": {"blur": 120, "glare": 0.01, **geometry},
        })
        return jpeg.tobytes()

    def read_lines(self, run, name):
        return [json.loads(line) for line in (run / f"{name}.jsonl").read_text().splitlines()]

    def test_frame_and_tool_records_match_contract(self):
        with self.open() as socket:
            run = self.runs / socket.receive_json()["id"]
            geometry = {
                "pose": {"p": [1, 2, 3], "q": [0, 0, 0, 1]},
                "K": {"fx": 900, "fy": 900, "cx": 640, "cy": 360},
                "depth": {"w": 2, "h": 1, "m": [0, 1.234]},
                "hits": [{"u": 0.5, "v": 0.5, "p": [1, 2, 3], "n": [0, 1, 0]}],
            }
            jpeg = self.frame(socket, **geometry)
            socket.send_json({"type": "text", "text": "The portrait is a print"})
            inventory = socket.receive_json()
            self.assertEqual(inventory["type"], "inventory")
            self.assertEqual(socket.receive_json()["text"], "Recorded")
            self.assertTrue(socket.receive_json()["final"])
        frame, = self.read_lines(run, "frames")
        self.assertRegex(frame["frame_id"], r"^f\d{7}$")
        self.assertEqual(int(frame["frame_id"][1:]), round(frame["t_s"] * 1000))
        self.assertEqual(frame["file"], f"frames/{frame['frame_id']}.jpg")
        self.assertEqual((run / frame["file"]).read_bytes(), jpeg)
        self.assertEqual((frame["w"], frame["h"], frame["blur"], frame["glare"]), (1280, 720, 120, 0.01))
        geometry["depth"]["m"][1] = 1.23
        self.assertEqual({key: frame[key] for key in geometry}, geometry)
        preview, = self.fake.video
        self.assertEqual(cv2.imdecode(np.frombuffer(preview, np.uint8), cv2.IMREAD_COLOR).shape[:2], (432, 768))
        recorded, = self.read_lines(run, "live_inventory")
        self.assertEqual(recorded, inventory["entry"])
        self.assertEqual((recorded["frame_id"], recorded["text"]), (frame["frame_id"], "Portrait"))
        correction, = self.read_lines(run, "corrections")
        self.assertEqual({k: v for k, v in correction.items() if k != "t_s"}, {
            "frame_id": frame["frame_id"], "kind": "print", "target": "portrait", "value": None,
        })
        events = self.read_lines(run, "events")
        self.assertEqual([(e["kind"], e.get("name")) for e in events], [
            ("user", None), ("tool", "log_observation"), ("tool", "record_correction"), ("agent", None),
        ])

    def test_dropped_socket_still_builds_the_packet(self):
        with self.open() as socket:
            run_id = socket.receive_json()["id"]
            self.frame(socket)
            for _ in range(100):  # let the server save the frame before the socket drops
                if self.read_lines(self.runs / run_id, "frames"):
                    break
                time.sleep(0.02)
        for _ in range(100):
            if self.spawned:
                break
            time.sleep(0.02)
        self.assertTrue((self.runs / run_id / "sweep.json").is_file())
        self.assertEqual(self.spawned, [(sys.executable, "-m", "pipeline.run", f"runs/{run_id}")])

    def test_end_writes_sweep_once_and_runs_pipeline_and_readback(self):
        command = []

        async def start(*args, **kwargs):
            command.append(args)
            path = self.root / args[-1]
            self.assertTrue((path / "sweep.json").is_file())
            (path / "claim_packet.json").write_text(json.dumps({
                "sweep": {"currency": "GBP"}, "totals": {
                    "book_count": 12, "books_replacement_cost": 70, "books_used_value": 20,
                },
            }))
            (path / "report.html").touch()

            async def lines():
                yield b'{"stage": "packet", "status": "done"}\n'

            async def wait():
                return 0

            return SimpleNamespace(stdout=lines(), wait=wait)

        with (
            patch.object(server.asyncio, "create_subprocess_exec", start),
            patch.object(server, "voice_summary", return_value="Replacement cost is 70 GBP."),
            self.open() as socket,
        ):
            run_id = socket.receive_json()["id"]
            self.frame(socket)
            socket.send_json({"type": "end_sweep"})
            socket.send_json({"type": "end_sweep"})
            self.assertEqual(socket.receive_json(), {"type": "sweep_ended", "id": run_id})
            self.assertEqual(socket.receive_json(), {"type": "progress", "stage": "packet", "status": "done"})
            self.assertEqual(socket.receive_json(), {
                "type": "packet", "json": f"/runs/{run_id}/claim_packet.json", "report": f"/runs/{run_id}/report.html",
            })
            self.assertEqual(socket.receive_json()["text"], "Readback")
            self.assertEqual(socket.receive_json()["final"], True)
        run = self.runs / run_id
        self.assertEqual(command, [(sys.executable, "-m", "pipeline.run", f"runs/{run_id}")])
        sweep = json.loads((run / "sweep.json").read_text())
        self.assertEqual(set(sweep), {
            "id", "captured_at", "device", "duration_s", "country", "currency", "second_country",
            "second_currency", "xr", "sweep_ended_at",
        })
        self.assertEqual((sweep["id"], sweep["device"], sweep["country"], sweep["currency"], sweep["xr"]),
                         (run_id, "ClaimSight test", "GB", "GBP", False))
        self.assertGreater(sweep["sweep_ended_at"], 0)
        frame, = self.read_lines(run, "frames")
        self.assertTrue(all(frame[k] is None for k in ("pose", "K", "depth", "hits")))
        self.assertIn("70 GBP", self.fake.text[-1])


class MonitorTests(unittest.TestCase):
    def test_requires_sustained_bad_frames_and_limits_notes(self):
        monitor = server.CaptureMonitor()
        updates = [monitor.check(i / 2, 25, 0) for i in range(17)]
        self.assertEqual([i for i, (_, note) in enumerate(updates) if note], [3, 15])
        self.assertEqual(updates[3][0], "blurry")
        self.assertEqual(monitor.check(8.5, 200, 0), ("good", None))
        for i in range(18, 32):
            badge, note = monitor.check(i / 2, 200, 0.2)
            if note:
                self.assertIn("glary", note)
                break
        else:
            self.fail("Expected a glare note after the cooldown")
