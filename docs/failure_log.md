# failure log

okay so being honest first. i don't own a bookshelf, so the real runs are my 5 books on a desk in prayagraj. `runs/demo/live` is the real thing: a 73 second sweep on my phone through the app, arcore on, gemini live talking, real prices. `runs/demo/video_replay` is a 13 second phone video of the same books pushed frame by frame through the same server (no arcore). sections 1-3 are from earlier test runs on a cc-licensed bookshop photo from wikimedia commons, 4-7 are from the real runs. scores come from `eval/score.py` against `eval/ground_truth/` and sit next to each packet as `results.md`.

## 1. confident wrong titles

the first run on the bookshop shelf looked great on paper, 103 identified out of 120 spines with readable text, and then i actually read the list and at least six were confidently wrong. `MAN'S SEARCH FOR MEANING` came back as "man's search for *ultimate* meaning", `HOMO DEUS` as a sapiens + homo deus ebook collection, `ANNA KARENINA` as a record where open library has title and author swapped (title "leo tolstoy"), `THE PLAGUE` as thomas merton's study of the plague, `THE MASTER AND MARGARITA` as a graphic novel adaptation, and `STEVE JOBS` as "i, steve", which is a book of his quotes and not the isaacson one on the shelf. that's the worst kind of error in this brief because it's penalised harder than a blank.

root cause was mine. the confidence score measured how much of the spine text the catalogue record explained, not whether the record's title was actually on the spine, so a record with extra words ("ultimate") or with the author's name baked into the title ("albert camus' the plague") scored the same as the real book. open library search also loves ranking guides and adaptations high, and a spine with only a title on it ("emma", "at all costs") matches whatever comes first.

fix, in order: every word of the catalogue title now has to be on the spine, records that look like guides, summaries, collections or "<full name>'s <title>" adaptations get dropped, a title-only spine is accepted only when one work clearly owns that title (5+ editions and 3x the next one), and then `typesafe-ai/jev` gets asked "is candidate n the same book as this spine" for up to five candidates in one call, and a match needs both the code score and jev above 0.75. measured on the same shelf: all six of those now come back either right (isaacson's steve jobs, anna karenina by tolstoy, homo deus) or blank, and i couldn't find a wrong one in the 78 that are left. the cost is recall, which went from 103 down to 78 of 117 legible spines, so 67%, just under the 70% bar. most of the misses now are open library search not returning the book at all when the spine starts with the author's name (`YUVAL NOAH HARARI 21 Lessons for the 21st Century`), and the next fix i'd do is a second search with the author tokens moved to the author field.

## 2. vision cost and time

the first vision call on that one dense frame returned 13,673 output tokens, cost $0.052 and took 85 seconds. a real sweep keeps up to 40 frames, so that's roughly $0.60 a sweep and about seven minutes of vision alone, which breaks both the budget and the 5 minute packet bar. it was json objects with long key names for every spine plus thinking tokens the task doesn't need, which is kinda dumb in hindsight. i also paid for that call twice because i re-ran the pipeline from the start instead of from identify after a network error, so the money got wasted on top.

fix: the model now returns compact arrays (`[ymin, xmin, ymax, xmax, "text", "publisher", "u"]`), reasoning is set to minimal through the gateway, frames are capped at 24 with 10 calls in parallel, and `vision.json` stores the raw model output so a parser fix never has to re-pay for vision. same frame after the fix: 4,190 output tokens, $0.017, 31 seconds. while doing that i also caught the model filing items (the bookcase, the artwork) under the spine list, so they got counted as books and the items list came back empty, which the parser now checks by row shape.

## 3. no local new price for half the books

(this was the serpapi version, prices now come from the gateway's perplexity search with a country filter, see the cost section.) in the headless end-to-end run 15 books got identified but only 6 got an indian new price, 9 only had a used price from ebay us converted to rupees, and the totals came out with used value (₹8,702) bigger than replacement cost (₹3,740), which an adjuster would look at once and stop trusting. the cause is the source, not the filter: for a query like "ugly love colleen hoover book" serpapi's google shopping with `gl=in` returned ten unrelated books (lisa jewell, an astrophysics kids book, …), the filter correctly threw them all away, and there's only one query per book so nothing else got a chance. the us results had the opposite problem, signed and leather-bound collector copies mixed in with normal paperbacks.

what's done: signed, autographed, leather, collector and first edition listings are filtered out, jev checks every listing that survives ("is this one ordinary copy of this book"), and any line where used is above new goes to the review queue with both links. what's not done, and what i'd do with more time: a second query per book when the first returns no match (isbn, or "paperback"), plus a dedicated indian bookstore source so india isn't relying on google shopping alone.

## 4. 5 books counted as 10-11

the real run counted 11 books (first run) and 10 (second run) for 5 on the desk, so the count bar fails by 100%+. without arcore there are no world positions, so the only way to know two crops are the same book is the spine text, and the vision model reads the same spine differently in different frames (`UNDERSTANDING ISC MATHEMATICS CLASS XII Volume` vs `UNDERSTANDING SC MATHEMATICS ... (In Two Volumes) Volu`, `INTRODUCTION TO ALGORITHMS CORMEN ...` vs `LEISERSON RIVEST STEIN INTRODUCTION TO ALGORITHMS THIRD EDIT`). the merge only joins readings when one contains the other, so word order and a dropped letter split one book into two, and 3 blank crops (spines too blurry to read) each became a book too. even introduction to algorithms got identified twice with the same isbn. the fix i'd do: merge identified books that resolve to the same catalogue record when there are no positions, and drop textless spine crops unless depth says they're there. with arcore on (the phone path) positions do this job, which this video couldn't show.

## 5. indian school books aren't in the catalogue

title id came out 40% (2/5), introduction to algorithms and zero to one. the other three are understanding isc mathematics vol i and ii (m l aggarwal) and total english isc class xii, indian board textbooks that open library just doesn't have, so they stay blank with the spine text in the review queue, which is the right answer (no confident wrong title, 0%) but still a miss. a second catalogue (google books, or the publisher sites) would fix most of it.

## 6. the live session died while the packet was building

first real run: gemini live closed the session (`1008 session closed due to client inactivity`) at 136 s, during the price stage, so the packet got built but nobody read it out. the phone stops sending audio after end, and identify (65 s) + price (64 s) is longer than live will wait in silence. fixed by sending 100 ms of silent audio every 15 s while the pipeline runs, then re-tested with the pipeline held for an extra 150 s: the session stayed up and the summary got read out 245 s in. also caught the summary saying "on about 0.0 metres of shelf" when nothing was measured, now it skips that part.

## 7. the live run: arcore lost the room right when the books were on screen

the live sweep worked end to end: voice, the agent logging the books, end, packet in 108 s, summary read out loud at 212 s ($0.33, all of it price search). the hit-test fix works on the device too (93 hit points, depth on 116 of 140 frames). but between 12 s and 30 s, which is exactly when the books were in view, arcore lost tracking: the pose says the phone moved 6 m and sat at 2-2.8 m height while i was sitting at a desk, and the depth maps read 20-30 m for a desk half a metre away. the tracking check correctly threw those frames' pose and depth away, so 0 books got a size, and 20 crops became 20 "books" for 5 (the stack on a desk, some blank crops of book edges and a notebook).

the bug that was mine: books seen again later in good frames (48-66 s, depth 1-2 m) still had no size, because the merge kept the sharpest reading and only took text from the others. fixed so a merged book takes its size from a sighting with depth; re-run from measure, 5 of the 10 readable crops got sizes. the sizes are still wrong though, 37-46 cm long and 8-14 cm thick for books that are about 24 x 3-5 cm, so roughly 1.7-2x too big. my guess is the box depth median picks up the desk behind the flat stack, not checked yet. the one hand measurement i have: all 5 books stacked are 10 inches (25.4 cm) tall, and the 5 thicknesses the system measured add up to 56.6 cm, so 2.2x too big. i couldn't tape-measure the room, so floor and wall area have no ground truth. `claim_packet_as_built_live.json` is the packet exactly as it came out live, `claim_packet.json` is the re-run with that fix (its "time to packet" reads 289 s because it counts to the re-run, the live one was 108 s). the room came out 6.95 x 2.67 m from points spread by the lost tracking, so i wouldn't trust it.

## pass bars on the live run

| measure | result | pass bar | pass |
| --- | --- | --- | --- |
| book count | 20 vs 5 true | within 5% | FAIL |
| title id correct | 40% (2/5: introduction to algorithms, zero to one) | >= 70% | FAIL |
| title id confidently wrong | 0% | <= 3% | PASS |
| spine dimensions | 5 sized, summed thickness 56.6 cm vs 25.4 cm stack measured by hand (2.2x) | <= 15% | FAIL |
| book prices | not hand-checked | <= 25% | FAIL |
| non-book items | 100% (8/8) | >= 80% | PASS |
| floor / wall area | 14.8 m² floor from drifted tracking, no ground truth | 10% / 15% | FAIL |
| time to packet | 108 s | < 300 s | PASS |

## pass bars on the video replay

| measure | result | pass bar | pass |
| --- | --- | --- | --- |
| book count | 11 vs 5 true (120% off) | within 5% | FAIL |
| title id correct | 40% (2/5 legible) | >= 70% | FAIL |
| title id confidently wrong | 0% | <= 3% | PASS |
| spine dimensions | n/a, no arcore in a plain video | <= 15% | FAIL |
| book prices | not hand-checked (5 books, 2 priced) | <= 25% | FAIL |
| non-book items | 100% (8/8) | >= 80% | PASS |
| floor / wall area | n/a, no arcore | 10% / 15% | FAIL |
| time to packet | 136 s | < 300 s | PASS |

also in that run: introduction to algorithms got a "used" price of ₹1,414.88 from an old amazon.com page (tagged as india by the search), above the ₹1,363 new flipkart price. it's in the review queue as used > new with both links, but the source should have been rejected as not indian.

## cost per sweep and latency per stage

measured so far (gateway prices come from the gateway's own `/v1/models` and jev's cost from the gateway's per-call `cost` field):

| stage | real 5-book run (40 frames, 11 books, 14 items) | headless end-to-end run (2 frames, 20 books) | bookshop shelf (1 dense frame, ~150 spines) |
| --- | --- | --- | --- |
| select | 9 ms | 8 ms | 7 ms |
| vision (gemini-3.8-flash) | 7.3 s, $0.017 | 9.0 s | 31 s, $0.017 |
| measure + room | 6 ms | 13 ms | 0.3 s |
| identify (open library + jev) | 64.7 s, $0.0001 | 49.9 s | 37 s, $0.0014 for 83 jev calls |
| price (web search + jev) | 63.8 s, 23 searches, $0.31 | 17.6 s, 38 searches | 8 s for 4 books |
| packet + report | 72 ms | 27 ms | 55 ms |
| sweep end → packet ready | 136 s, $0.33 total | 77 s | n/a |

gemini live runs on the free ai studio tier so it's $0 here. for a real three minute sweep with 24 selected frames i expect about $0.10-0.15 of vision, under a cent of jev, and about $0.012-0.014 per price lookup (measured) now that prices come from the gateway's perplexity search instead of serpapi (serpapi's free plan ran out during testing, which is why it moved). a book with no local used copy costs a second lookup for the us listing, so a 60-book room is roughly $1-2 of searches, and roughly 2-3 minutes from sweep end to packet. identify is the slow stage because open library takes a few seconds per call from here, which is fine for now.
