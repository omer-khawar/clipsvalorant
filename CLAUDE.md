# Working in this repository

Notes for Claude. Everything here is either a fact about the environment that cannot be
read off the code, or a trap that has already cost a day once. The architecture itself
is in [PLAN.md](PLAN.md), the reasoning and the measurements are in
[README.md](README.md), the deployment is in [deploy/ORACLE.md](deploy/ORACLE.md), and
what is known to be unfinished is in [OPEN.md](OPEN.md) — read that before deciding
something is settled.

## Running things

Windows. The interpreter is in the project venv and `python` on PATH is a different one
that has no dependencies installed:

```bash
.venv/Scripts/python.exe -m pytest -q
```

The whole suite runs in about 25 seconds and needs no network. Run it before every
commit; it is fast enough that there is no excuse not to.

Python 3.11+. Runtime dependencies are `httpx`, `pydantic` and `typer`; Layer 5 adds
`rapidocr-onnxruntime`, `pillow` and `numpy`, plus `yt-dlp` and `ffmpeg` on PATH.

## Deploying

**Fly is the target.** `fly.toml` is checked in, so a deploy is:

```bash
fly deploy
```

One Machine, `shared-cpu-1x` with 1 GB, and a volume `clipsvalorant_data` mounted at
`/data` so SQLite sits on a real disk.

**A Machine was stopped 300 seconds after every start, and that was the trial's
cap.** `8911330c421e68` was started at 12:35:30 and stopped by flyd at 12:40:30 on
2026-11-23, five minutes to the second, `exit_code=0 requested_stop=true`, with
`min_machines_running = 1` set and an external `/healthz` answering 200 throughout. A
stopwatch that lands within a second of 300 five times running is not Fly Proxy's idle
sweep, which stops a Machine whose load is 0 whenever it next looks; Fly's own log line
at the time read "Trial machine stopping. To run for longer than 5m0s, add a credit
card", so a card lifted it. OPEN.md sections 8 and 10 are the measurements.

**That regime no longer exists, and nothing here has been re-measured against what
replaced it.** Read 2026-12-03: the page that was *Fly.io Free Trial* is now *Fly.io
Free Plan*, it says the plan "doesn't expire", and neither it nor the autostop/autostart
page mentions trial Machines or a five-minute stop at all. The plan is $1 of credit
without a card, expiring after seven days, or $5 of usage a month once a card is on
file, with at most three Machines and volumes up to 5 GB - and the pricing page says
every organization bar a linked one requires a card on file. So 300 seconds is a fact
about the host this was measured on and may not be a fact about Fly today, which only a
deploy would settle and this account cannot do. `CLIPS_UPTIME_LIMIT_S = "300"` is what
tells the app rather than leaving it to infer a deadline nothing announces, and
`scan_in_flight`, `resolve_attempts` and `resolve_finished` carry a scan across whatever
stops it.

**The target is not reachable from this account today.** OPEN.md section 10 records
that the Fly trial ended on 2026-11-28: `flyctl status`, `flyctl apps list` and any
deploy answer "trial has ended, please add a credit card", and `clipsvalorant.fly.dev`
stopped answering. So Fly is where this is meant to run and Oracle is what is actually
serving until a card goes on the account - which is a bill rather than a config change,
and sits against the free-tier-only rule this project is built under. Nothing below is
withdrawn; it is what `shared-cpu-1x` did when it could be measured.

**Oracle Always Free is the fallback**, and [deploy/ORACLE.md](deploy/ORACLE.md) is
its runbook. It buys the one thing Fly will not sell, a process nothing stops, and
pays about seven times the frame cost for it: 13.2s on the micro shape against 1.82s
on the Machine. It is where a scan can finish slowly, not where one finishes fast.
`/opt/clipsvalorant` there is a real git checkout, so a deploy is:

```bash
ssh ubuntu@<the box> 'cd /opt/clipsvalorant && git pull && sudo systemctl restart clipsvalorant'
```

**True of either host.** About 40 seconds for a Python change, because the
Dockerfile installs dependencies before it copies source. Touching `pyproject.toml` reinstalls onnxruntime and opencv and
costs five minutes. The site answers 502 for a few seconds during a restart while the
app imports onnxruntime; it clears itself. A restart drops the *queue*, which is in
memory, but no longer drops the scan that was running: `scan_in_flight` in the shared
database is written when a scan starts and deleted when it ends, so a row left behind
is picked up on the next boot under the same ticket. A deploy mid-scan therefore
resumes that scan rather than losing it — which also means a deploy will not stop a
scan you wanted stopped.

Secrets are not in the repository: on Fly the Riot ID, the API keys and the page
password arrive through `fly secrets set`, and on the Oracle box they live in
`deploy/.env`. `data/` and
`*.db` are gitignored and hold real Riot IDs; keep them out of commits and out of
anything that leaves the machine.

## The traps

**ffmpeg 5.1 cannot input-seek into a lone fMP4 fragment.** Debian bookworm ships 5.1,
and `vod.py` is written for it. In `_frame_from_segment` the `-ss` goes *after* `-i`, not
before. Before `-i` it returns zero bytes with `Invalid NAL unit size`, and there is a
test asserting the argument order. The first version of that fix was verified with
offsets that all happened to land on segment boundaries, where the remainder is 0.0 and
the bug cannot appear — if you are checking seek behaviour, use offsets that are not
multiples of the segment length.

**Never downscale frames before OCR.** It looks like free speed and the box counts
barely move, but strings corrupt silently: `imjustawawffle` came back as
`imjustawawfle`. A mangled name fails `names_present` and reads as a streamer who was
not there.

**HenrikDev's stored-matches is an accumulating subset**, not a mirror of Riot's
history, and it pages at 100. Never assume one call is the whole window; `_list_window`
exists for this and `IngestReport.complete` reports whether it got to the bottom.

**Scans default to `mode="competitive"`**, which on a real account hides about a third
of a fortnight. If something is missing, check the queue before suspecting the matcher.

**Rate limits.** HenrikDev Basic is 30 points a minute; Twitch's app token is a bucket
of roughly 800 points a minute. Both clients watch the response headers and sleep rather
than fail, so "HenrikDev allows 30 calls a minute and this scan has used them" in the
log is the client working, not an error. Deeper windows make it more likely because
candidate lookup runs eight threads wide.

The HenrikDev window belongs to the *key*, not to the client object, and a scan builds
three clients out of one key. `henrik.budget_for` is the shared state they all pace
against; it holds an absolute deadline rather than the header's countdown, because a
reset read before a minute of OCR has a minute less left to wait. Measured costs on a
Basic key (2026-11-21): account 1 point, stored-matches 1-2, a match detail ~1.6 cold
and 1 warm, and `/v4/matches` **1 point for ten whole matches**. That last one is why
`_bulk_head` exists. It reaches only the ten most recent and ignores `page`, so it
supplements the listing walk rather than replacing it.

**False negatives are silent, and the three measurements have now been taken.** A
streamer wrongly rejected looks exactly like a match where nobody was streaming, so this
was measured rather than argued: 0.41% of 9,724 stored rejections were judgements at
all, 884 frames across six broadcasts found no missed streamer, and the base rate says
three per cent of the people you play with have a surviving broadcast of the match. Read
*Reading the rejections by hand* in the README before touching a verdict rule. A
demotion to "likely" still shows on the page; a rejection shows nothing.

**`looks_like_valorant` misses real Valorant screens.** `VALORANT_UI_WORDS` is
gameplay-HUD vocabulary, and a scoreboard is not a gameplay HUD: `twitch.tv/henkyyyval`
is confirmed on four lobby names read off frames with no UI word on them at all. Never
gate name evidence on it — measured, that would strip evidence from 8 of 31 confirmed
or likely encounters and destroy 2 confirmations. `other_valorant` gates on it, which is
safe only because it needs three Valorant frames and so fails silent rather than wrong.

**A lobby name is matched as a substring of the frame's text.** `shadow 斬` normalises
to `shadow` and matched inside the SMITE skin name *Izanami Shadowstalker*; 40% of the
searchable names in these databases normalise to six characters or fewer. `CERTAIN_NAMES
= 4` is the only thing standing between that and a false confirmation, so do not lower
it. The post-game anchors were measured against this before shipping: 272 anchor frames
over 73 rejections returned no lobby name on 71 of them and two on the other two.

**The gap between `started_at` and the in-match clock is 76-210 seconds, not ~109.**
`calibrate.py` was written against three broadcasts that all fell between 101 and 125,
and seventeen measured since span 75.8s to 210.2s. So `FALLBACK_SHIFT_S` is routinely
half a minute out, and **nothing may be aimed blind at a screen that is up for only a
few seconds**. That is what killed the load-in anchor: the screen listing all ten
players with their agents is real and complete - `twitch.tv/vaerie` gives nine of nine
names off one frame - and aimed with the median it settled 2 encounters in 31. Agent
select also hides the enemy team, so any pre-match frame has a ceiling of four names.
The post-game scoreboard has neither problem, which is why it is the one that shipped.

**A warm frame cache hides the cost of moving a frame, and that shipped a
regression.** The anchors were justified by an A/B against `data/frames`, which
already held every killfeed frame those encounters had read, so it measured OCR
on segments that were on disk and reported the frame count unchanged. The count
*was* unchanged. What changed was where in the broadcast the frames are, and a
frame in a new stretch of VOD is a segment to fetch. Run cold, eight rejections
wrote 164 cache files against 140 and took 11% longer. **Any claim about frame
cost must be measured against an empty cache** - `ab_cold.py`'s approach, a
fresh temp directory per arm with the arms alternating order.

**The common case is the wrong person, so a rule that fires on "not enough
evidence" fires on everything.** `ENOUGH_TO_STAY = 3` was written as "fewer
than three names means try the scoreboard", which is true of every rejection,
because a candidate who is not in the match reads zero names and always will.
`ANCHOR_AFTER = 1` is the fix: at least one name already in hand. Rejections get
no anchor frames and cost exactly what they did; the three extra confirmations
survive (17 of 31 on 198 frames, unchanged). Before changing a rule in `watch`,
work out what it does to a candidate that reads *nothing*, because that is 56
of every 67.

**The attempt is recorded before the work, and moving it back breaks
resuming.** `resolve_recent` increments `resolve_attempts` and commits
*before* calling `resolve_match`, then stamps `last_resolved_at` after. It
reads like redundant bookkeeping and it is not: the two columns answer
different questions, "how often did we try" and "did we get to the end". A
match killed part-way — a deploy, Fly stopping the Machine on the trial's
five-minute timer — used to leave no trace it had been tried, so the next
run chose the same match, died in the same place, and a scan that resumed
perfectly never advanced past it. Recording the attempt first is what makes
`MAX_ATTEMPTS` a ceiling on being interrupted as well as on failing.

**A frame budget may be reordered but not enlarged.** Nearly every candidate is the
wrong person and spends the whole budget, so adding a frame per candidate taxes the
common case directly while the gains land only on the rare one. `END_ANCHOR_AT` frames
displace killfeed frames inside `MAX_FRAMES`; measured, rejections went from 765 frames
to 767 over 89 encounters while confirmations went from 14 to 17 over 31 and from 208
frames to 198.

**Only `/helix/users` carries a channel bio**, so `description IS NULL` in
`twitch_channel` means "never looked", not "no bio" -- every other way a channel
gets written down (a clip pool, a search hit) leaves it NULL, and
`_remember_channel` coalesces rather than overwrites for exactly this reason.
`description_fetched_at` is when the bio was read; `last_seen` is not a
substitute, because a channel is seen again every time it turns up in a clip
pool. `_fresh_bios` trusts a stored bio for `BIO_TTL_S` (a fortnight, Twitch's
own retention for an unsubscribed channel) and treats an unstamped one as
`first_seen`, the earliest it can have been read.

**The bio half of Layer 4 has never produced an encounter.** Zero of the 16,923
on disk across nineteen databases came from `clip_window+bio`; the 24
clip-derived ones all came from the name-prefix fallback. Do not delete it --
it is the only path that reaches a channel whose name says nothing about the
Riot ID, which is what Layer 4 is *for* -- but weigh any cost it adds against a
measured yield of nothing. It used to fetch about 170 bios a match for this.

**An empty broadcast listing is permanent, and that is why it is cached.** A
VOD comes into being with the broadcast it records and is never added
retroactively, so a channel with no archive at the moment we asked can never
acquire one covering a match that was *already over* then. `twitch_no_archive`
stores when we asked and `_no_archive_before` compares that against the match's
end, never against a clock - a channel asked about before the match ended is
asked again. Do not turn this into a TTL; the match comparison is the whole
soundness argument. Measured: 89% of listing requests removed, 468 to 54 over
ten matches, and about a third off the scan.

**A failed listing is not an answer about a channel.** It arrives as a string
where a list was expected, and `_remember_archive_state` reads anything truthy
as "has broadcasts", so an unguarded failure would *delete* a note already
earned. The `isinstance(got, list)` check in `_prefetch_videos` is what stops
it and there is a test pinning both directions. This is the same rule as
`_prefetch_videos` keeping the error string rather than dropping it: "we could
not look" and "there was nothing there" never collapse into each other.

**Count requests, not items.** The bio cache was pitched as the biggest lever
left on the strength of 64.1% of bios being on disk, and it is worth about 1.4%
of a scan's requests, because `/helix/users` takes a hundred ids at a time -
eighty cached bios out of a hundred still cost the same one request. The
listings were 80% of the requests and nobody had looked. Before calling
something the bottleneck, count the calls.

**A listing is bought in two places and a name search in two places.**
`Lookups.listings` and `Lookups.warm` both call `twitch.videos`; `Lookups.search`
is called by the main path and by the warmer. Each pair is one question asked
from two threads, so each needs the channel or the name *held* between the look
and the answer, not merely memoised after it. `warm` had no claim and `search`
had no lock at all, which cost 747 broadcast listings against 658 the moment two
matches ran at once -- the whole 6.2% the request count rose by. The main path
waits for the other thread, because a channel missing from the answer reads as a
channel with no broadcast and is ruled out in silence; `warm` skips, because a
warm is only a hint. Before adding a third place that asks Twitch anything, give
it a claim and release it from a `finally`.

**Wait for what is missing, not for what was asked for.** The other half of that
fix. A key both answered and claimed is a state a claim holder never leaves -- it
stores and releases in the same breath -- but one leaked claim produces it, and a
waiter that conditions on the claim then waits for a notification already sent.
Leaked on purpose, the caller sat in `wait` past a three-minute timeout with the
answer in the dict beside it. A scan that hangs is worse than one that fails.

**A worker's SQLite connection is in autocommit, and that is load-bearing.** A
match's writes are spread over its whole length, so one transaction per match is
SQLite's single write lock held across every Twitch call and every frame read
inside it. Four of forty matches died of `database is locked` before
`_resolve_overlapped` set `isolation_level = None`. Committing before each slow
call fixes the slow calls you remember and not the one you forget. It costs
nothing worth naming: 61 matches of `tonza#yxa` wrote 5,994 rows in 0.44s of a
289.1s scan.

**A library that asks for every core gets none of them on a shared host.**
onnxruntime sizes its thread pool off `os.cpu_count()` and spins while it waits for
work, so on a machine that reports cores it will not grant, every thread past the first
competes for the one doing something. Measured through `vision.Reader` pinned to a
single core, eight frames an arm: **2.03s a frame told `CLIPS_CPU=1`, 19.39s left to
guess**. Which hosts that bites is worth being exact about, because it is not simply
the slow ones: a host has to report cores it will not grant. Oracle's micro shape does
-- it advertises its vCPUs and throttles to an eighth of one, and reads a frame in about
13s, which is the throttle and this compounding. A Fly `shared-cpu-1x` Machine does not:
measured on 8911330c421e68, `os.cpu_count()`, `sched_getaffinity` and /proc/cpuinfo all
say 1, so `budget()` returns 1 either way, `throttled()` is False, and `CLIPS_CPU=1`
there changes nothing whatsoever. **It is insurance on Fly, not the Fly fix** -- what
Fly throttles is the rate, 5ms in every 80ms once a burst balance of at most 500s has
drained, and nothing reports that number, so `shared-cpu-2x` would report two cores,
still grant 10ms in every 80, and bring the whole penalty back.

`cpu.budget()` is the only place the number comes from, and ffmpeg is told the same one,
since `PREFETCH` decoders each taking the core count is the identical mistake in a
second library. None of this costs anything where it is not needed: reading a frame
barely wants a second core -- twelve buy 1.6x -- so on a machine that is honest the
budget *is* the core count and nothing changes.

**Hardware dominates everything.** One match costs ~4.7s on a 12-core laptop and ~34s on
the 1/8 OCPU box. Per frame, which is the cost that decides a scan: 2.22s on this
laptop, **1.82s on a Fly `shared-cpu-1x` Machine** and 13.2s on Oracle's micro. The
Machine is a one-core laptop; the micro is a tenth of one. Before concluding that something got slower, check which machine the
two numbers came from. Two separate wrong diagnoses in this repository's history were
really just this.

**A scan reads 2.16 frames a match, and that is the number to budget with.** Counted
over the 473 matches and 16,986 encounters in the nineteen databases in `data/`, not
estimated: 1,024 frames, 114 of which were watched candidates at 8.98 frames each, and
95 of those 114 spent the whole ten-frame budget. So the frames arrive in runs of ten
inside a single candidate, 1.14 watched candidates to a match that watches anything and
only one match in 4.3 watches at all. Two consequences worth having in hand before
optimising. A hundred-match scan is about 216 frames, which at the measured per-frame
cost is 261s on a twelve-core laptop and about 25 minutes on Oracle's micro, which
cannot meet the five-minute budget whatever is done to the request count. On Fly,
where the budget is the Machine's own 300 seconds, OPEN.md section 8 puts a cold
hundred at 420-470s - over, but by one window rather than by five. And there is
almost never a second candidate to read beside the first, so concurrency has to come
from inside one candidate's ten frames or not at all.

**Reading a frame faster has no safe lever left, and the one that worked moved
a verdict.** A frame is 76.4% recognition, and recognition is billed by crop
*width*, not by the box: over 60 frames r = +0.973 against total crop aspect
ratio and +0.858 against the box count, and with both terms fitted the box
count goes negative. So "recognise fewer boxes" is the wrong goal, and every
geometric way to pick boxes to skip is measured dead over 114,380 boxes on
4,106 frames — name-bearing boxes sit in every tenth of the screen, their
heights are identical to four decimals, and they are *wider* than average
(median aspect 9.78 against 5.93) because a Riot ID appears inside a killfeed
or chat line rather than alone, so they are the expensive ones. The model is
not a lever either: the Chinese dictionary's 6,625 classes are 0.9% of kernel
time, the memory arena is worth 1.06x, and turning `enable_mem_pattern` off is
20.2% *slower*. The details are in *Reading a frame faster* in the README.

What did work was the shape churn — rapidocr pads each batch to
`48 * max_wh_ratio` with no ceiling, so 127 of 149 batches were a width
onnxruntime had never seen, and rounding those up to a ladder is 22.9% off
OCR while moving no pixel. **It still does not ship**, and the reason is the
trap: a different tensor width changes onnxruntime's convolution blocking, so
floating-point sums land in a different order and a box near the score
threshold flips. As strings that is symmetric noise, 119 lost against 114
gained. As verdicts it cost a confirmation. `twitch.tv/redefy` is stored
confirmed; both arms read its ten killfeed frames and found *the same three
names*, and the only difference was `batman` on the **first** frame. `watch`
branches on whether any name has been seen at all — holding one,
`other_valorant` can never fire, so the unpatched arm read on to the post-game
anchors and took nine names off the scoreboard; holding none, it stopped at
five frames and the channel was rejected.

**So a single box on an early frame can decide a verdict, and nothing warns
you.** That is a fact about `watch`, not about OCR: `redefy` is one unlucky
box from rejection today. Before changing anything that touches what a frame
reads — the engine, its settings, the model, the preprocessing — price it at
the altitude the answer is used, by replaying `watch` and the verdict rules
over the broadcasts on disk. Counting strings will tell you it is free.

## Conventions

Match the house style; it is deliberate and consistent.

**Comments explain why, never what.** The code says what it does. A comment earns its
place by recording the reason, the measurement or the thing that bit someone. If a
comment would restate the line below it, delete it.

**Docstrings carry the argument.** Module and function docstrings in this codebase are
prose that explains the problem being solved, not parameter lists.

**Tests are named as contracts and read as sentences.**
`test_the_seek_is_an_output_option`, `test_a_page_parameter_that_does_nothing_stops_the_walk`.
The docstring says why the contract matters, usually by naming the failure it prevents.
Every bug fixed gets a test that would have caught it.

**Commit messages are a sentence, then the reasoning.** Imperative subject, no trailing
full stop, and a body that explains what was wrong and why this is the fix — including
the measurement, if one decided it. "Make a thirty-day window mean thirty days", not
"fix pagination". End with:

```
Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
```

**Measure before claiming.** This project has a documented history of confident wrong
diagnoses, every one of which was settled by a measurement that took ten minutes. If a
number appears in a comment, a doc or a commit message, it should be one that was
observed, and the thing it was observed on should be named.

**Say what was not done.** The warnings that matter most here are the ones about partial
results: a window that was truncated, a queue that was skipped, a match that was never
listed. A scan that quietly reports on a subset is the single failure mode that has
wasted the most time, so when output could mislead, make it say so.

## The budget

These are hard constraints on any fix, not preferences. A change that improves an
answer and breaks one of these has not improved anything.

**A scan must never get slower.** Whatever the current wall-clock for a scan is, that
is the ceiling; faster is the only acceptable direction. Measure both sides on the same
machine before claiming either (see *Hardware dominates everything*).

**Stay inside the quota.** Hitting a rate limit and waiting for it to reset is a bug,
not a cost of doing business. HenrikDev Basic is 30 requests a minute and Twitch's app
token is about 800 points a minute; work within them by making fewer calls, not by
sleeping longer.

**Never re-scan what is already known.** People re-enter the same Riot ID constantly,
and a full re-scan of matches already in the database spends quota and minutes to
arrive at the answer already on disk. The database is there for exactly this; if the
persistence it needs does not exist, build it.

**Test locally.** The Fly Machine is `shared-cpu-1x` with 1 GB and a 300-second life;
the Oracle fallback has 952 MB of RAM and an eighth of an OCPU. Run
experiments on this machine, where neither memory nor disk nor CPU is the thing being
measured.

**Subagents run on Sonnet.** Any subagent spawned for work in this repository is
started with the Sonnet model.
