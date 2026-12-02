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
