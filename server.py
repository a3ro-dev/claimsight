"""Capture a ClaimSight sweep and bridge one browser socket to Gemini Live."""

import asyncio
import base64
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import cv2
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google.genai import types
import numpy as np
from pydantic import BaseModel, Field, FiniteFloat, model_validator

import live
from pipeline.packet import voice_summary


ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs"
RUNS.mkdir(exist_ok=True)
load_dotenv(ROOT / ".env")

app = FastAPI(title="ClaimSight")
app.mount("/web", StaticFiles(directory=ROOT / "web", check_dir=False))
app.mount("/runs", StaticFiles(directory=RUNS))
logger = logging.getLogger(__name__)
MAX_MESSAGE = 3 * 1024 * 1024
MAX_JPEG = 2 * 1024 * 1024


@app.get("/")
def index():
    return FileResponse(ROOT / "web" / "index.html")


class Selection(BaseModel):
    country: str = Field(default="IN", pattern=r"^[A-Z]{2}$")
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    second_country: str = Field(default="US", pattern=r"^[A-Z]{2}$")
    second_currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class Pose(BaseModel):
    p: tuple[FiniteFloat, FiniteFloat, FiniteFloat]
    q: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]


class Intrinsics(BaseModel):
    fx: FiniteFloat = Field(gt=0)
    fy: FiniteFloat = Field(gt=0)
    cx: FiniteFloat
    cy: FiniteFloat


class Depth(BaseModel):
    w: int = Field(gt=0, le=160)
    h: int = Field(gt=0, le=160)
    m: list[FiniteFloat] = Field(max_length=160 * 160)

    @model_validator(mode="after")
    def check_grid(self):
        if len(self.m) != self.w * self.h or any(value < 0 for value in self.m):
            raise ValueError("Invalid depth grid")
        self.m = [round(value, 2) for value in self.m]
        return self


class Hit(BaseModel):
    u: FiniteFloat = Field(ge=0, le=1)
    v: FiniteFloat = Field(ge=0, le=1)
    p: tuple[FiniteFloat, FiniteFloat, FiniteFloat]
    n: tuple[FiniteFloat, FiniteFloat, FiniteFloat]


class FrameMeta(BaseModel):
    blur: FiniteFloat = Field(ge=0)
    glare: FiniteFloat = Field(ge=0, le=1)
    pose: Pose | None = None
    K: Intrinsics | None = None
    depth: Depth | None = None
    hits: list[Hit] | None = Field(default=None, max_length=9)

    @model_validator(mode="after")
    def check_geometry(self):
        if (self.pose is None) != (self.K is None):
            raise ValueError("Camera pose and intrinsics must arrive together")
        if self.pose is None and (self.depth is not None or self.hits is not None):
            raise ValueError("Depth and hits require a camera pose")
        return self


class CaptureMonitor:
    def __init__(self):
        self.frames = deque()
        self.badge = "good"
        self.last_note = float("-inf")

    def check(self, t_s, blur, glare):
        self.frames.append((t_s, blur, glare))
        while self.frames[0][0] < t_s - 2.2:
            self.frames.popleft()
        badge = "good"
        if len(self.frames) >= 4 and t_s - self.frames[0][0] >= 1.5:
            # shortcut: fixed image-quality thresholds, calibrate on the measured demo sweep.
            if all(sharpness < 45 for _, sharpness, _ in self.frames):
                badge = "blurry"
            elif all(highlights > 0.12 for _, _, highlights in self.frames):
                badge = "glare"
        changed = badge != self.badge
        self.badge = badge
        note = None
        if badge != "good" and t_s - self.last_note >= 6:
            self.last_note = t_s
            guidance = "blurry, ask them to slow down" if badge == "blurry" else "glary, ask them to change angle"
            note = f"[capture monitor] Last two seconds {guidance}."
        return badge if changed else None, note


class Sweep:
    def __init__(self, selection, device):
        self.id = uuid4().hex
        self.path = RUNS / self.id
        (self.path / "frames").mkdir(parents=True)
        for name in ("frames", "events", "corrections", "live_inventory"):
            (self.path / f"{name}.jsonl").touch()
        self.started = time.monotonic()
        self.captured_at = datetime.now(timezone.utc).isoformat()
        self.selection = selection
        self.device = device
        self.xr = False
        self.ended = False
        self.frame_id = None
        self.frame_ms = -1

    def elapsed(self):
        return round(time.monotonic() - self.started, 3)

    def append(self, name, entry):
        with (self.path / f"{name}.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def event(self, kind, **entry):
        self.append("events", {"t_s": self.elapsed(), "kind": kind, **entry})

    def save_frame(self, jpeg, meta, width, height, captured_s):
        self.frame_ms = max(self.frame_ms + 1, round(captured_s * 1000))
        self.frame_id = f"f{self.frame_ms:07d}"
        file = f"frames/{self.frame_id}.jpg"
        (self.path / file).write_bytes(jpeg)
        self.append("frames", {
            "frame_id": self.frame_id, "t_s": self.frame_ms / 1000,
            "file": file, "w": width, "h": height, **meta.model_dump(mode="json"),
        })
        self.xr |= meta.pose is not None

    def finish(self):
        if self.ended:
            return False
        self.ended = True
        payload = {
            "id": self.id, "captured_at": self.captured_at, "device": self.device,
            "duration_s": self.elapsed(), **self.selection.model_dump(), "xr": self.xr,
            "sweep_ended_at": time.time(),
        }
        temporary = self.path / "sweep.json.tmp"
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path / "sweep.json")
        return True


def decode_media(encoded, max_size):
    if not isinstance(encoded, str):
        raise ValueError("Missing base64 media")
    media = base64.b64decode(encoded, validate=True)
    if not media or len(media) > max_size:
        raise ValueError("Invalid media size")
    return media


def inspect_jpeg(jpeg, preview):
    if not jpeg.startswith(b"\xff\xd8\xff"):
        raise ValueError("Camera frames must be JPEG images")
    try:
        image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    except cv2.error as error:
        raise ValueError("Unreadable JPEG frame") from error
    if image is None:
        raise ValueError("Unreadable JPEG frame")
    h, w = image.shape[:2]
    if not preview or max(w, h) <= 768:
        return w, h, jpeg
    scale = 768 / max(w, h)
    small = cv2.resize(image, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    success, encoded = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return w, h, encoded.tobytes() if success else None


def same_origin(socket):
    origin = urlsplit(socket.headers.get("origin", ""))
    scheme = "https" if socket.url.scheme == "wss" else "http"
    return (
        origin.scheme == scheme
        and origin.netloc.lower() == socket.headers.get("host", "").lower()
        and bool(origin.netloc)
        and not (origin.path or origin.query or origin.fragment or origin.username)
    )


async def run_pipeline(sweep, send, read_summary):
    try:
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pipeline.run", str(sweep.path.relative_to(ROOT).as_posix()),
            cwd=ROOT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
            **options,
        )
        async for line in process.stdout:
            try:
                progress = json.loads(line)
            except ValueError:
                continue
            if isinstance(progress, dict) and progress.get("stage") and progress.get("status"):
                await send({**progress, "type": "progress"})
        status = await process.wait()
        if status:
            logger.error("Claim pipeline %s exited with status %s", sweep.id, status)
            await send({"type": "error", "message": f"Packet build failed (exit {status}). The sweep was saved."})
            return
        packet = json.loads((sweep.path / "claim_packet.json").read_text(encoding="utf-8"))
        await send({
            "type": "packet", "json": f"/runs/{sweep.id}/claim_packet.json",
            "report": f"/runs/{sweep.id}/report.html",
        })
        await read_summary(voice_summary(packet))
    except Exception as error:
        logger.error("Could not finish packet handoff for %s (%s)", sweep.id, type(error).__name__)
        await send({"type": "error", "message": "Packet handoff failed. The sweep was saved."})


pipeline_tasks = set()


def start_pipeline(sweep, send, read_summary):
    task = asyncio.create_task(run_pipeline(sweep, send, read_summary))
    pipeline_tasks.add(task)
    task.add_done_callback(pipeline_tasks.discard)
    return task


@app.websocket("/ws/live")
async def live_socket(socket: WebSocket):
    try:
        if not same_origin(socket):
            raise ValueError("Origin mismatch")
        selection = Selection.model_validate(dict(socket.query_params))
    except ValueError:
        await socket.close(code=1008)
        return
    await socket.accept()
    send_lock = asyncio.Lock()
    connected = True
    sweep = None
    pending = {"user": "", "agent": ""}

    async def send(message):
        async with send_lock:
            await socket.send_json(message)

    async def notify(message):
        if connected:
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await send(message)

    async def finalize(speaker):
        text, pending[speaker] = pending[speaker].strip(), ""
        if text:
            sweep.event(speaker, text=text)
            await send({"type": "transcript", "speaker": speaker, "text": text, "final": True})

    async def bridge(session):
        nonlocal sweep
        sweep = Sweep(selection, socket.headers.get("user-agent", ""))
        monitor = CaptureMonitor()
        last_video = float("-inf")
        audio_started = False

        async def read_summary(summary):
            if connected:
                await live.send_text(session, f"[ClaimSight server] Read this summary to the policyholder, word for word, then stop: {summary}")

        async def end():
            if not sweep.finish():
                return
            pipeline = start_pipeline(sweep, notify, read_summary)
            await notify({"type": "sweep_ended", "id": sweep.id})
            if audio_started:
                await session.send_realtime_input(audio_stream_end=True)
            keepalive = asyncio.create_task(keep_alive(pipeline))
            pipeline_tasks.add(keepalive)
            keepalive.add_done_callback(pipeline_tasks.discard)

        async def keep_alive(pipeline):
            # The phone stops sending after End and Gemini Live closes a silent session within ~2 min, before a long build's summary.
            while not pipeline.done() and connected:
                await asyncio.sleep(15)
                with suppress(Exception):
                    await session.send_realtime_input(audio=types.Blob(data=bytes(3200), mime_type="audio/pcm;rate=16000"))

        async def tool(call):
            name = call.name
            args = dict(call.args or {})
            sweep.event("tool", name=name, args=args)
            result = {"ok": True}
            scheduling = types.FunctionResponseScheduling.SILENT
            mark = {"t_s": sweep.elapsed(), "frame_id": sweep.frame_id, "kind": args.get("kind")}
            if name == "end_sweep":
                await end()
                result["message"] = "Capture has ended. Wait for the server's packet summary."
                scheduling = types.FunctionResponseScheduling.WHEN_IDLE
            elif sweep.ended:
                result = {"error": "Capture has ended"}
            elif name == "log_observation" and mark["kind"] in live.OBSERVATIONS and isinstance(args.get("text"), str):
                mark["text"] = args["text"].strip()
                if type(args.get("count")) is int and args["count"] >= 0:
                    mark["count"] = args["count"]
                sweep.append("live_inventory", mark)
                await send({"type": "inventory", "entry": mark})
            elif name == "record_correction" and mark["kind"] in live.CORRECTIONS and isinstance(args.get("target"), str):
                mark.update(target=args["target"].strip(), value=args.get("value"))
                sweep.append("corrections", mark)
            else:
                result = {"error": "Invalid tool or arguments"}
            await session.send_tool_response(function_responses=[types.FunctionResponse(
                id=call.id, name=name, response=result, scheduling=scheduling
            )])

        async def receive_browser():
            nonlocal last_video, audio_started
            while True:
                raw = await socket.receive_text()
                if sweep.ended:
                    continue
                try:
                    if len(raw) > MAX_MESSAGE:
                        raise ValueError("Message exceeds 3 MiB")
                    message = json.loads(raw)
                    if not isinstance(message, dict):
                        raise ValueError("Expected a JSON object")
                    kind = message.get("type")
                    if kind == "frame":
                        captured_s = sweep.elapsed()
                        meta = FrameMeta.model_validate(message.get("meta"))
                        jpeg = decode_media(message.get("jpeg"), MAX_JPEG)
                        forward = time.monotonic() - last_video >= 1
                        w, h, preview = await asyncio.to_thread(inspect_jpeg, jpeg, forward)
                        if sweep.ended:
                            continue
                        sweep.save_frame(jpeg, meta, w, h, captured_s)
                        if forward and preview is not None:
                            last_video = time.monotonic()
                            await session.send_realtime_input(video=types.Blob(data=preview, mime_type="image/jpeg"))
                        quality, note = monitor.check(captured_s, meta.blur, meta.glare)
                        if quality:
                            await send({"type": "quality", "quality": quality})
                        if note and not sweep.ended:
                            await live.send_text(session, note)
                    elif kind == "audio":
                        pcm = decode_media(message.get("data"), 128000)
                        if len(pcm) % 2:
                            raise ValueError("Audio must be PCM16")
                        audio_started = True
                        await session.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
                    elif kind == "text":
                        text = message.get("text")
                        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
                            raise ValueError("Text must contain 1–8000 characters")
                        await finalize("user")
                        sweep.event("user", text=text.strip())
                        await live.send_text(session, text.strip())
                    elif kind == "end_sweep":
                        await end()
                    else:
                        raise ValueError("Unknown message type")
                except ValueError as error:
                    await send({"type": "error", "message": str(error).splitlines()[0][:200]})

        async def receive_gemini():
            while True:
                async for response in session.receive():
                    content = response.server_content
                    if content:
                        if content.interrupted:
                            await send({"type": "interrupted"})
                            await finalize("agent")
                        for speaker, chunk in (("user", content.input_transcription), ("agent", content.output_transcription)):
                            if not chunk or (speaker == "agent" and content.interrupted):
                                continue
                            if chunk.text:
                                if speaker == "agent":
                                    await finalize("user")
                                pending[speaker] += chunk.text
                                await send({"type": "transcript", "speaker": speaker, "text": pending[speaker], "final": False})
                            if chunk.finished:
                                await finalize(speaker)
                        if content.model_turn and not content.interrupted:
                            for part in content.model_turn.parts or []:
                                blob = part.inline_data
                                if blob and blob.data and (blob.mime_type or "").startswith("audio/pcm"):
                                    await finalize("user")
                                    await send({"type": "audio", "data": base64.b64encode(blob.data).decode("ascii")})
                        if content.turn_complete:
                            await finalize("user")
                            await finalize("agent")
                    if response.tool_call:
                        await finalize("user")
                        for call in response.tool_call.function_calls or []:
                            await tool(call)

        await live.send_text(session, "[ClaimSight server] The sweep is starting. Greet the policyholder now.")
        await send({"type": "ready", "id": sweep.id})
        workers = [asyncio.create_task(receive_browser()), asyncio.create_task(receive_gemini())]
        try:
            done, _ = await asyncio.wait(workers, timeout=20 * 60, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                await notify({"type": "error", "message": "The live connection reached its 20-minute limit."})
            for worker in done:
                worker.result()
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    try:
        async with live.connection(selection) as session:
            await bridge(session)
    except WebSocketDisconnect:
        pass
    except Exception as error:
        logger.error("Gemini Live connection failed (%s: %s)", type(error).__name__, str(error)[:300])
        await notify({"type": "error", "message": "Live connection failed. Check the server and Gemini Live access."})
    finally:
        connected = False
        if sweep is not None:
            for speaker, text in pending.items():
                if text.strip():
                    sweep.event(speaker, text=text.strip())
            if sweep.finish() and sweep.frame_id:  # dropped mid-sweep: still build the packet; no one is left to hear the summary
                start_pipeline(sweep, notify, lambda summary: asyncio.sleep(0))
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await socket.close()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), ws_max_size=MAX_MESSAGE)
