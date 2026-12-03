"""Run one real scan the way the web page runs it, and account for the seconds.

Every number this prints is wall clock measured around the shipped code. The
phases are not estimates: each wrapper records how long the call it wraps was
inside, so the sum of the parts can be compared against the total and whatever
is left over is named as unaccounted rather than quietly dropped.

The setup is deliberately the production shape. A database of its own, so the
account is genuinely never-seen, beside the shared `twitch.db` and the shared
frame cache that a real box would already have warm - a fresh user's streamers
are different channels, so almost every frame is still a cold fetch, but the
channel notes a hundred earlier scans earned are there, as they would be.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipsvalorant import (calibrate, henrik, resolve, twitch, vision,  # noqa: E402
                           vod, watch as watch_mod, web)
from clipsvalorant.config import load_config  # noqa: E402

LOCK = threading.Lock()
COUNT: Counter = Counter()
SECONDS: Counter = Counter()


# Which thread a call ran on decides whether it is on the critical path at
# all: the scan waits for the main thread and for a match worker, and never
# waits for the warmer, the vodder or the clipper, so a second on one is not
# a second on the other.
def _where() -> str:
    name = threading.current_thread().name
    if name.startswith("warm"):
        return "warmer"
    if name.startswith("vods"):
        return "vodder"
    if name.startswith("clips"):
        return "clipper"
    if name.startswith("ingest-rest"):
        return "ingest-rest"
    # The slice threads ARE ingest: the main thread is inside
    # `_bulk_slices` waiting for all of them, so their calls belong to the
    # phase rather than to an anonymous pool.
    if name.startswith("slice"):
        return "slice"
    # A match worker IS the critical path - the scan waits for it exactly as
    # it waits for the main thread - so it must not be counted as an
    # anonymous pool thread. Unnamed, a scan with matches overlapping
    # reported one Twitch call on `main` and 2,304 on `pool`, which reads as
    # a program that waits for nothing.
    if name.startswith("match"):
        return "match"
    if name == "MainThread":
        return "main"
    return "pool"


def timed(name: str, fn):
    def wrapper(*args, **kwargs):
        begun = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            spent = time.perf_counter() - begun
            key = f"{name}@{_where()}"
            with LOCK:
                COUNT[key] += 1
                SECONDS[key] += spent
    return wrapper


def install() -> None:
    henrik.HenrikClient._get = timed("henrik_get", henrik.HenrikClient._get)
    henrik.HenrikClient._wait_for_quota = timed(
        "henrik_quota_wait", henrik.HenrikClient._wait_for_quota)
    twitch.TwitchClient._get = timed("twitch_get", twitch.TwitchClient._get)
    vision.Reader.read = timed("ocr_read", vision.Reader.read)
    vod.FrameReader._resolve = timed("ytdlp_playlist", vod.FrameReader._resolve)
    vod.FrameReader._fetch_index = staticmethod(
        timed("vod_index", vod.FrameReader.__dict__["_fetch_index"].__get__(None, vod.FrameReader)))
    vod.FrameReader._run_ffmpeg = staticmethod(
        timed("ffmpeg_frame", vod.FrameReader.__dict__["_run_ffmpeg"].__get__(None, vod.FrameReader)))

    # The shipped code's own stages, so a heavy match can be taken apart by
    # what it was doing rather than by which library it was inside.
    # Ingest's own halves, because "ingest 52.0s" does not say which call to
    # go after. The walk pages the listing; the slices are one HenrikDev call
    # per map and there are eight or nine of them in a fortnight.
    from clipsvalorant import ingest as ingest_mod
    ingest_mod._list_window = timed("ingest_list", ingest_mod._list_window)
    ingest_mod._bulk_slices = timed("ingest_bulk", ingest_mod._bulk_slices)
    ingest_mod.persist_match = timed("ingest_store", ingest_mod.persist_match)

    resolve.gather_evidence = timed("stage_evidence", resolve.gather_evidence)
    resolve.clip_derived_candidates = timed(
        "stage_clip_candidates", resolve.clip_derived_candidates)
    resolve._remember_encounter = timed(
        "write_encounter", resolve._remember_encounter)
    resolve._remember_channel = timed("write_channel", resolve._remember_channel)
    resolve._remember_listing = timed("write_listing", resolve._remember_listing)
    resolve.Lookups.search = timed("lookup_search", resolve.Lookups.search)
    resolve.Lookups.listings = timed("lookup_listings", resolve.Lookups.listings)
    resolve.Lookups.bios = timed("lookup_bios", resolve.Lookups.bios)
    resolve.Lookups.warm = timed("warm_next", resolve.Lookups.warm)
    calibrate.measure = timed("stage_calibrate", calibrate.measure)
    # `watch` is looked up through the module resolve imported it from, so
    # both names have to point at the wrapper.
    wrapped_watch = timed("stage_watch", resolve.watch)
    resolve.watch = wrapped_watch
    watch_mod.watch = wrapped_watch
    vod.FrameReader.prefetch_playlists = timed(
        "stage_playlists", vod.FrameReader.prefetch_playlists)

    real_frame = vod.FrameReader.frame

    def frame(self, vod_id, offset_s):
        begun = time.perf_counter()
        try:
            got = real_frame(self, vod_id, offset_s)
        finally:
            spent = time.perf_counter() - begun
            with LOCK:
                COUNT["frame_total"] += 1
                SECONDS["frame_total"] += spent
        return got

    vod.FrameReader.frame = frame


class Clock:
    """Phase boundaries, taken from the job's own step() calls."""

    def __init__(self) -> None:
        self.marks: list[tuple[str, float]] = []

    def mark(self, phase: str) -> None:
        if not self.marks or self.marks[-1][0] != phase:
            self.marks.append((phase, time.perf_counter()))

    def spans(self, end: float) -> list[tuple[str, float]]:
        out = []
        for i, (phase, at) in enumerate(self.marks):
            stop = self.marks[i + 1][1] if i + 1 < len(self.marks) else end
            out.append((phase, stop - at))
        return out


def main() -> int:
    riot_id = sys.argv[1]
    fetch = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 14
    mode = sys.argv[4] if len(sys.argv) > 4 else ""
    mode_arg = mode or None

    cfg = load_config()
    clock = Clock()
    per_match: list[float] = []

    job = web.Job(id="cold", riot_id=riot_id, key="")
    real_step = job.step
    last = [time.perf_counter()]
    seen_done = [0]

    marks: list[dict] = []
    prev = [dict(COUNT), dict(SECONDS)]

    def step(phase, done=None, total=None):
        clock.mark(phase)
        if phase == "resolve" and done is not None and done > seen_done[0]:
            now = time.perf_counter()
            per_match.append(now - last[0])
            last[0] = now
            seen_done[0] = done
            with LOCK:
                c, t = dict(COUNT), dict(SECONDS)
            marks.append({
                "wall": per_match[-1],
                "n": {k: c.get(k, 0) - prev[0].get(k, 0) for k in c},
                "s": {k: t.get(k, 0.0) - prev[1].get(k, 0.0) for k in t},
            })
            prev[0], prev[1] = c, t
        real_step(phase, done=done, total=total)

    job.step = step  # type: ignore[method-assign]

    acct = web.config_for(cfg, riot_id)
    print(f"database {acct.db_path}  (exists: {acct.db_path.exists()})", flush=True)
    print(f"shared   {acct.db_path.parent / 'twitch.db'}", flush=True)
    print(f"frames   {acct.db_path.parent / 'frames'}", flush=True)
    print(f"asking for {fetch} matches over {days} days, "
          f"mode={mode_arg or 'all queues'}", flush=True)

    install()
    begun = time.perf_counter()
    clock.mark("starting")
    web.run_search(cfg, job, days=days, fetch=fetch, mode=mode_arg, watch=True)
    total = time.perf_counter() - begun

    out = {
        "riot_id": riot_id,
        "state": job.state,
        "error": job.error,
        "total_s": total,
        "phases": clock.spans(begun + total),
        "counts": dict(COUNT),
        "seconds": dict(SECONDS),
        "per_match_s": per_match,
        "per_match": marks,
        "lines": job.lines,
        "notes": job.notes,
    }
    # Beside the database it scanned, not beside this file. `data/` is
    # gitignored and these name real Riot IDs; written into `tools/` they
    # would be staged by the next `git add tools`.
    dest = acct.db_path.parent / f"cold_{job.key or 'scan'}.json"
    dest.write_text(json.dumps(out, indent=2), encoding="utf-8")

    print(f"\n=== {riot_id}: {job.state} in {total:.1f}s ===", flush=True)
    for phase, spent in out["phases"]:
        print(f"  phase {phase:9s} {spent:7.1f}s", flush=True)
    print("  ---- inside those, by call ----", flush=True)
    for name, spent in sorted(SECONDS.items(), key=lambda kv: -kv[1]):
        print(f"  {name:18s} {COUNT[name]:5d} call(s)  {spent:7.1f}s"
              f"  {spent / total * 100:5.1f}% of wall", flush=True)
    if per_match:
        print(f"  {len(per_match)} matches, "
              f"{sum(per_match) / len(per_match):.2f}s each on average, "
              f"slowest {max(per_match):.1f}s", flush=True)
    print(f"\nwritten to {dest}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
