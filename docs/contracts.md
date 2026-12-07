# contracts

The live half (server + browser) writes a run folder. The pipeline half reads it and writes the packet.
Neither half imports the other. If you change a field here, change both sides.

## run folder: `runs/<sweep_id>/`

Written by the live half during the sweep:

| file | what |
| --- | --- |
| `sweep.json` | `{id, captured_at (ISO8601 UTC), device (user agent), duration_s, country (ISO-2, e.g. "IN"), currency ("INR"), second_country ("US"), second_currency ("USD"), xr (bool: ARCore metric data present)}`. `duration_s` = sweep start to sweep end. |
| `frames/<frame_id>.jpg` | saved camera frames, about 2 per second, longest side ≥ 1280 px. `frame_id` = `f` + zero-padded ms since sweep start, e.g. `f0004500`. |
| `frames.jsonl` | one line per saved frame, see below |
| `events.jsonl` | live transcript and tool calls: `{t_s, kind: "user"\|"agent"\|"tool", text?, name?, args?}` |
| `corrections.jsonl` | voice corrections from the `record_correction` tool: `{t_s, frame_id, target, kind, value}`. `kind` is one of `exclude` (not mine / skip), `first_edition`, `signed`, `print` (art is a print), `original` (art is an original), `title` (user says the title), `note`. `target` is free text ("second shelf from top", "the portrait above the desk"). |
| `live_inventory.jsonl` | what the live agent logged during the sweep (`log_observation` tool), shown live in the UI. Preliminary only, never priced from. `{t_s, frame_id, kind: "book_run"\|"item"\|"capture_issue", text, count?}` |

`frames.jsonl` line:

```json
{
  "frame_id": "f0004500", "t_s": 4.5, "file": "frames/f0004500.jpg", "w": 1440, "h": 1080,
  "blur": 182.4, "glare": 0.012,
  "pose": {"p": [x, y, z], "q": [x, y, z, w]},
  "K": {"fx": 1100.2, "fy": 1100.2, "cx": 720.0, "cy": 540.0},
  "depth": {"w": 160, "h": 90, "m": [/* row-major metres, 0 = no data, stored at 2 decimals */]},
  "hits": [{"u": 0.5, "v": 0.5, "p": [x, y, z], "n": [nx, ny, nz]}]
}
```

- `blur` = variance of the Laplacian on a 320 px wide greyscale copy (higher = sharper). `glare` = fraction of pixels with luma ≥ 250.
- `pose`, `K`, `depth`, `hits` are `null` when the device has no ARCore. `pose` is the camera pose in the WebXR `local-floor` space (metres, y up, floor ≈ y 0). `K` is in pixels of the saved JPEG. `depth` is the ARCore depth map resized to the JPEG aspect. `hits` are hit-test results for a fixed 3x3 grid of rays (u, v in 0..1 of the image), world-space point and surface normal.
- Pixel (u·w, v·h) of the JPEG lines up with depth cell (u·depth.w, v·depth.h).

Written by the pipeline (`python -m pipeline.run runs/<sweep_id>`), one file per stage so each stage can be tested and re-run alone:

| stage | file | model / source |
| --- | --- | --- |
| select | `select.json` | code (sharpness, XR pose coverage) |
| spines | `spines.json` | vision LLM via Vercel AI Gateway (boxes + spine text, no titles invented) |
| measure | `measure.json` | code (ARCore depth → cm per px; fallback: reference object / catalog height) |
| identify | `identify.json` | Open Library + Google Books (free APIs), string match confidence in code |
| items | `items.json` | vision LLM via gateway + code for dims |
| price | `prices.json` | Perplexity web search through the AI Gateway (`country=<country>`), US listings + frankfurter.dev FX when the country has none. Every number from a fetched listing with its URL |
| room | `room.json` | code on ARCore points |
| packet | `claim_packet.json`, `report.html` | code only |
| all | `ledger.jsonl` | per stage `{stage, ms, usd, calls, searches, model}` |

## claim_packet.json

Exactly the brief's schema. Added fields are allowed, dropping is not. Added fields:

- `books[].spine_text` raw text read off the spine (kept even when unidentified)
- `books[].publisher`, `books[].dims_method` (`arcore_depth` / `reference_object` / `catalog`), `books[].orientation` (`upright` / `flat`)
- `books[].replacement_cost.condition_assumed` = `"new"`, `books[].used_value.converted`, `.original_amount`, `.original_currency`, `.fx_rate`, `.fx_source` on any converted price
- `books[].prices_second_country` for the 10-book locale check (same shape as the main price pair)
- `items[].material`, `items[].dims_method`
- `room.length_ft`..., `room.floor_area_sqft`, `room.wall_area_sqft`, `room.shelved_wall_area_sqft`, `room.shape_method`
- `sweep.second_country`, `sweep.second_currency`
- `totals.currency`, `review_queue[].severity`
- `meta.ledger` (cost + latency per stage), `meta.packet_ready_s` (seconds from sweep end to packet written)

Rules (enforced in code, tested):

1. Unknown means empty: `""`, `null` or `0` with the line in `review_queue`. Never a filled field without evidence.
2. `frame_ref` is always a `frames/<id>.jpg` path that exists in the run folder.
3. A price without `url` + `retrieved_at` is not a price. That line goes to `excluded_from_totals` and `review_queue`.
4. `status = needs_appraisal` → no amount, excluded from totals. Triggers: correction `signed`/`first_edition`/`original`, first published before 1950, art without a `print` correction, or any sourced price above `APPRAISAL_THRESHOLD_USD` (env, default 60, converted to the packet currency at the ECB rate).
5. Totals are summed in `pipeline/packet.py` from the lines. No model writes a number into `totals`.
6. A book is `identified` only if catalog match confidence ≥ `ID_MIN_CONF` (env, default 0.75). Otherwise `unidentified`, title/author empty, `spine_text` kept, dims still reported.

## shared vocab

- `items[].category`: one of `shelving, furniture, lighting, art, rug, electronics, appliance, decor, other`. The ground-truth `items.csv` uses the same words.
- shelf ids: `U<unit>-S<shelf>`. Units numbered in sweep order, shelves from the top, `position` counted from the left starting at 1. A flat stack is its own shelf slot; books in it count from the top.
- wall area is gross: perimeter × height, openings not subtracted.

## stage files (pipeline internals)

All ids are stable strings: books `b001`.., items `i001`... Every stage reads earlier files and writes only its own.

`measure.json` (geometry, owned by select/vision/measure):

```json
{"books": [{"id": "b001", "shelf": "U1-S2", "position": 3, "frame_ref": "frames/f0012000.jpg", "frames": ["f0012000", "f0012500"],
            "box_px": [x0, y0, x1, y1], "spine_text": "DUNE FRANK HERBERT", "publisher_text": "Hodder", "orientation": "upright", "legible": true,
            "spine_height_cm": 19.8, "spine_thickness_cm": 3.4, "dims_method": "arcore_depth", "world": [x, y, z]}],
 "shelf_run_m": 2.41,
 "units": [{"id": "U1", "width_m": 0.9, "height_m": 1.8}]}
```

`spine_height_cm` / `spine_thickness_cm` / `dims_method` are `null` when no metric scale was available (no ARCore). `box_px` is in `frame_ref` pixels.

`items.json` (geometry): `{"items": [{"id", "category", "description", "material", "brand_model", "frame_ref", "box_px", "dimensions_cm": {"w","h","d"} | null, "dims_method", "world"}]}`

`room.json` (geometry): the brief's `room` block plus the `_ft` / `_sqft` / `shape_method` additions, and `"notes": [..]` for anything the review queue should say.

`identify.json` (money side): `{"books": [{"id", "status": "identified"|"unidentified", "title", "author", "publisher", "edition", "isbn", "id_confidence", "first_publish_year", "catalog": {"source", "url"}, "catalog_dims_cm": {"h", "t"} | null, "spine_height_cm", "spine_thickness_cm", "dims_method"}]}`. Identify also back-fills dims for books that measure left null: px per cm from identified books in the same frame that have `catalog_dims_cm` (median), `dims_method = "reference_object"`.

`prices.json` (money side): `{"books": {"b001": {"replacement_cost": {..}, "used_value": {..}, "prices_second_country": {..}, "status_override": "needs_appraisal"|null, "appraisal_reason"}}, "items": {"i001": {"status", "replacement_cost": {..}}}, "fx": [..]}`
