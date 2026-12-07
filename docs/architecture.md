# architecture

![1. the live sweep: phone, laptop server, gemini live](diagrams/sweep.png)
![2. the seven pipeline stages with live-run timings](diagrams/pipeline.png)
![3. how pixels become centimetres with arcore depth](diagrams/scale.png)
![4. where a price comes from](diagrams/price.png)

source for the drawings: [diagrams/pipeline.html](diagrams/pipeline.html). the same thing as text:

```
 phone (android chrome, webxr + arcore)                       laptop (fastapi, server.py)
 ─────────────────────────────────────                        ──────────────────────────
 mic pcm 16k  ───────────────────────── websocket ──────────▶  gemini-3.8-live  (voice, barge-in, 3 tools)
 speaker 24k  ◀─────────────────────────────────────────────    ▲ preview jpeg ≤ 1/s
 camera jpeg + pose + K + depth + 3x3 hits every 0.5 s  ─────▶  runs/<id>/frames/*.jpg + frames.jsonl
 live inventory, quality badge, progress  ◀──────────────────   capture monitor (blur / glare → poke the agent)
                                                                 tools → live_inventory / corrections / events .jsonl
                                       end sweep ─────────────▶  python -m pipeline.run runs/<id>

 pipeline (one file per stage, each re-runnable with --from)
 select ─▶ vision ─────────▶ measure ─────▶ room
 sharp,     gemini-3.8-flash   arcore depth    arcore points
 not dupes  boxes + spine      → cm, 3D dedupe  → walls, floor,
 (≤24)      letters + items    → shelf ids      ceiling height
                                   │
                                   ▼
                corrections ─▶ identify ────────────────▶ price ─────────────────────────▶ packet + report
                (by frame)     open library + code score   perplexity search via gateway       totals summed in code,
                               + jev yes/no veto           (country) + us fallback + ecb fx   review queue, html
                                                           + jev listing check
                                                                       │
                                        voice_summary(packet) ─────────┘──▶ read aloud by the live agent
```

so which model does what. gemini live is only the voice and the eyes during the sweep, it talks, logs what it sees, takes corrections and gets interrupted, and it's told never to say a price or a count. after the sweep `google/gemini-3.8-flash` (through the vercel ai gateway) reads each selected frame once and returns a box around every spine with the letters it can actually see, plus the non-book stuff with a category. it runs with minimal reasoning and a compact array format because the first version burned 13k output tokens on one dense shelf. `typesafe-ai/jev` (same gateway) never writes anything, it answers yes/no questions with a probability: is this open library record the same book as this spine, is this listing one normal copy of this book, is this listing the same kind of product as this lamp. a match needs both the code score from the spine words and jev to agree, so jev can only make the system more careful, which is what i want here.

metric scale comes from arcore through webxr. every saved frame carries the camera pose, the intrinsics (from the projection matrix), a 160-ish wide depth map and nine hit-test points with surface normals. a spine box that's `w` pixels wide at depth `d` metres is `w · d / fx` metres wide, with a cosine correction when the shelf isn't square to the camera, and the same depth back-projects each spine into world space so the same book seen in five frames merges into one (within half a spine thickness). shelves and bookcases come from where the books sit in 3D, not from the model. if a phone has no arcore the system falls back to books it identified in the same frame whose printed size open library knows (that's the reference object) and marks those dims as `reference_object`. if nothing has a size the dims stay empty. the model never estimates a size.

the room comes from the same points. wall points above furniture height get a minimum-area rectangle (percentile-trimmed so a window or doorway doesn't drag it), the ceiling height comes from surfaces facing down or from frames where you tilted up, and if the wall points fill less than 90% of their rectangle it's called non-rectangular and the floor becomes the convex hull, which overestimates an l-shaped room and says so. wall area is gross (perimeter × height), shelved wall area comes from the shelving units arcore measured.

prices only come from listings a web search actually returned in that request: the vercel gateway's perplexity search tool with the sweep's country filter (exa was tried first, it has no country option and returned us/uk shops for india). replacement cost is the median matching new offer (with its seller, link and timestamp), used value the median second-hand one. whichever is missing locally gets the us listing converted at the ecb rate from frankfurter.dev, with the original amount, rate and source kept. the gateway only returns a model's answer, not the raw results, so a model transcribes each listing's url, title and price text, and code keeps a row only if it has a link and a price in the sweep currency (then title match + jev as before). that transcription step is the weakest link in pricing and it's named as such. no listing means no price, and the line is excluded from the totals and queued. anything published before 1950, anything you said is signed or a first edition, art you didn't call a print, and anything priced over the threshold (60 usd by default, converted to the sweep currency at the ecb rate) goes to appraisal with no amount at all. changing the country is just a different search location and currency, the second-country table in the report is the same ten books run through the same code with `US`.
