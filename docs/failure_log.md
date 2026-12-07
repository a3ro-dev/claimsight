# failure log

okay so being honest first, these numbers are from two test runs, not from the real room sweep yet. one is a cc-licensed photo of a bookshop shelf from wikimedia commons with about 150 spines on it (one frame, no arcore), the other is a headless run through the real server with gemini live talking and a crop of that same photo as the camera. once the demo sweep is recorded, `eval/score.py` fills in the real pass-bar table and the per-stage costs below get replaced with that run's ledger, which is in every packet under `meta.ledger`.

## 1. confident wrong titles

the first run on the bookshop shelf looked great on paper, 103 identified out of 120 spines with readable text, and then i actually read the list and at least six were confidently wrong. `MAN'S SEARCH FOR MEANING` came back as "man's search for *ultimate* meaning", `HOMO DEUS` as a sapiens + homo deus ebook collection, `ANNA KARENINA` as a record where open library has title and author swapped (title "leo tolstoy"), `THE PLAGUE` as thomas merton's study of the plague, `THE MASTER AND MARGARITA` as a graphic novel adaptation, and `STEVE JOBS` as "i, steve", which is a book of his quotes and not the isaacson one on the shelf. that's the worst kind of error in this brief because it's penalised harder than a blank.

root cause was mine. the confidence score measured how much of the spine text the catalogue record explained, not whether the record's title was actually on the spine, so a record with extra words ("ultimate") or with the author's name baked into the title ("albert camus' the plague") scored the same as the real book. open library search also loves ranking guides and adaptations high, and a spine with only a title on it ("emma", "at all costs") matches whatever comes first.

fix, in order: every word of the catalogue title now has to be on the spine, records that look like guides, summaries, collections or "<full name>'s <title>" adaptations get dropped, a title-only spine is accepted only when one work clearly owns that title (5+ editions and 3x the next one), and then `typesafe-ai/jev` gets asked "is candidate n the same book as this spine" for up to five candidates in one call, and a match needs both the code score and jev above 0.75. measured on the same shelf: all six of those now come back either right (isaacson's steve jobs, anna karenina by tolstoy, homo deus) or blank, and i couldn't find a wrong one in the 78 that are left. the cost is recall, which went from 103 down to 78 of 117 legible spines, so 67%, just under the 70% bar. most of the misses now are open library search not returning the book at all when the spine starts with the author's name (`YUVAL NOAH HARARI 21 Lessons for the 21st Century`), and the next fix i'd do is a second search with the author tokens moved to the author field.

## 2. vision cost and time

the first vision call on that one dense frame returned 13,673 output tokens, cost $0.052 and took 85 seconds. a real sweep keeps up to 40 frames, so that's roughly $0.60 a sweep and about seven minutes of vision alone, which breaks both the budget and the 5 minute packet bar. it was json objects with long key names for every spine plus thinking tokens the task doesn't need, which is kinda dumb in hindsight. i also paid for that call twice because i re-ran the pipeline from the start instead of from identify after a network error, so the money got wasted on top.

fix: the model now returns compact arrays (`[ymin, xmin, ymax, xmax, "text", "publisher", "u"]`), reasoning is set to minimal through the gateway, frames are capped at 24 with 10 calls in parallel, and `vision.json` stores the raw model output so a parser fix never has to re-pay for vision. same frame after the fix: 4,190 output tokens, $0.017, 31 seconds. while doing that i also caught the model filing items (the bookcase, the artwork) under the spine list, so they got counted as books and the items list came back empty, which the parser now checks by row shape.

## 3. no local new price for half the books

in the headless end-to-end run 15 books got identified but only 6 got an indian new price, 9 only had a used price from ebay us converted to rupees, and the totals came out with used value (₹8,702) bigger than replacement cost (₹3,740), which an adjuster would look at once and stop trusting. the cause is the source, not the filter: for a query like "ugly love colleen hoover book" serpapi's google shopping with `gl=in` returned ten unrelated books (lisa jewell, an astrophysics kids book, …), the filter correctly threw them all away, and there's only one query per book so nothing else got a chance. the us results had the opposite problem, signed and leather-bound collector copies mixed in with normal paperbacks.

what's done: signed, autographed, leather, collector and first edition listings are filtered out, jev checks every listing that survives ("is this one ordinary copy of this book"), and any line where used is above new goes to the review queue with both links. what's not done, and what i'd do with more time: a second query per book when the first returns no match (isbn, or "paperback"), plus a dedicated indian bookstore source so india isn't relying on google shopping alone.

## cost per sweep and latency per stage

measured so far (gateway prices come from the gateway's own `/v1/models` and jev's cost from the gateway's per-call `cost` field):

| stage | headless end-to-end run (2 frames, 20 books) | bookshop shelf (1 dense frame, ~150 spines) |
| --- | --- | --- |
| select | 8 ms | 7 ms |
| vision (gemini-3.8-flash) | 9.0 s | 31 s, $0.017 |
| measure + room | 13 ms | 0.3 s |
| identify (open library + jev) | 49.9 s | 37 s, $0.0014 for 83 jev calls |
| price (serpapi + jev) | 17.6 s, 38 searches | 8 s for 4 books |
| packet + report | 27 ms | 55 ms |
| sweep end → packet ready | 77 s | n/a |

gemini live runs on the free ai studio tier so it's $0 here. for a real three minute sweep with 24 selected frames i expect about $0.10-0.15 of vision, under a cent of jev, and about $0.012-0.014 per price lookup (measured) now that prices come from the gateway's perplexity search instead of serpapi (serpapi's free plan ran out during testing, which is why it moved). a book with no local used copy costs a second lookup for the us listing, so a 60-book room is roughly $1-2 of searches, and roughly 2-3 minutes from sweep end to packet. identify is the slow stage because open library takes a few seconds per call from here, which is fine for now.
