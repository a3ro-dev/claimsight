# run of show (one take, under 6 minutes)

the video has to be one unedited take with the agent's voice audible, the inventory filling in and the final packet, so the plan is three minutes of sweep, about two minutes of the pipeline running while the agent waits, then the report. the phone records its own screen, because that shows the ar view, the overlay and the inventory together.

## before you hit record

- ground truth is done first (the csvs in `eval/ground_truth/`), the brief says build it before tuning anything and you'll want it for the score table anyways
- laptop: `uvicorn server:app --host 0.0.0.0 --port 8000` running and `cloudflared tunnel --url http://localhost:8000` running, phone and laptop both on power
- phone: android screen recorder set to record "media and mic" sound so the agent's voice and yours both land in the file, do not disturb on, brightness up
- room: lights on, curtains half closed if a window throws glare on the shelves, nothing personal or anyone's face in view
- do one 30 second dry run on a single shelf to check ar starts, the mic works and the agent talks. keep it short because every price lookup costs about $0.013 on the gateway, and the dry run's results get cached so if it's the same shelf it's free the second time
- open the tunnel link once more right before recording so the permissions are already granted

## the take

`0:00` start the screen recording, show the start screen with india / INR and us / USD, tap start sweep, allow ar.

`0:02` before anything else, point the phone at the real floor (not a desk) and move it slowly side to side for about 5 seconds. arcore needs that to find the floor and start depth; in a test sweep it took 26 s to start depth and briefly took the desk for the floor, and frames from before that get no measured size.

`0:05` the agent greets you, confirms india and rupees and explains the sweep. answer it out loud ("yes india, rupees, let's start") so the video shows it's live.

`0:20` first bookcase, top shelf first. phone about 50-70 cm from the spines, held square to the shelf, one shelf every 6-8 seconds, left to right. the inventory starts filling on screen as the agent logs runs of books.

`0:45` on the second shelf pan fast on purpose for a second or two. the quality badge flips to blurry and the agent tells you to slow down. go back over that bit slowly. that's the "catches bad capture and recovers in the same pass" moment, so don't skip it.

`1:05` while the agent is mid-sentence, talk over it: "wait, skip the bottom shelf, those aren't mine". it should stop talking straight away (that's barge-in) and log the exclusion. pan past that shelf anyways so the frame is in the packet.

`1:20` second bookcase, same way. when a book you know is special is in the middle of the frame, say "that one in the middle is a first edition", keep the camera on it for a second.

`2:00` walls and the non-book stuff, the lamp, the furniture, any electronics, the rug. when the portrait or painting is on screen the agent should ask if it's an original or a print, answer it ("it's a print" or "it's an original").

`2:30` tilt up to the ceiling once in a corner and hold for two seconds (that's where the height comes from), then pan down across the floor and along the walls you haven't covered, walking the edge of the room.

`2:50` say "okay i'm done" (or tap end sweep). the screen shows the pipeline stages ticking through select, vision, measure, room, identify, price, packet.

`~5:00` the agent reads the summary out loud. let it finish, don't talk over it this time.

`~5:20` tap the report link, scroll slowly through totals, the room numbers, a few book rows with their source links, the second-country table and the review queue. stop recording before 6:00.

## if something goes wrong mid-take

if ar won't start at the beginning, stop, fix, start a fresh take, nothing is lost. if the packet is slow, keep recording and keep the phone on the progress screen, the brief says no cutting so a slow but honest packet is better than a stitched one. if the live connection drops, the frames are already saved, so end the take, run `python -m pipeline.run runs/<id>` and say that in the submission instead of recording again.

after the take: `python -m eval.score runs/<id>/claim_packet.json`, copy that table into the submission, and put that run's `meta.ledger` numbers into the cost table in `docs/failure_log.md`.
