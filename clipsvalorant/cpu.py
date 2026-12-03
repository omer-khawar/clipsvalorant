"""How much CPU this machine will really give us, which is not its core count.

Both hosts this has run on lie about it, in opposite directions. An Oracle
micro instance reports its vCPUs and is then throttled to an eighth of one. A
Fly shared Machine reports one vCPU honestly but is allowed 6.25% of it -
5ms in every 80ms - once a burst balance of at most 500 seconds has drained,
and the balance is pooled across a Machine's vCPUs, so asking for two of them
does not double anything. Nothing in the environment announces either number.

The two libraries that decide a scan's wall clock both size their thread
pools off the core count and believe what they are told. Measured here, same
laptop, twenty cached frames an arm, onnxruntime's thread count varied:

    12 cores, 12 threads     0.85s a frame
     4 cores,  4 threads     1.08s
     2 cores,  2 threads     1.28s
     1 core,   1 thread      1.34s
     1 core,  12 threads     8.44s

Reading a frame barely wants a second core - twelve of them buy 1.6x, because
the model is small enough to be waiting on memory rather than arithmetic - but
asking for twelve when one will be granted costs 6.3x. onnxruntime's pool
spins while it waits for work, so every thread past the first is a thread
competing for the core the useful one needs.

That is the whole reason this module exists. The number is not a tuning knob,
it is the difference between 1.34 and 8.44, and it cannot be guessed from the
machine: `CLIPS_CPU` is how the host is told to say what it is really giving
us. Set it to 1 on a shared or throttled instance whatever `nproc` claims.
"""

from __future__ import annotations

import os

# What a host that has not been told is assumed to be: honest. A developer
# machine is, and so is a Fly Machine's vCPU count - it is only the *rate*
# that is throttled there, which no API reports.
_VAR = "CLIPS_CPU"

# How many matches may be resolved at once, when the default is not wanted.
_MATCHES_VAR = "CLIPS_MATCHES"


def budget() -> int:
    """Threads worth spending on one piece of work at a time."""
    raw = os.environ.get(_VAR, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return max(1, os.cpu_count() or 1)


# The most frames to read at once, whatever the machine. Two measurements
# fence this in from either side and they meet at four.
#
# Throughput, on this twelve-core laptop over the same 48 cached frames
# (`tools/ocr_parallel.py`, byte-identical output in every arm): one reader
# with twelve threads 0.66 frames a second, two with six 1.01, **four with
# three 1.15**, twelve with one 1.02. Past four the readers start competing
# rather than sharing, and the model is small enough that the last thread was
# never worth much anyway.
#
# Waste, from the other direction. `watch` stops the moment the answer is in,
# and frames already in flight when it stops are frames nobody reads. Priced
# over the 114 watched candidates on disk, as a flat group: two cost 1.6%
# more frames, three 1.9%, four 3.5%, five 5.0%, ten 11.3%. Those are upper
# bounds and `watch.width_now` spends most of them back by never reading
# past the next point a decision could be taken, but they are the reason the
# ceiling is here at all: a reader that cannot pay for itself in throughput
# is still buying frames.
MAX_READERS = 4


def readers() -> tuple[int, int]:
    """How many frames to read at once, and the threads to give each reader.

    Halving is the shape, not a guess at it: the table above says the gain is
    in having several readers rather than in any one of them being wide, and
    two threads apiece is where a reader stops being obviously starved. The
    important case is the small one. A host that says it has a single core -
    the micro once `CLIPS_CPU` tells the truth, and a Fly Machine either way -
    gets one reader with one thread, which is exactly what it did before any
    of this existed, so there is nothing new to go wrong there.
    """
    have = budget()
    workers = max(1, min(MAX_READERS, have // 2))
    return workers, max(1, have // workers)


# The most matches to resolve at once. Two rather than four because what
# gets divided is the readers: a scan builds one set of OCR engines, and
# overlapping matches partitions that set rather than adding to it. Four
# matches on this laptop would be four watchers holding one engine each,
# which is the "1 core, 12 threads" row above read backwards - the engines
# stop helping each other inside a candidate and start waiting on four
# different VODs.
#
# The reason to overlap at all is dead time, not throughput. Measured on
# `tonza#yxa`, 61 matches on this laptop: the median match costs 0.94s and
# the slowest twenty carry 90% of the scan, while ffmpeg and OCR together
# kept only 1.93 of twelve cores busy. For most of a scan the readers have
# nothing to do, and two matches in flight is what feeds them without
# halving what a heavy candidate gets.
MAX_MATCHES = 2


def matches() -> int:
    """How many matches to resolve at once.

    Bounded by the reader width and never above it, because a match that
    cannot be handed an engine of its own is a match queueing for somebody
    else's. A host granted one core reads one frame at a time and therefore
    resolves one match at a time - which is exactly what it did before any
    of this existed, and is the property that matters on the deployed box.

    `CLIPS_MATCHES` pins it. That exists for two reasons and both are worth
    the variable: it is how the two arms of an A/B can be the same binary
    with one knob between them rather than two checkouts, and it is how a
    host that turns out to dislike the overlap is told to stop doing it
    without a deploy.
    """
    raw = os.environ.get(_MATCHES_VAR, "").strip()
    wide, _ = readers()
    if raw.isdigit() and int(raw) > 0:
        return max(1, min(int(raw), wide))
    return max(1, min(MAX_MATCHES, wide))


def throttled() -> bool:
    """Is this host granting us less than it advertises?

    The distinction earns its place because the two libraries are not alike.
    onnxruntime has to be told the number either way - its own default is the
    core count, which is the thing being corrected - but ffmpeg's default is
    to work the number out itself, and it is better at that than we are.

    Measured the hard way: a cold twelve-core scan with `-threads 12` passed
    explicitly read a frame in 1.639s against 0.931s for one that left ffmpeg
    alone. Those two runs had wildly different network weather - the broadcast
    listings were three times quicker in the second - so the comparison does
    not settle anything by itself, which is exactly why the override is now
    confined to the case it was written for. On a host that is honest about
    its cores there is no lie to correct, so nothing is passed and nothing can
    regress.
    """
    return budget() < max(1, os.cpu_count() or 1)
