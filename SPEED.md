# A hundred fresh matches in five minutes

The requirement, restated so it cannot be quietly weakened: **a Riot ID nobody
has scanned before, a hundred matches, under five minutes, on the deployed
host**, and not one streamer found today may stop being found.

This file is the plan for getting there. The architecture is in
[PLAN.md](PLAN.md), the traps and the budget in [CLAUDE.md](CLAUDE.md), the
measurements in [README.md](README.md), and what is unfinished in
[OPEN.md](OPEN.md). Everything here that carries a number says where the
number came from.

---

## 1. Two budgets, and both of them have to fit

### The Twitch bucket, measured 2026-12-01 on this machine

OPEN.md section 4 priced the bucket off `ratelimit-remaining` answering 799
after one call, and inferred 800 points a minute. That is right, and the
shape of it was worth pinning down, because the shape decides whether going
faster is even a lever. Three probes against the live app token:

| what was done | result |
|---|---|
| 400 `/helix/videos` on 8 threads | 5.3s, 74.8 req/s, all 200, `remaining` bottomed at 469 |
| 900 `/helix/videos` on 24 threads | 4.1s, 219 req/s, **109 of them 429**, `remaining` hit 0 |
| 100 serial `/helix/videos` | 9.8s at 10.2/s, `remaining` never moved off 799 |

So it is a 800-point bucket that refills continuously at about **13.3 points a
second** — 400 spent in 5.3s left 470, which is 800 − 400 + 70 of refill, and a
serial stream at 10.2/s never depletes it because the refill outruns the
spend. There is a burst of 800 and then a hard ceiling of 800 a minute.
Threads do not buy anything past that; they only decide whether you hit it in
a smooth line or in a wall.

A cold hundred-match scan makes **~4,300 Twitch requests** (OPEN.md section 4,
measured over 96 matches). 800 of those are free out of the burst and the
other 3,500 cost 3,500 ÷ 13.3 = **263 seconds**, before a single frame has
been read, on any host, forever. That is 88% of a five-minute budget spent on
waiting for permission to ask.

### The CPU

A hundred matches wants about 120 frames of OCR. Measured (OPEN.md section 6
and section 8): 0.85s a frame on this twelve-core laptop, 2.03s on one honest
core, 1.82s on a Fly `shared-cpu-1x` while it still had burst balance, and
**13.2s on the deployed Oracle micro** before `CLIPS_CPU=1` reached it. At 2s
a frame that is 240 seconds; at 13.2s it is three quarters of an hour.

### So

263s of bucket and 240s of OCR do not fit in 300s even if they overlap
perfectly, and today they overlap badly. **Both have to come down, and neither
one alone is enough.** Everything else in the scan — HenrikDev's 33 calls,
yt-dlp's playlists, ffmpeg's seeks — hides inside those two and is not worth
touching until they do.

---

## 2. Where the 4,300 requests go, and the one that matters

For 96 matches (OPEN.md section 4):

| bucket | calls | share |
|---|---:|---:|
| `/helix/videos?user_id=` — broadcast listings | **3,243** | **75%** |
| `/helix/search/channels` — one per lobby-mate | 663 | 15% |
| `/helix/clips` | 254 | 6% |
| everything else | ~176 | 4% |

Thirty-four listings a match. One per candidate channel, asking *does this
channel have a broadcast archive covering this match?* There is no batch form
of that question — confirmed again today: `/helix/videos` accepts a list for
`id` but **silently honours only the last `user_id`** when several are passed
(asked for three, got rows for one; asked for ten, got 100 rows from one).

Kill those 3,243 and the scan's whole Twitch bill is about 1,100 requests,
which is 800 of burst plus 23 seconds. That is the plan.

---

## 3. The fix was already designed and never built

PLAN.md section C3, written before any of this existed:

> **A VOD is retroactive**: one created today describes a stream that already
> happened, so a nightly sweep loses nothing. […] Resolving "who was
> broadcasting during my match" is then a **local interval query, zero API
> calls**.

The schema for it is already in the repository. `shared.twitch_vod` exists,
is indexed on `(created_epoch, end_epoch)`, is written on every scan — and is
**never read back**. Fifteen thousand rows across 982 channels are sitting on
this machine answering nothing.

Three pieces turn that into the answer.

### 3a. Make the stored listing readable, with the soundness argument that is already proven here

`_no_archive_before` is sound for a reason worth copying rather than
re-deriving: a VOD is never added retroactively, so a listing taken at time T
is a **complete and permanent answer about every match that had already ended
before T**. The comparison is against the match, not against a clock, which
is why it is not a TTL and cannot go stale.

That argument is currently applied only to the *absence* of an archive. It
applies to the whole listing. Write down `listed_at_epoch` per channel on
every successful listing, and then:

> a channel's covering VOD for match M can be answered from the local index
> if and only if `listed_at_epoch >= M.end + skew`

No new reasoning, no new risk, one new column. A channel listed before the
match ended is simply absent from the local answer and gets asked as it does
today.

The remaining hole is a VOD that has since been **deleted** — the index would
hand back a dead link. That is cheap to close and the endpoint for it is
already in `twitch.py`: `videos_by_id` takes **100 video ids per request**, so
re-checking every cached VOD a whole scan is about to spend frames on costs
one or two calls, against one call per channel today.

### 3b. Sweep the roster, because Twitch will sell us the past if we write it down as it happens

Measured today: `/helix/streams?game_id=516575` paginates the **entire live
VALORANT category in 29 requests, 3.3 seconds, 2,340 distinct channels**.

Run on a timer on the always-on box, that is ~29 points a minute out of 800 —
**3.6% of the bucket** — and it builds the one thing PLAN.md section 1 says
no Twitch endpoint provides: a historical record of **who was live on
Valorant, and when**.

Two things fall out of it, and the second is bigger than the first:

- For a candidate that *was* live on Valorant during the match, we have an
  authoritative answer to "what game was this broadcast?" — which
  `gather_evidence` currently has to infer from clips, at a call each, because
  "GET /helix/videos does not carry a game id". Stronger evidence, and it
  deletes most of the 254 clip calls.
- For a candidate that was **never seen live on Valorant at all**, there is
  nothing to look for. That negative is free, and it is the one that removes
  the listings, because the overwhelming majority of the 2,700-odd candidate
  channels a scan touches are strangers who happen to share six letters with a
  lobby name.

The honest caveat is that this negative is *not* sound the way
`twitch_no_archive` is. A channel playing Valorant under the wrong category,
or missed in a sweep gap, is invisible to it. **That is a recall question and
it gets measured, not argued** — section 5 below says how.

### 3c. Backfill, so a first-ever scan does not pay for the index

The index only knows what it has swept, which is no use to a scan of a
fortnight that has already happened. The backfill is the roster times one
listing each — tens of thousands of requests, an hour or so of background
bucket, once — and then it is incremental. Until it is warm, the present path
is the fallback and nothing breaks; the scan is simply not fast yet.

---

## 4. The recall this buys back, which is the part worth more than the speed

`MIN_PREFIX_LEN = 6` and `MAX_PREFIX_CANDIDATES = 6` exist for exactly one
reason, and the constant's own comment says so: every extra candidate is a
broadcast listing. OPEN.md section 5 states the consequence plainly —

> this program's recall ceiling and its wall clock are the same constraint,
> and the Twitch bucket sets both.

Once a candidate costs a local query instead of a request, that sentence stops
being true, and the three things it has been blocking all become affordable at
once:

| change | what it recovers | evidence |
|---|---|---|
| floor 6 → 3 | `vae#100`→`vaerie`, `yay`→`yayster`, `Liv`→`Livvcote` | OPEN.md §5: 3 of 14 confirmations are undiscoverable today |
| cap 6 → the whole page | `Marved`→`marved6` (rank 15 of 39), `pard0N`→`pard0nval` (rank 7), `reduxx`→`reduxxval` (rank 7) | OPEN.md §11: "three of the thirty-one finds this project has ever made are sitting behind a gate that is shut right now" |
| promote `game_name == VALORANT` before capping | 4 of 7 prefix finds inside the cap becomes 7 of 7 | OPEN.md §11, and it is free either way |

None of this lowers the bar. Confirmation is still `CERTAIN_NAMES = 4` lobby
names read off a scoreboard, with `other_valorant` able to withdraw an alias.
Listing a channel only lets it be *checked*. What it can cost is frames — six
candidates with no broadcast swapped for six with one — and per CLAUDE.md that
has to be measured against an empty cache, which section 5 does.

---

## 5. How this will be measured, given that the measurements are what went wrong last time

The standing instruction is that almost every previous trial reported success
and the thing was not working. The failure mode is identifiable: runs were
compared against each other with different cache warmth, different VOD
availability and different network weather, and OPEN.md section 6 is explicit
that "network weather moves these buckets further than the code does".

So the harness, before anything is changed:

1. **One number is the result.** Wall clock, a hundred matches, Riot ID never
   scanned on this machine, **empty account database, empty frame cache, empty
   shared Twitch database**. Not 92 matches extrapolated to 100. Not a warm
   `--shared`. If the run does not reach a hundred, it did not pass.
2. **Two numbers are the guard.** Twitch requests made, and the set of
   confirmed-plus-likely encounters found. A change that improves (1) and
   moves either of those the wrong way has not improved anything.
3. **Arms alternate and repeat.** OPEN.md section 10 records a nuisance
   variable — Twitch's search ordering — that was sampled over two minutes,
   found stable, and then moved between arms taken minutes apart. Suspected
   nuisances get sampled over the interval that separates the arms.
4. **The deployed box is where it counts.** CLAUDE.md's "hardware dominates
   everything" cuts both ways: a laptop number cannot pass this requirement
   and will not be offered as if it could.

And one measurement specifically owed to section 3b, before the scan is
allowed to depend on it: **do the channels this project has actually found
turn up in a Valorant roster sweep?** Thirty-one confirmed-or-likely
encounters exist on disk across nineteen databases. Build the roster for a
few days and count how many of those thirty-one are in it. If it is
thirty-one, the free negative is free. If it is twenty-five, the negative
costs six finds and has to be a tiebreak rather than a gate.

---

## 6. The host, and the thing about it that is not a code change

**Fly is not available and the plan should stop assuming it will be.** The
trial on this account ended on 2026-11-28 (OPEN.md section 10) and, checked
today, Fly no longer publishes a free allowance at all — the trial is a few
hours of machine time and then a card. Nothing in this plan is Fly-shaped, so
nothing is lost, but "it will be fine once it is on Fly" is not a sentence
that can be used any more.

**The Oracle shape is the lever, not the Oracle box.** The deployed machine is
a `VM.Standard.E2.1.Micro` — an eighth of an OCPU and 952 MB — and
`deploy/ORACLE.md` records why: Ampere A1 was out of host capacity in all
three Ashburn availability domains on 19 and 20 November. Always Free also
includes **4 Ampere A1 OCPUs and 24 GB of RAM**, which is four honest cores
instead of an eighth of a throttled one, in the same tenancy, at the same
price of nothing. Capacity fluctuates and the documented way through it is to
keep asking. A retry loop runs in the background for the whole of this work.
If it lands, the OCR leg stops being a constraint and the five minutes has
real headroom behind it. If it never lands, the micro has to carry it, and the
frame budget is where the remaining work goes.

---

## 7. Phases

Each one ends with `pytest` green and a commit. Nothing broken is committed,
and `main` is pushed before anything risky starts.

**Phase 0 — a measurement that can be trusted.** Push the restore point. Build
the cold-scan harness described in section 5 and take the baseline twice.
Start the roster sweeper collecting immediately, because section 5's recall
measurement needs days of it, and start the A1 catcher for the same reason.

**Phase 1 — build the index, dark.** `listed_at_epoch`, the roster sweeper,
the background archive indexer, the `videos_by_id` re-check. The scan does not
read any of it yet. Validate the index against the 31 finds on disk.

**Phase 2 — flip the scan onto the index.** Candidate listings answered
locally; Twitch asked only about the hits. Measured against Phase 0 on all
three numbers.

**Phase 3 — spend the recall the speed bought.** Floor, cap, `game_name`
promotion. This phase is only allowed to add finds.

**Phase 4 — the frame leg.** Whatever the wall clock still is, by now it is
mostly this. In order: OCR across candidates in parallel (measured ceiling 71
frames a minute at six threads, unreachable on one core and available on A1),
section 7 of OPEN.md's upside-down classifier settled by the replay rather
than by a flag, and the segment prefetch width.

**Phase 5 — prove it on the box.** A hundred matches, cold, end to end, on the
deployed host. That is the only run that answers the question that was asked.

---

## 8. Phase 0 taken: four cold scans, and what they overturn

Measured 2026-12-02 on the twelve-core laptop, through `tools/cold_scan.py`,
which drives `web.run_search` exactly as the page does and times the shipped
code from the inside. Each account got a database of its own so the name was
genuinely never-seen, beside the shared `twitch.db` and the shared frame cache
a real box would already have warm. The raw per-match output is in
`data/measurements/` and is gitignored, because it names real Riot IDs.

| account | matches | wall | ingest | resolve | Twitch calls | found |
|---|---:|---:|---:|---:|---:|---|
| `Flamezz#UMU` | 100 | 397.4s | 55.4s | 342.0s | 3,646 | 9 confirmed, 3 likely |
| `artifact#natty` | 100 | 387.4s | 82.7s | 304.7s | 4,252 | - |
| `nurahh#SLY` | 30 | 127.1s | 40.0s | 87.1s | 1,216 | - |
| `razL#bibi` | 30 | 98.3s | 29.3s | 69.0s | 904 | - |

**The scan has not got slower; it got a quarter faster.** OPEN.md section 4's
comparable run - `aliii#2008`, 96 matches, cold account database, this same
laptop, 2026-11-22 - was **531.0s**. Two accounts of a hundred matches now
land at 387-397s. Different accounts and different network weather, so the
25% is not a controlled figure, but the direction is not in doubt, and
`Flamezz` found nine confirmations where `aliii` found one.

**Section 1's two budgets were both priced wrong, in opposite directions.**

*The Twitch bucket is a ceiling being approached, not the wall.* It predicted
263s of unavoidable bucket before a frame is read. Measured, `artifact` needed
`800 + 3,452/13.3 = 259.5s` of budget inside a 304.7s resolve - so the
arithmetic was right - but **no scan slept on the bucket once**, there were no
429s, and `lookup_listings` on the main thread cost **1.0s for 60 calls**
because `_warm_next` had already bought them on the warmer thread. The
listings are already off the critical path. The bucket will bind the moment
anything threads harder, and it does not bind today.

*The CPU leg was overestimated by two and a half times.* Section 1 put a
hundred matches at ~120 frames and 240s of OCR. Measured: 122-210 OCR reads a
scan, and OCR's share of the wall is **79.5s, 20% of the scan**. A projection
of `216 frames x 1.210s / 1.33 = 197s` was circulated in conversation as if it
were a scan time, 103s under budget. It was a projection of one component, and
the component it projected is a fifth of the whole.

### Where the seconds really go

Per-thread attribution on `razL#bibi` (69.0s resolve). The scan waits for the
main thread and never waits for the warmer or the vodder, so only the first
block is the critical path:

| main thread | calls | seconds | share of resolve |
|---|---:|---:|---:|
| `clip_derived_candidates` - Layer 4's clip window | 30 | 30.6 | 44% |
| `watch` - the frame reading | 4 | 27.5 | 40% |
| `prefetch_playlists` | 60 | 5.8 | 8% |
| `Lookups.bios` | 64 | 3.2 | 5% |
| `gather_evidence` | 822 | 0.4 | 1% |
| **every SQLite write** | 3,082 | **0.0** | **0%** |

| never waited on | calls | seconds |
|---|---:|---:|
| `twitch.*` on the lookup pools | 742 | 79.3 |
| `ffmpeg` frame fetches | 40 | 51.2 |
| OCR on the spare readers | 25 | 34.1 |
| `Lookups.warm` on the warmer | 29 | 14.6 |
| yt-dlp on the vodder | 3 | 6.8 |

**So the critical path is two stages, and the writes are free.** The single
writer that makes this program serial costs nothing at all - 3,082 writes in
0.0s - which removes the reason the resolve loop was thought hard to
parallelise.

**Layer 4's clip window is the larger half, and CLAUDE.md records its bio half
has produced zero of the 16,923 encounters on disk.** It is five `/helix/clips`
requests a match at about a second, on the main thread, for every match, and
nothing about fetching it needs the database. `_warm_next` warms the searches
and the listings a match ahead and does not warm this.

### What this makes the next move

1. **Warm the clip window a match ahead.** A memoised `Lookups.clips(start,
   end)` called from `Lookups.warm`, in the idiom already there for searches
   and listings. Worth ~27s of a 69s resolve, touches no database, and cannot
   change a verdict because it is the same pool fetched earlier. This is the
   cheapest large win left and it was going to be spent on a refactor instead.
2. **Then re-measure before overlapping matches.** Frame reading is the other
   40%, and overlapping it across matches is now known to be affordable - the
   writes are free - but it is worth far less than it looked once Layer 4 is
   off the path, and the bucket is 45s above the floor on `artifact`.
3. **113 of 323 ffmpeg fetches produced a frame nobody read.** `watch.look`
   calls `iter_frames` with the default `ahead=4` while `width_now` has
   already proved the group can only be one. It costs no wall clock here -
   `iter_frames` shuts its pool down with `wait=False`, so the scan never
   waits for them - but it is the full 122s of CPU on an eighth of an OCPU.
   A fix for the box, not for the laptop.

### Two things about the box, found while measuring and not yet explained

- The docker stack was **down** and `clipsvalorant.service` recreated it
  (networks "Creating", not a restart) at 05:45 UTC on 2026-12-02. The hourly
  keepalive timer looks like what revived it.
- The roster index reached back only to 03:27 UTC - 82 sweeps, 9,408 channels.
  Nothing prunes it: `roster.prune` has **no caller anywhere in the
  repository**. So earlier history was lost rather than expired, and section
  5's recall measurement - does a confirmed channel turn up in a sweep - still
  cannot be taken. That measurement gates section 3b, which is the only thing
  that removes the listings.

### 8a. Layer 4's pool bought a match ahead, and what the A/B could and could not show

Four cold arms, `topful#thv`, 30 matches, alternating base/warm/warm/base, a
data directory of its own per arm so each carries its own account database,
its own `twitch.db` and its own frame cache - both arms genuinely cold on the
same name, which is the only way to take this without the account itself
being the variable.

| arm | wall | resolve | clip stage on the main thread | main-thread Twitch calls |
|---|---:|---:|---:|---:|
| base 1 | 179.3s | 153.2s | 19.2s | 112 |
| warm 1 | 146.8s | 136.8s | **8.0s** | **44** |
| warm 2 | 135.8s | 128.8s | **6.4s** | **44** |
| base 2 | 144.2s | 131.0s | 18.7s | 111 |

**The mechanism works, and the proof is a count rather than a timing.**
Main-thread Twitch requests fell from ~111 to 44, identically in both warm
runs, and the report says **29 of 30 clip windows were bought a match ahead** -
the one that was not is the first match, which has no predecessor to warm it.
The stage's own main-thread time went from 19.0s to 7.2s on average and the
arms do not overlap: the slowest warm run beat the fastest base run by more
than ten seconds on this stage. What is left is the bio half plus working the
pool, which is where `lookup_bios@main` already sat at 4.1s.

**The total wall clock does not show it, and must not be claimed to.** Base
resolves were 153.2s and 131.0s; warm were 136.8s and 128.8s. The spread
inside the base arm is 22.2s and the gap between the arms is 9.3s, so two
runs an arm cannot resolve this. The reason is visible in the same
attribution: `stage_watch@main` was 56.4s, 48.3s, 42.0s and 41.2s across the
four runs - a 15s spread that depends on which broadcasts were still alive
that minute, and it swamps the saving. On a hundred matches the stage saving
projects to about 39s, roughly a tenth of a 387s scan.

So: **a real and measured reduction in main-thread work and in requests on the
critical path, not yet a demonstrated reduction in scan time.** Settling the
second needs more arms than this, and frame-reading variance is what has to be
controlled for - which is the next thing on the list anyway.

### 8b. Controlling for the frames worked, and found a larger nuisance behind them

Six arms, `topful#thv`, 30 matches, alternating base/warm three times, each
arm with its own cold account database and its own cold `twitch.db` - so the
Twitch funnel, which is the half this change touches, is cold every time -
and each starting from an identical copy of a pre-warmed frame cache. **These
are scan times with frames warm and cannot be read as cold-scan numbers**;
CLAUDE.md's rule about an empty cache stands for any claim about frame cost.
Holding the frames still was the point: over the four cold arms in 8a,
`stage_watch@main` swung 41.2s to 56.4s on what turned out to be the same 152
frames.

**The control held.** `stage_watch@main` across all six arms: 0.3s to 0.4s, a
spread of 0.1s against 15.2s before.

**And the wall clock still did not settle, for a different reason.** Resolve
came out bimodal - 32.7s, 91.5s, 32.1s for base and 28.1s, 87.5s, 88.1s for
warm - with no relation to the arm. There were no rate-limit pauses in any
run. What moved was Twitch itself:

| arm | pool calls | per call | `tw@main` calls | `tw@main` | `clips@main` |
|---|---:|---:|---:|---:|---:|
| base 1 | 1019 | 0.107s | 111 | 18.9s | 17.4s |
| base 2 | 1017 | 0.571s | 111 | 77.9s | 76.0s |
| base 3 | 1019 | 0.108s | 111 | 18.3s | 16.8s |
| warm 1 | 1089 | 0.109s | 44 | 4.8s | 6.9s |
| warm 2 | 1122 | 0.873s | 44 | 4.8s | 6.5s |
| warm 3 | 1118 | 0.723s | 44 | 4.8s | 5.6s |

In three of the six runs a Helix call took five to eight times longer, and it
hit base once and warm twice. **Twitch's own latency moves a scan further than
the frame cache does, which is further than the code does.** OPEN.md section 6
said network weather moves these buckets further than the code; this puts a
number on it - 0.107s to 0.873s a call, within twenty minutes, on one network.

### What that leaves as the actual result

Not a wall-clock figure. Three things that repeated exactly, which is what is
worth having:

- **Main-thread Twitch requests: 111 to 44, in every run of each arm.** Not an
  average - the same integer three times on each side.
- **Total requests unchanged: 1,130 against 1,133.** The calls moved off the
  critical path rather than being bought twice, which matters because the
  bucket has about 45s of slack above the floor on a hundred matches.
- **The main thread stopped being exposed to Twitch's latency.** The baseline's
  main-thread Twitch time ranged 18.3s to 77.9s with the weather. The warm
  arm was 4.8s in all three runs, the two slow ones included.

So the paired saving is about 14s per 30 matches when Twitch is quick and
about 73s when it is slow - roughly 47s and 240s per hundred. The point of
the change is not the mean, it is that **the main thread no longer pays when
Twitch is having a bad minute**, and a bad minute is a third of the runs here.

Settling a total scan time against this needs either many more arms than six
or a recorded Twitch, and a recorded Twitch is not a scan. The honest
instrument for this program is the one the codebase already chose: count the
requests, and count which thread is waiting on them.

---

## 9. The roster, measured: section 5's question answered by half

### 9a. The index is healthy, and my earlier alarm was wrong

Checked 2026-12-02: **554 sweeps, 18.44 hours, zero gaps over five minutes,
unbroken coverage of 18.44h over an 18.44h span.** Section 8's note that the
index "reached back only to 03:27 UTC" and had "lost earlier history" was a
misreading - it had *started* at 03:27, two and a bit hours before I looked,
and the previous session's 70 sweeps over 139.6 minutes fits the same start.
Nothing wipes it. `roster.prune` having no caller was real, and is section 9c.

### 9b. Does the sweep see everyone? 88.7% in one pass, 99.3% accumulated

`tools/roster_recall.py` on the box, against `/helix/streams?user_id=`, which
takes a hundred ids and has no pagination in it, so a channel the category
sweep dropped is counted rather than assumed. 23,233 known channels, 2,823 of
them live on Valorant at that moment:

| | found | missed | recall |
|---|---:|---:|---:|
| one category sweep | 2,503 | 320 | **88.7%** |
| the accumulated roster | 2,802 | 21 | **99.3%** |

The pagination worry in section 3b was real - a single pass drops one channel
in nine - and the accumulation answers it, because a channel missed by one
sweep is caught by the next. The negative is sound to 99.3%, not to 100%.

### 9c. What the gate is worth, and what is still not measured

One snapshot of the box's shared cache, copied per arm, so the arms are
identical in every stored listing, bio and no-archive note. The only
difference is whether the roster rows are present: the blind arm has
`twitch_live` and `twitch_sweep` emptied, which makes `covered_since` find
nothing and `live_during_if_covered` return `None`, so every near-miss falls
back to asking Twitch exactly as it does today. `kinetic#ysh`, the only
account to hand that had played inside the coverage, 8 matches, 80 players:

| | blind | gated | |
|---|---:|---:|---|
| Twitch requests | 370.7 | 204.0 | **45.0% fewer** |
| name candidates | 277 | 84 | **69.7% fewer** |
| broadcast listings | 234 | 73 | **68.8% fewer** |
| VOD frames read | 10 | 10 | unchanged |
| confirmed, likely | 0, 0 | 0, 0 | unchanged |

Three runs an arm; the two fully-covered gated runs are identical to the
integer (204 requests, 84 candidates, 73 listings), as are all three blind
ones. A third gated run came out partial at 224 candidates, which is the
measurement's own artefact rather than the code's: the snapshot's last sweep
is frozen while the one-day window advances, so by then some matches had been
played after the snapshot stopped and were correctly treated as uncovered.

**29 listings a match became 9.** That is section 2's 75% of the bill, and it
is the first direct measurement of it.

**What is not measured is the recall cost.** Eight matches found nothing on
either side - at the nine-per-hundred rate of section 8 that is expected, not
reassuring - so this shows the gate is cheaper without showing it is as good.
Section 5's real question stands and needs a scan that finds something inside
the coverage window. The two halves to put together are these: a single
sweep misses one live channel in nine, and `MIN_PREFIX_LEN` exists because
every extra candidate used to cost a listing.

### 9d. `prune` had no caller

It was written with the table and never called from anywhere, so
`twitch_live` grew without bound: **23,258 rows in the first 18.5 hours**,
about 30,000 a day, 1.8 million over the sixty days `KEEP_LIVE_DAYS` allows,
a few hundred megabytes on a box with 952 MB and onnxruntime resident.

Now called from the roster loop on the first pass and every six hours, not
every sweep: `prune` filters on `last_seen_epoch` and the table is indexed on
`(started_epoch, last_seen_epoch)`, `started_epoch` and `channel_id`, none of
which that predicate can use, so the delete is a table scan.

It also took no `now`, alone among the functions in that module, which is
why it had no test - asked about synthetic epochs it compared them with the
real clock and deleted everything. It takes one now, and the soundness
contract is pinned: pruning cannot shrink what `covered_since` vouches for,
because that walks backwards from now to the first gap.
