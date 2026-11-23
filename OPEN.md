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
| razor#d4c | 38 | 7 | 31 |
| aliii#2008 | 93 | 30 | 63 |
| yrn#wkmts | 45 | 44 | 1 |

The policy works. razor's seven are the matches under four days old, which are
re-checked because a Twitch VOD can appear after the match it contains. yrn's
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
API is no longer where the time goes: razor#d4c checked ten matches in 157s and
yrn#wkmts checked forty-four in 164s, because the floor is the per-match Twitch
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
