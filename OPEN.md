# Open questions

Things known to be unfinished. Each one says what has already been measured and
what would settle it, because the failure mode this project keeps repeating is a
confident answer that nobody checked. Nothing here is a plan. It is the list of
questions that have earned the right to be asked.

The reasoning lives in [README.md](README.md), the architecture in
[PLAN.md](PLAN.md), the traps and the budget in [CLAUDE.md](CLAUDE.md).

---

## 1. What a rejection is worth

The long form is *The false negatives this is open to* in the README. The short
form: a false positive announces itself and a false negative is silent, and the
rules were recently given a new way to reject somebody.

**Measured 2026-11-21**, every stored rejection across all fourteen local
databases, re-sorted under the rules in force now:

| reason | count | a judgement? |
| --- | ---: | --- |
| no broadcast of that match survived at all | 9,674 | no |
| read it: none of the lobby was on screen | 33 | yes |
| the broadcast was there but could not be read | 9 | no |
| every clip from it was another game | 6 | yes |
| read it: somebody else's Valorant match | 1 | yes |
| no signal either way | 1 | no |
| **total** | **9,724** | **40 judged (0.41%)** |

So the verdict rules are not where the misses are. Two in five hundred
rejections were decisions at all; the rest is Twitch deleting broadcasts. The
new rejecting signal — a Valorant stream with none of the lobby in it — has
fired exactly **once** in everything this project has ever scanned. That is
reassuring about the rule and useless as a test of it.

**And a finding that reframes the whole worry.** `yrn#wkmts` resolving to
nothing was never a verdict. Forty-four of its forty-five in-window matches have
`resolve_attempts = 0`: ingested, never resolved, never looked at. Its sixty-three
rejections all belong to the single match that was. "A Radiant player met no
streamers in a fortnight" was not a claim the scanner ever made.

**The base rate, measured 2026-11-21** across eight accounts and 319 matches
(the full table is in the README): of 2,227 lobby-mates, 1,582 produced a
candidate worth weighing and **67 — three per cent — had a candidate whose
broadcast still existed**. Those 67 openings produced 3 confirmed and 8 likely.

`yrn#wkmts` had **six** openings in a fortnight. At the rate the other seven
accounts convert them that is worth about one find, so drawing zero is an
ordinary afternoon rather than evidence of anything. The question "shouldn't a
Radiant player meet somebody" is answered, and the answer is that Twitch
retention, not rank and not name matching, sets the ceiling.

**Those six broadcasts have now been read end to end** (the long form is
*Reading the rejections by hand* in the README), and no false negative came out
of it. `twitch.tv/NeonQuin` gave 157 frames, 42 of them plainly Valorant, and
not one lobby name in 5.9 hours: the rejection was right and the scan's ten
frames reached the same answer. `twitch.tv/nika`, the best candidate for a miss
in the whole database, was playing SMITE 2 for six hours - its single "lobby
name" was `shadow`, the normalised form of `shadow 斬`, matching inside the skin
name *Izanami Shadowstalker*.

What that turned up instead is a collision risk on the *confirming* side: 978
of the 2,460 searchable lobby names (40%) normalise to six characters or fewer,
and plenty of those are ordinary words. `CERTAIN_NAMES = 4` is what keeps it
harmless, and it held - nika scored one and stayed unconfirmed.

The obvious guard, counting a name only on a frame carrying Valorant UI words,
was measured against all 31 confirmed or likely encounters before being written:
it would strip evidence from 8 of them and destroy 2 confirmations outright,
because `looks_like_valorant` misses real Valorant screens. Nothing was changed.

Still open, and smaller than it looked:

- `looks_like_valorant` is a narrow detector. It reads False on a frame showing
  three lobby members and a round number, because its fifteen words are
  gameplay-HUD vocabulary. Anything that gates on it inherits that blind spot -
  including the `other_valorant` rejection, which needs three Valorant frames
  before it fires and will therefore simply not fire rather than fire wrongly.
  Conservative in the right direction, but it should be known.
- Whether a name that normalises to an ordinary word should need more than one
  sighting. The measurement above says the current bar already handles it; this
  is only worth revisiting if a false confirmation ever shows up.

---

## 2. The backend: does it do what it is meant to, and what else should it hold?

**What exists.** One SQLite database per account under `data/`, named for the
Riot ID. `match`, `match_player`, `kill`, `round` and `highlight` are the match;
`twitch_channel`, `twitch_vod`, `alias`, `encounter` and `match_vod_offset` are
the identity work; `frames/` beside them caches stills pulled out of VODs. The
"do not pay twice" policy is `sweep.matches_due`: nothing older than fourteen
days, a re-check of anything under four days old every twenty hours, and five
attempts before a match is left alone.

**Measured 2026-11-21**, what a repeat scan would actually do:

| account | in window | due | settled |
| --- | ---: | ---: | ---: |
| the author's account | 38 | 7 | 31 |
| aliii#2008 | 93 | 30 | 63 |
| yrn#wkmts | 45 | 44 | 1 |

The policy works. That account's seven are the matches under four days old,
which are re-checked because a Twitch VOD can appear after the match it
contains. yrn's
forty-four are due because nothing ever resolved them, which is question 1 and
not this one.

**The question this raises.** Splitting by account makes every account pay again
for the same Twitch lookups. Across the fourteen databases there are **29,536
channel rows but only 19,065 distinct ones — 10,471 duplicate lookups, 35% of
everything stored**, with three channels appearing in eleven of the fourteen.
VODs duplicate less (9%), because a VOD only matters inside one window.

Worth answering, in roughly this order:

- Should `twitch_channel`, `twitch_vod` and `alias` move to one shared database
  while `match` and `encounter` stay per account? The duplicate rate says the
  saving is real; what it costs in write contention with several scans running
  has not been looked at, and `WORKERS = 1` means there is only ever one writer
  today.

  **This now has a price on it.** Bios are read off disk when they are already
  there, which on a re-scan of a known account answers the whole clip pool -
  684 of 684 channels across four real matches, nine `/helix/users` calls down
  to none. A *new* account gets none of that, because its database is empty.
  But the other nine databases between them already hold **64.1%** of
  `d3mur#ari`'s bios, so a shared channel table would hand a first-time scan
  two thirds of its bio lookups before it starts. That is the whole remaining
  benefit of this item on the speed side, and it is now a measured number
  rather than a guess.
- **Can the VODs themselves be kept?** Right now the segments are fetched,
  one frame is taken, and the rest is thrown away. Keeping even a few seconds
  around each moment that matters would make a re-check free, and would make the
  false-negative work in question 1 possible without re-downloading anything
  Twitch may have deleted by then. Measure the disk first: this box has very
  little of it.
- Does the frame cache actually survive a deploy? `app_data:/data` is a named
  Docker volume so it should, but that has never been checked after a real
  restart, and the answer changes what a deploy costs.
- Should stored evidence carry the version of the rules that judged it?
  `restate_verdicts` re-judges every row on every scan because it has no way to
  know which rows are already current. It is cheap, but it is cheap by accident.

---

## 3. Is the Oracle box still the right place for this?

**What the box is.** An Always Free VM: 1/8 OCPU and 952 MB of RAM. One match
costs about 34s there against about 4.7s on a 12-core laptop. That 7× is the
single biggest number in this project and it has caused two wrong diagnoses
already.

**It has now caused a third, and this section is the one that was wrong.**
That 7× was treated as the hardware. Section 6 measures it: most of it was
onnxruntime sizing its thread pool off a core count the shape advertises and
is throttled away from, which costs 6.3x and is now fixed by `CLIPS_CPU`. One
core, told the truth, is worth 36% rather than 7×. **So the question this
section asks should be reopened against a box with `CLIPS_CPU=1` on it
before anything is concluded from the numbers below.**

**What changed.** A repeat scan is now three or four HenrikDev calls and never
waits for a quota window. **Measured 2026-11-21 across eight accounts**, the
API is no longer where the time goes: the author's account checked ten matches
in 157s and yrn#wkmts checked forty-four in 164s, because the floor is the
per-match Twitch
sweep - thousands of bios read before a frame is touched - and what moves the
number past that floor is VOD frames, not matches.

Those bios are now read from disk when they are already there, which on a
re-scan removes them from the floor entirely. The eight-account numbers above
were measured before that and have not been re-taken, so treat them as the
ceiling rather than the current cost.

A hundred matches at that rate is about **six minutes on this machine**, and the
box is roughly seven times slower. So "under five minutes for a hundred" is
close but not yet true, and it will not be the API that gets it there. The
shared-cache question in section 2 looked like the biggest lever on speed, and
measuring it showed it is not: bios are paid for a hundred at a time, so having
them on disk removes about 1.4% of a scan's requests. The listings are the
lever. Asking "does this channel have a broadcast?" was ~80% of the requests a
scan made and ~88% of the answers were no, which `twitch_vod` could not record
because it only holds a row for a channel that *has* one. Writing the absence
down removed 89% of those requests. See *The question nobody was asking* below.
The branch `claude/hungry-kilby-5aa68d` rewrites this section more fully with
the contention measurement that settled the shared-database question.

**What it needs from a host**, which is what rules most of them out: `ffmpeg`
and `yt-dlp` on PATH, onnxruntime for OCR, a persistent disk for the databases
and the frame cache, a process that can run for minutes without being killed,
and roughly a gigabyte of memory.

- **Vercel is the wrong shape.** Serverless functions are capped well below the
  length of a scan and there is no persistent filesystem, and the entire "never
  re-scan what is already known" rule in CLAUDE.md depends on having one. It
  could host the page; it cannot host the scan.
- **Fly.io is the right shape** — persistent volumes, long-running processes, a
  machine with real CPU — and the open questions are what it costs past the free
  allowance, and whether the scan should become a queued worker rather than
  something that happens inside a request.
- **Staying put is a real answer too.** The box is free, it survives reboots
  unattended, and the work above has made the slow part smaller.

**What would settle it**: run a hundred matches end to end on this machine and
on the box, both under the current code, and put the two numbers side by side.
Everything else is speculation about hardware, which is the thing this project
is worst at guessing.

---

## 4. The five-minute budget meets the Twitch bucket

> **Superseded in part, 2026-12-03.** The request count below has since more
> than halved and the bucket is no longer what binds; section 12 has the
> re-measurement. Everything here stands as what was true on 2026-11-22.

**What was asked for:** a hundred matches for a name never scanned before, in
under five minutes.

**What a hundred matches actually costs.** Measured 2026-11-22 on this
machine, `aliii#2008`, 14 days, 96 matches, a cold account database and a
cold frame cache, with the machine's shared Twitch cache in place:

| bucket | calls | thread-seconds |
|---|---|---|
| `twitch.videos` (broadcast listings) | 3,243 | 1,593.1 |
| `ffmpeg` frame extraction | 191 | 203.1 |
| `twitch.clips` | 254 | 108.6 |
| OCR | 115 | 103.7 |
| `henrik.v4/match` | 27 | 97.9 |
| `twitch.search.channels` | 663 | 97.4 |
| **HenrikDev quota sleep** | 37 | **73.0** |
| everything else | 95 | 61.4 |

Wall clock 531.0s. One confirmed and three likely, against one confirmed and
four likely already on disk for that account.

**The constraint is the Twitch bucket, and it is arithmetic.** A Helix app
token carries 800 points a minute - read off `ratelimit-remaining`, which
answers 799 after a single call. The scan above made **4,336 requests**, so
it needs **5.42 minutes of Twitch budget** before a single frame is read.
Nothing about the host, the CPU or the code changes that number. The scan
stalled 89 seconds between match 33 and match 34 for exactly this reason:
eight threads reached the ceiling together and each slept out the same
window.

So **under five minutes for a hundred fresh matches is not reachable at the
present recall**, and the gap is not waste - it is 3,243 broadcast listings,
34 a match, with no batch form of `/helix/videos` to buy them more cheaply.

**Three ways out were measured and three of them failed.**

- *Cache the name searches across scans.* Dead weight. Lobby names do not
  recur between accounts: of `aliii#2008`'s 701 distinct lobby names, 25 (4%)
  appear in any other database on this machine. Within one account it is 1.48
  slots per distinct name and 83% appear exactly once, which the scan-wide
  memory already collects.
- *Raise `MIN_PREFIX_LEN` so fewer channels are candidates.* It cannot go up;
  see section 5, it is already too high.
- *Rule out channels by tier.* `/helix/users` batches a hundred ids and
  carries `broadcaster_type`, and the tier predicts the answer strongly -
  P(has an archive) is 28% for a regular channel, 93% for an affiliate, 96%
  for a partner, and 90% of the channels known to have no archive are
  regular. It is still not safe. Three of the 21 confirmed-or-likely channels
  on record are regular, and the retention argument that would have made it
  lossless does not hold either: 55% of the VODs observed on currently-regular
  channels were more than eight days old when we read them, the oldest by
  3,347 days.

**What is left is overlap, and it is worth about 150 seconds.** The three
costs wait on three different things - HenrikDev at 30 a minute, Twitch at
800 a minute, and the CPU - and the scan used to pay them one after another.
Ingest no longer buys the matches a bulk slice cannot reach before the first
broadcast is opened; they are fetched on a thread while frames are read, and
`resolve_recent`'s `more` hook judges them in the same scan against the same
memory.

**Lowering `MAX_PREFIX_CANDIDATES` was considered and refused.** An earlier
draft of this section priced it wrongly, and the correction is worth keeping
because the mistake is easy to repeat: the cap counts *prefix* candidates
only -- `prefix = not exact and ...` in `channels_worth_listing` -- so a
channel whose login equals the lobby name is never capped however deep in the
list it sits. `Subroza` -> `subroza` is an exact match and cannot be lost
this way. The one detection a cap of 4 actually costs is `reduxx`, which sits
at prefix ordinal 5.

That is not a cheap loss. It takes the reachable confirmed-or-likely
channels from 21 to 19, and counted the other way round -- which is the way
that matters, because what we are choosing is how many streamers to walk
past -- the ten we already miss become twelve. A 20% increase in misses to
buy about 80 seconds is the wrong side of this project's own rule that
speed may not be bought with recall, so the cap stays at 6.

---

## 5. Three confirmations could not be found again today

**What was measured.** Every name/channel tie this project has ever made - 34
of them across nineteen databases - was re-run through the live name search
and `channels_worth_listing`, the predicate that decides which channels are
worth a broadcast listing. Four of the fourteen confirmations come back
unreachable:

| Riot ID | channel | shared prefix |
|---|---|---|
| `vae#100` | `vaerie` | 3 |
| `yay` | `yayster` | 3 |
| `Liv` | `Livvcote` | 3 |
| `Marved` | `marved6` | 6, but not among the hits today |

`MIN_PREFIX_LEN` is 5 and `_prefix_related` requires *both* names to reach
it, so a three-letter Riot ID has no prefix path at all. Those three were
confirmed when the floor was 3. They still show on the page, because an
alias is permanent and Layer 2 hands it back before any of this runs - but
they could not be discovered now. That is 3 of 14 confirmations, and it is
the shape of the answer to "does this miss streamers": yes, and the amount
is measurable.

**Why the floor was raised.** At 3 it tied `NeoN#Rage` to `twitch.tv/NeonQuin`
- a channel that merely begins with those four letters and happened to be
streaming Valorant - and the clip test called it confirmed and wrote the
alias down forever. That was the right fix for the evidence available then.

**What has changed since.** The confirmation bar is no longer the clip test.
It is `CERTAIN_NAMES = 4` lobby names read off a post-game scoreboard, plus
`other_valorant` to withdraw an alias when the frames show Valorant and none
of this lobby in it. That is a far stronger gate than the one NeonQuin
walked through, which is the argument for loosening generation again -
loose generation, strict confirmation.

**Why it is not simply done.** Every extra candidate is a broadcast listing,
and section 4 shows listings are already 3,243 of a hundred-match scan's
4,336 Twitch requests and the reason it cannot fit in five minutes. Lowering
the floor to 3 moves recall and the clock in opposite directions. The honest
statement is that this program's recall ceiling and its wall clock are the
same constraint, and the Twitch bucket sets both.

**What would settle it:** take the three names above, lower the floor to 3 in
a scratch copy, and count both sides - how many extra listings a hundred
matches costs, and whether the scoreboard gate rejects everything the looser
filter lets in. The second half is the one that matters, and `other_valorant`
plus four names on a scoreboard has never yet produced a false confirmation.
---

## 6. What a free host really grants, and which limit binds first

> **Three of this section's conclusions were overturned by deploying to the
> Machine and measuring there. Read section 8 before using any of it.** What
> survives is the thread-oversubscription table and the request counting;
> what does not is the claim that `CLIPS_CPU` helps on Fly, the claim that
> the five-minute stop was a retired trial artefact, and the assumption that
> the deployed box had a shared Twitch cache at all.

The standing answer to this was that the CPU barely matters -- "292 OCR
frames per *entire* scan", so a weak free-tier processor is almost
irrelevant -- and that the deployed box's seven-times-slower scans were
simply an eighth of an OCPU being an eighth of an OCPU. The second half of
that was wrong, and the first half was right for the wrong reason.

### Reading a frame is cheap. Being lied to about the cores is not

Measured 2026-11-22 on this laptop, twenty cached frames an arm, varying
only what onnxruntime is told it may use:

| cores available | threads asked for | seconds a frame |
|---|---|---|
| 12 | 12 | 0.85 |
| 4 | 4 | 1.08 |
| 2 | 2 | 1.28 |
| 1 | 1 | 1.34 |
| 1 | 12 | **8.44** |

Twelve cores buy 1.6x over one, because the detection and recognition models
are small enough to spend their time waiting on memory rather than on
arithmetic. Asking for twelve threads when one core will be granted costs
**6.3x**, because onnxruntime's pool spins while it waits for work and every
thread past the first competes for the core doing something useful. Through
the production `Reader` on eight heavier frames the same gap measured 2.03s
against 19.39s, a factor of 9.5.

The deployed box reads a frame in about 13.2s. That is this, not its share of
a core. `cpu.budget()` and `CLIPS_CPU` exist to say what the host is really
giving us, because nothing reports it.

**It changes nothing about what is read.** 150 frames were read at one thread
and at twelve and the extracted strings compared exactly: zero frames
differed. That matters because thread count can reorder floating-point
reductions, and a recognition confidence landing either side of
`text_score: 0.5` would have made this a change to detection rather than to
speed.

### More processes do not help either

Twelve frames per worker, each worker holding onnxruntime to one thread:

| workers | frames a minute |
|---|---|
| 1 | 41.9 |
| 2 | 60.3 |
| 4 | 66.8 |
| 6 | 71.4 |
| 12 | 67.9 |

The ceiling is about 71 frames a minute and it arrives at six threads however
they are arranged -- six processes of one thread reach the same 0.84s a frame
as one process of twelve. There is no process-level win left to collect, and
running two *scans* at once is worse than useless: the Twitch bucket is one
bucket per client id, so they would halve each other.

### A whole scan on one core

Same account, same fortnight, cold account database, cold frame cache, the
machine's shared Twitch cache seeded, `CLIPS_CPU=1` and an affinity mask of
one core -- so this is a measurement rather than a projection, on the same
silicon as the twelve-core run beside it.

| | 12 cores | 1 core |
|---|---|---|
| wall clock | 310.7s / 91 matches | **417.9s / 90 matches** |
| a match | 3.41s | **4.64s** |
| found | 1 confirmed, 3 likely | **1 confirmed, 3 likely** |
| frames fetched / read | 171 / 103 | 120 / 103 |
| `ocr` | 103 calls, 95.9s | 103 calls, 215.1s |
| `ffmpeg frame` | 171 calls, 172.2s | 120 calls, 236.2s |
| CPU-seconds, Python process | - | **158.8** |

One core costs **36%**, not 7x, and finds the identical four encounters --
including `420cf546`, the one that needs seven agreeing frames. A scan is
network-bound: the Python process burned 158.8 CPU-seconds across 418s of
wall clock, 38% of the one core it had.

**A warning about comparing any two of these runs.** A third cold
twelve-core run, taken an hour later with the thread budget in place, came in
at 323.6s over 90 matches -- 3.59s a match against 3.41s, which looks like a
5% regression and is not one that can be read off these numbers. In that run
`twitch.videos` cost 247.2s of thread time against 723.9s in the first: the
network was three times quicker. Faster listings mean ffmpeg spends less of
its frame waiting on Twitch and more of it decoding, so it competes with the
OCR beside it, and OCR's own per-frame time went from 0.931s to 1.639s with
no code between them that touches it. **Network weather moves these buckets
further than the code does, so nothing here is an A/B.** The one change that
could genuinely have cost an honest host anything -- passing `-threads`
explicitly where there was no lie to correct -- has been confined to
throttled hosts for that reason, which restores the earlier behaviour exactly
on a machine with the cores it claims.

Two honest caveats on that 158.8. `os.times()` on Windows does not report
child processes, so ffmpeg and yt-dlp are outside it -- at the measured
0.81s of single-threaded decode per frame that is roughly another 97s, plus
about 25s of yt-dlp, so **call it 280 CPU-seconds for 90 matches and about
310 for 100**. And the `--shared` flag means the Twitch cache was warm: a
genuinely first-ever scan on a brand-new deployment has 5,500 more listings
to buy, which is a different and much worse number.

### On Fly the budget is CPU-seconds, not wall clock

A shared vCPU is allowed 5ms in every 80ms period -- 6.25% -- and may run at
100% only while spending a burst balance that starts at 5s and holds at most
500s. The balance is pooled across the Machine's vCPUs, so `shared-cpu-2x`
gets 10ms per 80ms rather than two independent allowances. When it empties
the vCPU is held to baseline, a sixteenth of the speed every figure above was
measured at. `performance` sizes have a 100% baseline and no burst balance,
and are barred on the Free plan.

So ~310 CPU-seconds for a hundred matches fits inside 500s of burst, with
margin, and the first scan after an idle period runs at full speed. A second
scan started before the balance has refilled does not, and the docs give no
accrual rate, so **how soon a second scan is safe is unmeasured and is the
one thing worth testing on the real Machine.**

### The money, and the thing that will break first

The Free plan is $5 of usage a month -- three Machines, no `performance`
sizes, volumes up to 5GB. `shared-cpu-1x` with 1GB is $6.70/month run
continuously, so `min_machines_running = 1` is the line that makes this cost
money; the same Machine stopped when idle is $6.70 x uptime/720h, about
$2.23 for eight hours a day. The queue lives in memory and dies with the
Machine, but an idle Machine's queue is empty, so what that trade actually
costs is a cold start.

The deployed volume is 3GB. This machine's frame cache is already **4,429MB
across 6,186 PNGs at 733KB each** -- and the answer read off a frame is a
1,348-byte sidecar, 3,497 of them totalling 4.5MB. The information worth
keeping is a thousandth of what is being kept. A deployed copy that deleted
a frame once its sidecar was written would never fill the disk, and would
give up only the ability to re-read old frames with better logic later. That
is the next thing to go wrong and nothing currently stops it.

### What binds, in order

1. **The Twitch bucket.** 3,511 requests for 90 matches, so about 3,901 for
   a hundred, which is **4.88 minutes of budget at 800 points a minute**
   before anything is read. This is arithmetic and no host changes it.
2. **Overlap.** One core took 418s where its own frame leg floor is about
   215s of OCR, so roughly 180s is work waiting on other work. This is the
   gap worth closing and it is engineering, not hardware.
3. **The CPU.** 310 CPU-seconds against 500s of burst. Fits.
4. **Memory.** Sampled every second through a cold twelve-core scan, the
   whole process group -- Python, ffmpeg, yt-dlp -- peaked at **768MB, of
   which 598MB was the scan process itself**. That is 75% of the 1GB Machine
   and it confirms the `[[vm]]` comment from the other direction: 1GB is
   right and 512MB is not, so the cheaper $3.69/month preset is not an
   option. The deployed configuration asks onnxruntime for one thread
   instead of twelve and keeps one ffmpeg in flight instead of four, so its
   peak must be lower than this -- but that was not measured separately and
   the number above is the one to plan against.

HenrikDev is not on this list. It makes 33 of a scan's 3,544 requests, and
its 49.2s of calls and 42.0s of quota sleep run on the deferred-ingest
thread inside a 418s scan -- fully hidden. **A second Valorant API, or a
second HenrikDev key, would buy approximately zero seconds.** The API that
binds is Twitch, and the only lossless way past it is fewer candidate
channels or a warmer shared cache, not a second client id.

---

## 7. The upside-down check may be costing us names, not just time

`rapidocr`'s default pipeline runs a third model -- `ch_ppocr_mobile_v2.0_cls`
-- over every text crop to decide whether it is rotated 180 degrees, because
its day job is photographs of documents. Valorant's killfeed and scoreboard
are never upside down, so switching it off looked like free CPU.

It is 11% of OCR: 70 frames in 38.9s with `use_angle_cls=False` against 43.7s
with it, taking each arm's best of two passes so a cold engine does not
decide it.

**It also changes what is read on 30 of those 70 frames, and not only for
the worse.** Turning the check off *adds* strings that the check had been
destroying:

| frame | with the check | without it |
|---|---|---|
| `2927070845_5764` | - | `MELEE` |
| `2927104410_6054` | - | `KILLEDBY HUSH` |
| `2926918351_47594` | - | `Total`, `?[35] Family Tree` |
| `2927050378_8897` | `pua gi uoued enno eoq HooyiIvHLA` | `V THAILAcomH bota outra phantom lai ent` |

That last row is the mechanism in one line: the classifier decided a crop was
upside down, flipped it, and recognition returned mirror-writing. A crop the
check mis-flips is a crop whose text is lost, and this program's whole
confirmation rests on reading four lobby names off one frame.

**Why this is not simply done.** It is a change to what is detected, so it is
governed by the rule the rest of this file is about: a saving that alters one
name is not a saving, and `imjustawawffle` once came back as
`imjustawawfle` from a change that looked exactly this harmless. The strings
gained above are HUD words, not lobby names, and the frames where the check
*helps* have not been looked for at all -- only the 30 that differ were
listed, not which direction each one went.

**What would settle it.** `tools/replay_watch.py` replays every broadcast on
record through `watch`'s own sampling order, but it reads the OCR sidecars,
which hold the answers the check produced. So: re-OCR every frame in
`data/frames` with the check off into a second set of sidecars, replay both,
and count confirmations and rejections on each side. 3,497 frames at 0.56s is
about half an hour of CPU, which is cheap for the only question that matters
-- does any verdict move -- and the answer would be worth 11% of every scan
either way.

---

## 8. The Machine was deployed to and measured on, and three of the things this file believed were wrong

Section 6 was written off a laptop and an arithmetic model of Fly. The code
was then deployed to the Machine and run there. Three of its conclusions did
not survive, and one of them was a silent loss of every confirmation.

### `CLIPS_CPU = "1"` does nothing on this Machine, and that is fine

Measured inside the container on `8911330c421e68`:

    os.cpu_count()            1
    len(sched_getaffinity(0)) 1
    grep -c ^processor        1
    /sys/fs/cgroup/cpu.max    absent

So `budget()` returns 1 whether the variable is set or not, and `throttled()`
is False, which means ffmpeg is passed no `-threads` either. The 9.5x measured
in section 6 needs a host that *reports* cores it will not grant. Oracle's
micro shape is that host. A one-vCPU Fly Machine is not: what Fly throttles is
the rate, 5ms in every 80ms, and the count it advertises is honest.

The setting is therefore insurance -- for Oracle, and for any size above
`shared-cpu-1x`, where two advertised vCPUs still share one 10ms slice. It is
not the Fly fix, and section 6 implied it was.

### The Machine is stopped 300 seconds after every start, whatever we do

Five consecutive intervals from its own event log, all `exit_code=0`,
`oom_killed=false`, `requested_stop=true`:

    13:30:53.402 -> 13:35:54.188     300.8s
    13:36:01.273 -> 13:41:01.276     300.0s
    13:41:07.717 -> 13:46:07.727     300.0s
    13:25:47.938 -> 13:30:47.965     300.0s
    12:35:30.060 -> 12:40:30.143     300.1s

Throughout all of it an external `GET /healthz` returned 200 every twenty
seconds, and `min_machines_running = 1` was set. Traffic makes no difference
and neither does the minimum. A timer that lands within a second of 300 five
times is not Fly Proxy's idle sweep, which the docs describe as running "every
few minutes" and stopping a Machine whose load is 0 -- so the comment this
project started with, that the free trial stops a Machine five minutes after
it starts, was right, and section 6's claim that current docs describe no such
cap was wrong. What has not been established is whether a card removes it;
`flyctl` does not report billing, and `fly machine update --autostop=off` was
not run.

**This inverts the five-minute budget.** It is not a target with a failsafe
behind it. It is the hard length of a process up there, and it includes the
app's own start-up. Two scans were killed by it while measuring: a cold
`--fresh --shared` run at 72.5s of its own clock, and a second attempt at 62s.
`CLIPS_UPTIME_LIMIT_S` and `resolve_attempts`/`resolve_finished` are the
mechanism, not insurance, and the comment in fly.toml saying to delete the
first once a card is on the account is now marked as unverified.

### CPU is not what is wrong up there, and now there is a Fly number for it

The aborted cold run, against the laptop pinned to one core over the same
phases (fly1_capped.log; 81 matches against 90, a day apart):

                                   laptop 1 core      Fly shared-cpu-1x
    shared Twitch cache            12.3 MB            none at all
    100 matches listed             17.0s              31.2s
    match 1 checked                20.5s              35.0s
    match 25 checked               49.6s              52.5s
    matches 1 -> 25                29.1s              17.5s
    "Twitch quota nearly spent"    0 in 418s          8 threads at 72.5s

Through the stretch both runs did the same work, the Machine kept pace with
the laptop and beat it. What it ran out of was Twitch. A later run that did
finish -- 61 matches in 179.3s, inside one uptime window -- cost **8.86
CPU-seconds including ffmpeg and yt-dlp**, which is 4.9% of one core, under
even Fly's 6.25% baseline with no burst needed. That run read no frames, so it
is not the whole cost; the laptop's one-core arm burned 158.8 CPU-seconds for
90 matches with OCR, and 158.8 against a 500-second burst balance fits. The
constraint is not the quota. It is that spending it needs more than 300
seconds of Machine.

### A frame costs 1.82s up there, which is this laptop on one core

Eight of the Machine's own cached frames copied somewhere without sidecars and
read through the production `Reader`, first one reported separately because it
carries the model load:

    first frame                3.76s
    seven warm frames          mean 1.82s, min 0.36s, max 2.45s
    engine construction        0.40s

Against 2.03s on this laptop pinned to one core, and 13.2s on the Oracle box.
**The Fly Machine is a one-core laptop, not a tenth of one.** That is the
burst balance being spent -- at the 6.25% baseline these would be around 29s
each -- so it is the honest number for a scan that starts after an idle
stretch and an unknown one for the scan after that. Nothing published says how
fast the balance accrues.

Which makes the arithmetic uncomfortably close. A hundred matches wants about
120 frames, so 218s of OCR, and the laptop's one-core run took 418s in total
for 90 matches with the lookup phase overlapping badly. Fly's lookup phase is
no slower. So a cold hundred is somewhere near 420-470s against a 300-second
Machine -- about one and a half windows, which is why the resume path is the
mechanism rather than a cushion.

It also reprices the ~180 seconds section 6 found a scan spending waiting on
its own other half. That is not a nice-to-have any more: 420s minus 180s is
inside a window and 420s is not.

### The shared Twitch cache had never existed on the box

`/data` held ten account databases and no `twitch.db`, because the copy
running until today predated the shared cache. Every scan the deployed box has
ever run paid full price for listings it had already fetched, which is what
emptied the bucket 72 seconds into the cold run. The finished 61-match run had
1,763 listings already in hand and 665 bios on disk, and no quota sleep at
all, so it is filling now.

A second fault was found on the way: `init_schema` builds the shared tables
from `schema_shared.sql`, and `package-data` listed only `schema.sql`, so no
installed copy could open a database. It survived because the image also
copies the source to /app and `python -m clipsvalorant` from there imports
that complete copy. Fixed, with `tests/test_packaging.py` globbing for the
next one.

### What is still not measured, and cannot be from here

- **100 matches end to end on the Machine.** It does not fit in 300 seconds;
  the laptop's own one-core figure is 418s for 90 and the frame rate up there
  is the same. Measuring it means driving the resume path across several
  windows, which is a different measurement from the one the budget is
  written about.
- **What a frame costs once the burst balance is gone.** Every frame figure
  above was taken on a Machine that had just started. If the baseline really
  is 5ms in 80ms then a drained scan reads a frame in about 29s, which would
  make the second consecutive scan a different program. The accrual rate is
  not documented and was not measured.
- **Whether a card removes the 300-second cap.** The one test that would
  settle it is `--autostop=off`, which also decides whether the $5 allowance
  is enough, so it is a billing decision rather than an experiment.
- **The repeat-username requirement on the Machine.** The run that finished
  re-checked 61 of 81 matches rather than skipping them, because the two
  killed scans left matches attempted and unfinished. A clean repeat needs a
  window where nothing was interrupted.

---

## 9. The gap was half what it looked like, and the rest of it is the bucket

Section 6 put "roughly 180s of a 418s scan is work waiting on other work",
arrived at by subtracting the OCR bucket from the wall clock. That
subtraction hid where the time was. Measured instead from the gaps between
consecutive `match N/90 checked` lines in the same log:

    before the first match line        20.5s   account, ingest, listing
    74 matches that read nothing       59.9s   0.81s each, median 0.80s
    15 matches that opened a VOD      337.2s   11.7s to 66.4s, mean 22.5s
                                      -----
                                      417.6s

**85% of a cold scan is fifteen matches.** The lookup phase is not the
problem and there are no idle threads to speak of: a match with nobody worth
opening costs eight tenths of a second, which is the thread running a match
ahead already doing its job. Inside one of the fifteen: about 2.9s resolving
a playlist, 0.25s fetching an index, and 15-18s of frames.

So the gap worth closing was the playlist resolve - `ytdlp playlist`, 49.5s
over 17 calls, every second of it pure waiting and all of it on the critical
path immediately in front of the frames that need it.

### Why batching it was the wrong instinct

Six real VODs, three ways, measured:

    one yt-dlp process each, serial       13.46s
    one each, six threads                  3.53s
    ONE process given six URLs             4.75s

The parallelism was already right - `prefetch_playlists` does exactly the
middle one - and one process resolving six inputs is *slower*, because it
does them in sequence after saving a single interpreter start. Keying that
batch by yt-dlp's own `%(id)s` also mismatched the input ids on five of six.

`open_broadcasts` batches within a lobby, and that buys nothing, because a
lobby almost never has two broadcasts worth opening: 17 across 90 matches.
There is nothing to batch it *with*. The only way to stop paying is to pay
earlier.

### Why depth one rarely gets a window

Warming one match ahead gives a window equal to the previous match's
duration. The heavy matches are not spread out:

    cold scan, 90 matches: heavy at 12, 26, 34, 35, 36, 48, 65, 66, 67,
                           70, 81, 82, 87, 88, 89
    windows before each:   0.4, 0.3, 0.9, 31.9, 18.4, 0.6, 0.7, 12.7,
                           25.5, 0.6, 1.9, 12.1, 1.0, 19.9, 18.4

Seven of fifteen follow another heavy match and have twenty or thirty seconds
to hide a resolve in. **Eight follow a match that cost half a second.** On
the two runs measured today it was three of ten. So depth one can recover
about a third of the 49.5s and no more, which is why the A/B could not see
it: 5% against a run-to-run variance of 10%.

That argument is sound and it is what motivated looking further ahead. The
reason looking further ahead is still the wrong move has nothing to do with
the sequence - see below.

### What the A/B did and did not settle

Three arms, NEW/OLD/NEW, one core, `CLIPS_CPU=1`, `--fresh --shared` so every
arm starts at identical cache warmth:

    arm    wall    sleep   heavy   s in heavy   per heavy   frames   found
    new1  265.3s   43.0s     10       193.3s      19.33s      68     1c 1l
    old1  277.8s    0.0s     11       214.6s      19.51s      73     1c 1l
    new2  258.5s   50.0s      9       192.7s      21.41s      65     1c 1l

**Settled: the finds are identical.** One confirmed and one likely on all
three arms, which is what this change is allowed to cost and does not.

**Not settled: the speed.** The arms did not do equal work - 65, 68 and 73
frames, 11, 12 and 13 playlists - and the two new arms happened to spend 43
and 50 seconds asleep on HenrikDev's quota where the old arm spent none.
Normalised per heavy match the new arms are 19.33s and 21.41s against the
old arm's 19.51s: the same code varies more between runs than the change is
worth. The wall-clock column is not evidence and is not being claimed.

### So the mechanism was measured instead

Timing could not see a 2.4s change through a 19s variance, so the question
was asked as a count instead: for every broadcast the scan opens, was its
playlist already in hand when the match asked for it? That is a boolean per
broadcast with no noise in it.

That last sentence is wrong, and a third run is what showed it. The count has
no *timing* noise in it, which is not the same thing: how many broadcasts a
scan opens at all depends on which VODs still exist when it runs, and that
moves between runs by more than the change does.

Reading the instrument's own output needs one piece of the code. A
`playlist` call on the match loop is `open_broadcasts` finding exactly one
VOD left to resolve and doing it inline, because `prefetch_playlists`
short-circuits at a single VOD; the hits are `inspect` asking again
afterwards. So warming cannot turn a miss into a hit - warm the VOD first
and `wanted` comes back empty, so the call never happens. **The hit count is
the control and the miss count is the signal.**

    depth   opened   already in hand   paid inline   warmed   wasted
      1        32              25              7           8*      -
      6        28              25              3          10*      -
      1        25              21              4          10       0

    * a lower bound; see the note on `vods N calls` below

The first two rows were measured first and read as "four matches stopped
paying a serial resolve, about 11s of critical path, exactly as designed".
Then depth one was run again and paid inline for **four**. So depth one
alone spans 7 and 4, and depth six's 3 sits inside that spread rather than
below it. **The mechanism gain is real in direction and unmeasured in size**
- one run an arm cannot separate 3 from 4, and the arms did not open the
same number of broadcasts (32, 28, 25) because VOD availability moved
underneath them.

What the third run does settle is the cost, which nothing had counted:
**every one of the 10 broadcasts the warmer speculated on was asked for
later, so depth-one warming wastes nothing at all.** No yt-dlp process and
no Twitch round trip is spent on a guess that was wrong. That is what makes
depth one worth keeping on a scan that may not get slower - not a saving
anybody has measured, but a cost of zero.

### And depth six lost anyway

    depth   wall     twitch.videos        twitch quota pauses
      1    265.3s   2234 calls / 217.0s          0
      1    258.5s   2205 calls / 212.9s          0
      0    277.8s   2231 calls / 215.6s          0
      6    290.0s   2208 calls / 443.0s          4

**Same requests, twice the waiting.** 2,208 calls against 2,234, and the
listing bucket's thread-time went from 217s to 443s - 152.7% of a wall clock
it used to be 82% of. Four pauses, two of them 58s, the first 36.4s into the
scan, before the scan had properly started. 290.0s is the slowest arm
measured on this machine, against a depth-one spread of 258.5s to 277.8s.

The constant's comment had argued that looking further ahead "costs almost
nothing in extra requests because both halves are already cached". That was
true and beside the point. The request *count* barely moved. What moved was
the *rate*: listings are 80% of a scan's requests and already run at about
725 points a minute against a bucket of 800, so a scan has about 9% of
headroom and spends it as it goes. Warming six matches ahead does not create
requests, it bunches the ones there are, and a bucket does not care that you
were frugal earlier.

So this file's **"count requests, not items" has a sibling: count the rate,
not the total.** Moving work earlier is free only on a resource with slack,
and the Twitch bucket has almost none.

This is not a tuning question with a better number hiding in it. Every depth
above one pulls listings forward, and that is the one thing there is no room
for. The lookahead stays at one match - and on the numbers above, what depth
six was buying may have been a single broadcast.

### What is still open here

- **The ceiling is the Twitch listing bucket, and nobody has attacked it.**
  2,208 calls over 80 matches is 27.6 a match and 80% of everything the scan
  asks for, and it is what made depth six fail. `twitch_no_archive` already
  removed 89% of listing requests in one measurement, and this is what is
  left after it. *Fewer* listings is the one lever here that is not spent;
  *earlier* listings is now measured to be a loss.
- **Depth one's own value is still unproven, and now known to be free.** The
  A/B could not separate it from noise, and the count compares depth one
  with depth six, never with no warming at all, so the 4-to-7 it pays inline
  has no baseline beside it. Its waste is measured and is zero. A depth-zero
  arm of the same count would settle the saving, and wants more than one run
  an arm, because depth one varied by three broadcasts against itself.
- **`vods N calls` in the instrument is a lower bound, not a total.** A warm
  batch of one resolves inline on the warming thread; a batch of two or more
  goes to a pool whose thread name is indistinguishable from the per-match
  frame pool. `warm_hits2.py` counts the decision instead of the thread, and
  also prints the waste - a VOD the warmer resolved that no match ever asked
  for, which nothing has ever counted.
- **This does not reach five minutes on its own.** The whole playlist leg is
  49.5s of 418, or about 45s of today's 265. What remains is frames, and on
  one core the OCR engine is the scan. The only lossless lever anyone has
  found there is section 7's upside-down check, and it changes the text on 30
  of 70 frames in both directions, so it needs the replay rather than a flag.

---

## 10. The host's timer is survivable, and the scan no longer dies with it

> **Fly is no longer a host for this account, as of 2026-11-28.** The trial
> has ended, so `flyctl status`, `flyctl apps list` and any deploy answer
> "trial has ended, please add a credit card"; `flyctl releases` still reads
> and says the last one was v10 on 2026-11-23, and `clipsvalorant.fly.dev`
> does not answer at all. **The deployed copy is the Oracle box, which is
> what the deploy instructions in CLAUDE.md already describe.** None of the
> measurements below are withdrawn - they are why the resume work exists,
> and they still describe what `shared-cpu-1x` does - but nothing here can
> be re-measured without a card, which is a bill and not a config change.
>
> The work this section describes is not Fly-specific and keeps its value:
> what it survives is *the process going away mid-scan*, which on Oracle is
> a deploy, a restart, an OOM kill or a reboot. Oracle has no five-minute
> timer, so `CLIPS_UPTIME_LIMIT_S` is unset there and the countdown banner
> simply does not appear.

**What was asked for:** the five-minute stop had to be survived rather than
fitted inside. Section 8 measured it and explicitly left open whether a card
removed it; this section used to cite section 8 for the claim that one did not,
which section 8 never made. Fly's own log line said a card lifted it, and the
trial it belonged to has since been replaced (CLAUDE.md, *Deploying*). None of
that changes the work below, which is about the process going away mid-scan
whatever takes it away.

**What already worked.** Every match commits as it finishes, and the two
attempt counters were built for exactly this: `resolve_finished` with
`MAX_ATTEMPTS = 5` for looks that reached the end, and `resolve_attempts`
with the deliberately weaker `MAX_STARTS = 12` for starts, whose comment
already named "a host that stops the app on a five-minute timer". The
browser also remembered the scan in `localStorage` and offered to pick it up.

**What did not.** The offer needed a person to click it, once per
interruption, and the queue - including the scan that was running - was in
memory. So a scan survived only if somebody was watching and pressed the
button.

### A dead man's switch, not a heartbeat

`scan_in_flight` in the shared database is written when a scan starts and
deleted when it ends. A row still there is a scan whose process did not
reach the end, and it carries what it takes to ask the same question again.
On the next boot that scan is queued again **under the same ticket**, which
is the part that matters: the browser polls one ticket every 900ms, so the
page the scan vanished from simply carries on. Recovery runs inside
`Queue.__init__`, and the queue is built by the first request that touches
it - which is the browser's own poll, the same request that woke the Machine
- so by the time that poll is answered the scan is already running again.

Nothing updates the row while the scan runs, so there is nothing to keep up
to date and nothing to get wrong.

**It rests on the workers being daemon threads, and that was measured rather
than assumed.** A daemon thread's `finally` does not run at interpreter
shutdown - CPython freezes the thread instead of unwinding it - so the
`finally` that deletes the row does not get to run on the way out. This is
not a detail: Fly's stop is *graceful*, `exit_code=0 requested_stop=true`,
so a non-daemon worker would tidy the row away on every stop and resuming
would quietly never happen on the one host it exists for. There is a test
pinning the threads as daemons and saying why.

### Measured: three hard kills against one clean run

`aliii#2008`, 14 days, competitive, one core, a fresh account database and
the machine's Twitch cache copied in. The interrupted arm is real child
processes killed with no warning every 90 seconds - harsher than the host,
which at least exits cleanly.

    arm                 matches  resolved  starts  conf  likely  rejected   wall
    one clean run            92        92      92     0       0      2845  244.2s
    killed 3x at 90s         92        92      93     0       0      2833  276.8s

**All 92 matches resolved either way, and 93 starts against 92 matches** -
one repeated match in total across three kills, which is the attempt being
recorded before the work rather than after. The 13% on the wall clock is
three extra boots and three extra account lookups, and it buys a scan that
finishes at all.

### Two things the measurement found that the design had wrong

**A hard kill leaves a journal that a read-only connection may not replay.**
Window 2 of the interrupted arm could not be counted at all: `disk I/O
error`. The progress guard - the rule that refuses to revive a scan whose
last window finished nothing - reads a count of the account's matches, and
reading that failure as a count of zero would have made a scan that had got
through half its matches look exactly like one that had got nowhere. So the
guard would have thrown away the working scans and kept only the hopeless
ones. `progress` is nullable and the null means "could not count", which is
the same rule as `_prefetch_videos` keeping an error string rather than
dropping it: *we could not look* and *there was nothing there* never
collapse into each other.

**`db.connect` attaches the shared database without applying the schema to
it.** The claim uses `db.session` instead, because on a box whose shared
cache predates this table - which is every box - the first claim would have
failed silently and resuming would simply never have happened. 6-8ms,
idempotent, once per scan.

### What is still open here

- **An interrupted scan does not lose a find. The find is a coin flip, and
  the coin is Twitch's search ordering.** This was written down the other
  way round first, so the refutation is kept with it. The `aliii#2008` arms
  above had nothing to lose - that window has no live broadcast left in it -
  so it was re-run on `d3mur#ari`, which does. Five runs, alternating, same
  day, same machine:

      clean  20:20   1 confirmed, 1 likely   kazuhira323, pard0nval
      killed 20:26   1 confirmed, 0 likely   kazuhira323
      killed 20:33   1 confirmed, 0 likely   kazuhira323
      killed 20:41   1 confirmed, 0 likely   kazuhira323
      clean  20:43   1 confirmed, 1 likely   kazuhira323, pard0nval

  All five resolved 57 of 57 matches, and the clean/killed split looked
  conclusive. It is not: a sixth run, *killed* and logging durably, found
  `kazuhira323` confirmed and `pard0nval` not, and asked for `pard0nval`'s
  broadcast listing exactly **zero times** out of 1,299 `/helix/videos`
  requests, with no failed listing anywhere in the log. It never asked,
  because `pard0nval` was never a candidate: the eight rows that run wrote
  for `pard0N` are `pard0ne`, `pard0nee`, `pard0n_alfa`, `pard0ned`,
  `pard0nmysoul`, `pard0nche`, `pard0n`, `pard0n_`. The channel that gets
  the find is not in the list.

  `pard0N` has **37 prefix candidates** and `MAX_PREFIX_CANDIDATES` is 6.
  `pard0nval` sits on the boundary, and Twitch's ordering moves it across:
  ten identical searches 15s apart gave prefix ranks 1, 6, 7, 7, 7, 7, 7, 6,
  6, 7 - **listed in 4 of 10, mean rank 6.1 against a cap of 6**. Two clean
  runs finding it and three killed runs not finding it is what a 40% coin
  flip looks like over five tries. Section 11 is what to do about that; the
  resume work is not implicated.

  Two other explanations were measured and refused on the way, kept because
  each looked right:

  - *The killed arm doing more Twitch work and tripping a limit.* Against
    the same seed, with both arms finished, they are the same: the clean arm
    added 1,103 no-archive notes, 786 VOD rows and 1,976 channels, the
    killed arm 1,105, 856 and 1,989. (An earlier reading of this said the
    killed arm did twelve times the work. That was an artefact of comparing
    a finished arm against one still running, because the harness wipes and
    reuses the control directory.)
  - *The warm path persisting less than the synchronous one.* It does not;
    `Lookups.write_down` writes the note and the VOD rows exactly as
    `_prefetch_videos` does.

  And one measurement that was correct and still misled, which is the
  lesson worth keeping: ranking churn was *sampled twelve times over two
  minutes* and gave rank 4 in 12 of 12 with an identical top six, so it was
  written off. Two minutes is the wrong timescale. The thing that separates
  two arms of an experiment is the gap *between* the runs, and that is where
  this order moves. **Sample a suspected nuisance variable over the interval
  that separates the arms, not over the interval that is convenient.**
- **Resuming needs the page left open.** `/healthz` deliberately answers
  without touching the queue, so a health probe does not resume anything,
  and a stopped Machine is not woken by one anyway. The browser's poll is
  what wakes the box and triggers recovery, which is why the countdown now
  says to leave the page open. A scan whose tab is closed is forgotten after
  `RESUME_FRESH_S`, which is the intended behaviour - nobody is waiting for
  it - but it does mean this is not an unattended scanner.
- **A deploy mid-scan now resumes the scan.** Mostly what you want, and
  worth knowing when it is not: restarting the app to stop a runaway scan no
  longer stops it.

## 11. The prefix cap is a lottery, and the ticket is already in the response

Chasing the find above turned up something worth more than the find. Layer 1
searches Twitch for a player's name and keeps the near-misses as candidates,
capped at `MAX_PREFIX_CANDIDATES = 6`, in the order Twitch returned them. The
comment in `resolve_match` states the assumption out loud - "Twitch returns
search results by relevance, so the first few near-misses are the plausible
ones" - and measured against the finds this project has actually made, it is
false.

Seven of the thirty-one confirmed-or-likely encounters on disk (19 databases,
16,986 encounters) were reached through a prefix path. Asked today where each
sits among its own name's prefix candidates:

    riot name           channel                 cands  rank   in cap
    CocaPup             cocapuppy                   4     1   yes
    Marved              marved6                    39    15   NO
    GeneralSteak        generalsteakt               8     2   yes
    pard0N              pard0nval                  37     7   NO
    HENKYY              henkyyyval                 38     5   yes
    reduxx              reduxxval                  34     7   NO
    NonChalantHooper    nonchalanthooper_val       10     2   yes

**Four of seven are inside the cap; three are outside it.** Those three were
found because the order happened to differ on the day, which for `pard0nval`
is a 40% chance and for `marved6` - rank 15 of 39, a *confirmed* find on a
pro account - is worse. In the terms that matter: three of the thirty-one
finds this project has ever made are sitting behind a gate that is shut right
now.

The fix costs nothing, because the discriminator is already in the response
we pay for. `/helix/search/channels` returns `game_name` on every hit. Of
`pard0N`'s 37 prefix candidates exactly two say VALORANT, and one of them is
`pard0nval`. Sorting prefix candidates so that the VALORANT hits come first,
*then* applying the same cap of 6, puts all seven finds inside it:

    inside the cap: 4 of 7 now, 7 of 7 reordered

Same cap, same number of listings, same number of requests - only a better
choice of which six. Four of the seven channels end in `val`, which is the
same signal by another route, but `game_name` catches `marved6` and
`generalsteakt` as well and needs no guesswork about suffixes.

Three things to get right when this is built:

- **Promote, never filter.** `game_name` is empty on 27 of `pard0N`'s 39
  hits. Dropping the candidates that do not say VALORANT would be
  `looks_like_valorant` again - gating evidence on a signal that is silent
  for most real cases. Reorder; keep Twitch's order among the rest.
- **Both copies, or neither.** The cap is written twice, in
  `channels_worth_listing` and inline in `resolve_match`, and
  `channels_worth_listing`'s own docstring says why a drifting copy is
  invisible: the prefetcher would warm the wrong listings and the scan would
  just be mysteriously slower.
- **It cannot lower the bar, but it can cost frames.** Listing a channel only
  lets it be *checked*; confirmation still needs `CERTAIN_NAMES = 4` names
  off frames, so reordering cannot manufacture a verdict. What it can do is
  swap six candidates with no broadcast for six with one, and a broadcast is
  frames. That is the thing to measure against an empty cache, per *A warm
  frame cache hides the cost of moving a frame*.

Not attempted. The measurements above are all from `scratchpad` scripts
(`rank_the_finds.py`, `coin_flip.py`, `hit_fields.py`) and no code in the
repository has changed.

## 12. Two matches at once, the hundred it was measured on, and where five minutes now stands

Measured and shipped: resolving two matches at a time takes 20.2% off the
resolve phase of a 40-match scan and buys no extra Twitch requests. The
measurement, the eight arms and the two double-buys it exposed are in
*Two matches at once* in the README. Two of the three things it left open
have since been measured; the one that replaced them is the interesting one.

**Settled: two is the right width.** Three and four were argued against from
the reader division and are now measured against it, seven arms on
`canezerra#0114`. A frame costs 2.22s at width 2, 2.71s at width 3 and 3.50s
at width 4 — 58% more — because four watchers on this laptop hold one engine
each where two hold two. Watch thread-time climbs 334s to 660s while the
resolve phase falls 289s to 274s, so the extra parallelism is spent almost
entirely on paying for slower frames. `cpu.MAX_MATCHES` stays at 2. The found
set was identical at every width, 12 confirmed and 8 likely over the same 100
matches, and so was the request count, which says the in-flight claims hold at
four threads as well as two.

**Settled: section 4's conclusion no longer follows.** That section priced a
hundred fresh matches at 4,336 Twitch requests, which is 5.42 minutes of an
800-point bucket before a frame is read, and concluded five minutes was
arithmetically out of reach. Re-measured on 2026-12-03 it is **2,458-2,478
requests, 3.10 minutes of budget**, and the HenrikDev quota sleep that cost
73.0s costs 3.0s. The bucket is no longer what binds. Section 4's numbers
stand as what was true on 2026-11-22 and should not be quoted as current.

**Settled, and it was not an overlap: ingest was nine round trips in a row.**
Instrumented rather than assumed, 74% of ingest is `_bulk_slices` — one
`/v4/matches` call per map, eight or nine in a fortnight, bought one after
another. They are independent, because the map filter is applied before the
ten are counted, so a slice answers for its own map and nothing else. Bought
together, the slices' own thread time against the wall says what the serial
loop was paying: 101.56s against 41.79s on a slow HenrikDev minute, 17.25s
against 3.21s on a quick one. Ingest falls from a mean of 29.6s to 19.9s, and
to 5.6s and 7.2s on the arms where the API was healthy. HenrikDev was asked
exactly 30 times in all nine arms, 12 in the front half, with no quota wait on
any slice thread.

Nothing was left worth overlapping with the resolve. What remains in front of
it is the account lookup that corrects the region and one listing page — three
round trips — and `IngestReport.complete` has to be answered before `web.py`
can say what the scan is doing at all, so the caution this section used to
carry is moot rather than discharged. The expensive half of ingest already
runs concurrently with the resolve, and has since the deferred fetch was
written.

**Still open: resolve is 289s, and that is now the whole budget.** Two arms of
three came in under five minutes, at 294.8s and 297.1s, and the third was
344.4s on a minute when a HenrikDev call averaged 10.2s instead of 1.7s.
Concurrency divides that latency and cannot remove it. So a hundred matches is
about 295s when the API is healthy, which is a hair under rather than
comfortably inside, and every remaining second is frames: 410 of them at 2.22s
each of CPU. Going after that means reading fewer frames or reading them
faster, and the first is an argument about evidence rather than about speed —
*A frame budget may be reordered but not enlarged* in CLAUDE.md, and *Reading
the rejections by hand* in the README, are where that argument lives. Reading
them faster was then measured end to end, and section 13 is what it found.

**Untouched: both hosts.** `cpu.matches()` is capped at the reader width, so a
host granted one core returns 1 and runs `_resolve_serially` — the old loop,
unchanged. That is both of them: a Fly `shared-cpu-1x` Machine reports one core
honestly, so the overlap does nothing on the target either, and Oracle's micro
is a tenth of one. Everything in this section is a laptop number. A frame is
2.22s here, 1.82s on the Machine and about 13.2s on the micro, so Fly is where
five minutes is arguable at all — section 8 puts a cold hundred up there at
420-470s against a 300-second window, and section 10 is why a scan survives
crossing one.

## 13. A frame has no safe lever left, and finding that out found something worse

Measured 2026-12-03, after section 12 left the whole remaining budget as 410
frames at 2.22s each. The full workings are in *Reading a frame faster: four
dead ends and a cliff* in the README; this is what is settled and what it
opened.

**Settled: the cost is recognition, and recognition is width.** A frame is
17.5% detection, 76.4% recognition and about 1% rapidocr's own Python around
it. Recognition tracks total crop width, not the number of boxes — r = +0.973
against aspect against +0.858 against the count — so every plan that starts
"recognise fewer boxes" is answering the wrong question, merging adjacent
boxes costs more rather than less, and the only boxes worth skipping would be
wide ones.

**Settled: no box can be skipped safely.** Over 114,380 boxes on 4,106 frames
against 4,477 lobby names, name-bearing boxes are spread across every region
of the frame, are indistinguishable by height, and are *wider* than average,
so a width cut hits them first. The model is not a lever either: the 6,625
Chinese classes are 0.9% of kernel time, the memory arena 1.06x, and
`enable_mem_pattern` off is 20.2% slower. These are all negative results and
they are worth having written down, because each of them looks obviously
right until it is measured.

**Settled, and rejected on effectiveness: the shape ladder.** rapidocr pads
each recognition batch to `48 * max_wh_ratio`, which has no ceiling, so 127 of
149 batches were a tensor shape onnxruntime had not seen and had to plan for.
Rounding the padded width up to a ladder is **22.9% off OCR** — 1.149s a frame
to 0.886s over 120 frames, about 107s of CPU across the 410 frames a hundred
matches reads, though what that is on the clock was never measured and is less,
since two matches already run at once. It moves no pixel, which a one-pixel
ladder confirms over 1,095 name-sized strings, none lost and none gained.
Replayed through the real `watch` and the real verdict rules over all 104
broadcasts on disk, it flipped `twitch.tv/redefy` from a stored `confirmed`
to a rejection, on one box on one frame. A 1-in-104 lost confirmation is not
a trade this project makes, so it was not committed. The patch and its
contract tests exist and were thrown away deliberately; the reasoning is in
CLAUDE.md under *Reading a frame faster has no safe lever left*.

**Open, and more interesting than the ladder: `other_valorant` is decided by
one early box.** It rejects on five frames, three of them Valorant, and no
lobby name — and `redefy` passes that test today only because `batman` is read
on its first frame. Nothing about that box is robust. Nobody has counted how
many of the stored confirmations sit one marginal read from rejection, and
until somebody does, the rule's measured safety record — *Reading the
rejections by hand* in the README — is a statement about the reads that
happened rather than about the rule itself.

**Open: where the remaining 289s comes from, now that it is not the frame.**
Ingest is answered, the Twitch bucket is answered, the overlap is shipped and
the frame is closed. What is left is reading *fewer* frames, which is an
argument about evidence and not about speed, or a machine that reads one
faster than 2.22s. The second is section 8's territory. The target
reads a frame in 1.82s rather than the micro's 13.2s, so the question on Fly is
the 300-second window rather than the frame.
