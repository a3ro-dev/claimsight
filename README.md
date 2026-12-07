<img src="assets/icon.svg" width="64" height="64" alt="">

# claimsight

so this is a live voice + camera agent for a home library contents claim. you walk the room once with your phone, the agent talks to you while you do it (slow down, step closer, that's glary, is that portrait a print or an original), the inventory fills in on the screen, and when you say you're done it builds a claim packet and reads you the summary. every book is read off its spine, measured, matched to a catalogue and priced from a real listing with a link and a date, and the room gets measured from the same sweep. if it doesn't know something it leaves it blank and puts it in the review queue, which is the whole point honestly, because a confident wrong title or a made-up price is worse than an empty field.

it's built on the cozmo reference (insurance claim live agent team), more on what i kept and threw away further down.

## running it (about 10 minutes)

you need python 3.12, [uv](https://docs.astral.sh/uv/), and two keys. one of them is free.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt   # mac/linux: .venv/bin/python
cp .env.example .env
```

then fill `.env`:

- `GOOGLE_API_KEY` from [ai studio](https://aistudio.google.com/apikey), free tier is enough, this runs gemini live
- `AI_GATEWAY_API_KEY` from vercel ai gateway, this pays for the vision calls, jev and the price searches. vision + jev is around $0.10-0.15 a sweep and each price lookup is about $0.013, so a full room is roughly $1. every response gets cached in `.cache/` so re-running a sweep costs nothing

start the server

```bash
.venv/Scripts/python.exe -m uvicorn server:app --host 0.0.0.0 --port 8000
```

on a laptop just open http://localhost:8000. that uses the normal webcam, which is fine for trying the agent, but there's no depth so books get scaled from catalogue sizes and the room stays empty (it says why in the review queue).

for the real thing you need an android phone with arcore (google play services for ar installed) and chrome, because the metric stuff comes from webxr and webxr wants https. easiest way is a cloudflare quick tunnel

```bash
winget install Cloudflare.cloudflared      # or brew install cloudflared
cloudflared tunnel --url http://localhost:8000
```

open the `https://….trycloudflare.com` link on the phone, pick the country (india / INR by default, second country us / USD), hit start sweep and allow camera, mic and ar. the tunnel works but it's kinda laggy. what i actually use is a self-signed cert on the lan, phone and laptop on the same wifi:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -keyout key.pem -out cert.pem -subj "/CN=<laptop lan ip>" -addext "subjectAltName=IP:<laptop lan ip>"
.venv/Scripts/python.exe -m uvicorn server:app --host 0.0.0.0 --port 8443 --ssl-keyfile key.pem --ssl-certfile cert.pem
```

then open `https://<laptop lan ip>:8443` on the phone and tap through the certificate warning once. plain http on the lan ip doesn't work, chrome blocks the camera and webxr there.

a sweep ends when you say you're done, tap end sweep, or after 3 minutes. the packet lands in `runs/<sweep id>/` as `claim_packet.json` and `report.html` with the saved frames next to them, and the page links both.

## re-running and scoring

every stage writes its own file, so you can re-run from any stage without paying for the earlier ones again

```bash
.venv/Scripts/python.exe -m pipeline.run runs/<sweep id>                 # everything
.venv/Scripts/python.exe -m pipeline.run runs/<sweep id> --from identify # skip vision, reuse vision.json
```

ground truth goes in the three csvs in `eval/ground_truth/` (every book on the shelves including unreadable ones, 20 with a ruler, 15 with a hand-checked price, the non-book items, and the tape-measured room). shelves are `U1-S1` style, bookcases numbered in the order you sweep them, shelves from the top, positions from the left. then

```bash
.venv/Scripts/python.exe -m eval.score runs/<sweep id>/claim_packet.json
```

prints the table against every pass bar and writes `results.md` next to the packet.

tests (15, all offline, everything external is mocked)

```bash
.venv/Scripts/python.exe -m unittest discover -s tests -p "test_*.py"
```

## what talks to what

the one-page version with the diagram is [docs/architecture.md](docs/architecture.md). short version:

- `gemini-3.8-live` is the voice. it sees about one frame a second, talks, gets interrupted (barge-in), and calls three tools: log what it sees, record a correction, end the sweep. it never says a price or a count, it only reads the summary the code builds at the end
- `google/gemini-3.8-flash` through the vercel gateway reads each selected frame after the sweep: a box around every spine plus the letters printed on it, and the non-book items. it's told to copy only letters it can see
- arcore gives the metric scale: depth at the spine × the camera focal length = cm per pixel. same depth and hit-test points give the room
- open library turns spine text into a work, and the match confidence is computed in code from the words on the spine
- `typesafe-ai/jev` through the same gateway is a second opinion. it only answers yes/no with a probability (is this catalogue record the same book, is this listing one normal copy of it), so it can veto stuff but it can't make up a title or a price
- prices come from the gateway's perplexity web search, filtered to the sweep's country: new listings give replacement cost, second-hand ones give used value. if the country has none, the us listing gets converted at the ecb rate (frankfurter.dev) and labelled converted. one honest caveat, the gateway doesn't hand back raw search results, so a model copies the listings (url, title, price text) out of them, and code only keeps rows with a link and a price in the sweep currency. it's from retrieved pages, not memory, but i'd re-read each price off the page itself with more time
- totals are summed in `pipeline/packet.py` from the lines, no model touches them

## the reference, what i kept and what i threw away

i ran it first. its tests passed (55) but the live socket 404'd, because google-genai 3.7 defaults to api `v1` and live only exists on `v1beta`, so i pinned `api_version="v1beta"` in the reference copy and after that a typed turn went through with tool calls and audio. same pin is in `live.py`.

kept: the single browser websocket bridged to gemini live, input + output transcription, non-blocking tool calls, the `interrupted` event that flushes queued audio (that's the barge-in), 16 khz pcm mic in and 24 khz playback out.

changed: the intake conversation became a guided sweep. the browser captures webxr frames with pose, intrinsics, a depth map and a 3x3 grid of hit-tests, saves full-size jpegs and only sends gemini a small preview once a second. the tools write to the run folder (inventory, corrections, events) instead of a notebook, a capture monitor in the server pokes the agent when the last couple of seconds were blurry or glary, and ending the sweep starts the pipeline as a subprocess and feeds its summary back into the same live session.

threw away: policy lookup and the mock policy directory, the adk claim graph, sketches, the avatar, session management. none of it is scored and it would have been a lot of code to carry.

## tools i used

claude code (opus 5.5) did the contract, the pipeline and the integration, codex (gpt-6.2-sol) wrote the live server and the browser capture. i tried sonnet 5.5 and deepseek as extra helpers too but they kept dying (context and free quota), so that didn't really work out. ![the seven pipeline stages](docs/diagrams/pipeline.png)

everything else is in the docs: [architecture](docs/architecture.md), [failure log](docs/failure_log.md), [run of show for the demo](docs/run_of_show.md), [contracts between the stages](docs/contracts.md).

the real runs are in [runs/demo](runs/demo), my 5 books on a desk: `live/` is a 73 s sweep on my phone through the app (arcore on, gemini live talking), `video_replay/` is a 13 s phone clip (`source_video.mp4`) pushed through the same server. each has `claim_packet.json`, `report.html`, the frames and `results.md` (scores against `eval/ground_truth/`). what went wrong is in the failure log.
