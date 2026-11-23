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


def budget() -> int:
    """Threads worth spending on one piece of work at a time."""
    raw = os.environ.get(_VAR, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return max(1, os.cpu_count() or 1)
