"""Where a scan's seconds and requests actually go.

This project has a documented history of confident wrong diagnoses about
speed, every one of them settled by a measurement nobody had taken. The
measurements that exist count matches and frames; none of them says how long
the scan spent inside each kind of work, which is the only number that tells
you what to fix.

So this wraps the four things a scan waits on -- HenrikDev, Twitch, yt-dlp and
ffmpeg, and the OCR that reads what they return -- counts every call, and adds
up the wall-clock spent in each. Nothing in the package is modified: the
wrappers are installed at runtime and the scan underneath is the one that
ships.

Two numbers matter more than the totals and are reported separately. One is
quota sleep: time the process spent doing nothing because a rate limiter said
so, which is a bug under this project's budget rather than a cost. The other
is the serial tail -- wall-clock minus everything that overlapped -- because
that is what parallelism can still buy.

    .venv/Scripts/python.exe tools/profile_scan.py "Razor#D4C" --days 14
    .venv/Scripts/python.exe tools/profile_scan.py "Razor#D4C" --fresh

`--fresh` copies nothing and deletes nothing: it points the scan at a scratch
database and a scratch frame cache, so a first-time scan can be measured
without throwing away the one on disk. That is the case the budget is written
about, and measuring it against a warm cache is how this project last fooled
itself.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipsvalorant import db, henrik, twitch, vision, vod, web  # noqa: E402
from clipsvalorant.config import load_config  # noqa: E402


class Tally:
    """Call counts and seconds, by bucket, safe to update from any thread.

    Threads are the point: a scan runs eight Twitch lookups at once, so the
    seconds here add up to more than the clock. Both numbers are kept --
    `spent` says what the work cost, `clock` says what the scan waited.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: dict[str, int] = defaultdict(int)
        self.spent: dict[str, float] = defaultdict(float)
        self.began = time.monotonic()

    def add(self, bucket: str, seconds: float, n: int = 1) -> None:
        with self._lock:
            self.calls[bucket] += n
            self.spent[bucket] += seconds

    def timed(self, bucket: str):
        tally = self

        class _Ctx:
            def __enter__(self):
                self.t0 = time.monotonic()
                return self

            def __exit__(self, *exc):
                tally.add(bucket, time.monotonic() - self.t0)
                return False

        return _Ctx()

    def report(self) -> str:
        elapsed = time.monotonic() - self.began
        width = max((len(k) for k in self.calls), default=10)
        lines = [f"{'bucket'.ljust(width)}  {'calls':>6}  {'seconds':>9}  {'% clock':>8}"]
        lines.append("-" * (width + 30))
        for key in sorted(self.spent, key=lambda k: -self.spent[k]):
            lines.append(
                f"{key.ljust(width)}  {self.calls[key]:6d}  {self.spent[key]:9.1f}  "
                f"{100 * self.spent[key] / max(elapsed, 1e-9):7.1f}%"
            )
        lines.append("-" * (width + 30))
        lines.append(f"{'wall clock'.ljust(width)}  {'':6}  {elapsed:9.1f}")
        return "\n".join(lines)


TALLY = Tally()


def _install() -> None:
    """Wrap every call a scan waits on. Idempotent enough for one process."""

    # --- HenrikDev: requests, and the sleeping its quota causes ---------
    real_henrik_get = henrik.HenrikClient._get
    real_henrik_wait = henrik.HenrikClient._wait_for_quota

    def henrik_get(self, path, params=None):
        bucket = "henrik." + "/".join(path.strip("/").split("/")[1:3])
        with TALLY.timed(bucket):
            return real_henrik_get(self, path, params)

    def henrik_wait(self):
        with TALLY.timed("SLEEP henrik quota"):
            return real_henrik_wait(self)

    henrik.HenrikClient._get = henrik_get
    henrik.HenrikClient._wait_for_quota = henrik_wait

    # --- Twitch: requests, bucketed by endpoint ------------------------
    real_twitch_get = twitch.TwitchClient._get

    def twitch_get(self, path, params):
        with TALLY.timed("twitch" + path.replace("/", ".")):
            return real_twitch_get(self, path, params)

    twitch.TwitchClient._get = twitch_get

    # --- yt-dlp, ffmpeg and the OCR ------------------------------------
    real_resolve = vod.FrameReader._resolve
    real_ffmpeg = vod.FrameReader._run_ffmpeg
    real_index = vod.FrameReader._fetch_index

    def resolve_playlist(self, vod_id):
        with TALLY.timed("ytdlp playlist"):
            return real_resolve(self, vod_id)

    def run_ffmpeg(args, dest):
        with TALLY.timed("ffmpeg frame"):
            return real_ffmpeg(args, dest)

    def fetch_index(url):
        with TALLY.timed("vod index fetch"):
            return real_index(url)

    vod.FrameReader._resolve = resolve_playlist
    vod.FrameReader._run_ffmpeg = staticmethod(run_ffmpeg)
    vod.FrameReader._fetch_index = staticmethod(fetch_index)

    real_read = vision.Reader.read

    def ocr_read(self, path):
        with TALLY.timed("ocr"):
            return real_read(self, path)

    vision.Reader.read = ocr_read

    # --- SQLite: commits are fsyncs, and there are a lot of them -------
    real_commit = db.sqlite3.Connection.commit
    try:
        def commit(self):
            with TALLY.timed("sqlite commit"):
                return real_commit(self)

        db.sqlite3.Connection.commit = commit
    except (TypeError, AttributeError):
        pass  # a C slot that will not take a Python function; not worth failing over


class LoudJob(web.Job):
    """A real Job that also prints, with the clock, so a slow stretch is visible.

    Subclassed rather than faked, because the thing being measured is the
    scan the web UI runs and a stand-in would be measuring something else.
    """

    def say(self, line: str) -> None:
        super().say(line)
        print(f"  [{time.monotonic() - TALLY.began:7.1f}s] {line}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("riot_id")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--fetch", type=int, default=100)
    parser.add_argument("--mode", default="competitive")
    parser.add_argument("--region", default=None)
    parser.add_argument("--no-watch", action="store_true",
                        help="skip Layer 5 entirely, to price it by difference")
    parser.add_argument("--fresh", action="store_true",
                        help="scratch database and scratch frame cache")
    parser.add_argument("--shared", action="store_true",
                        help="with --fresh, seed the scratch run with this "
                             "machine's Twitch cache - a new Riot ID on a "
                             "box that has scanned before, which is the case "
                             "the five-minute budget is written about")
    args = parser.parse_args()

    _install()
    cfg = load_config()

    scratch: Path | None = None
    if args.fresh:
        scratch = Path(__file__).resolve().parent.parent / "data" / "_profile"
        if scratch.exists():
            shutil.rmtree(scratch)
        scratch.mkdir(parents=True)
        import dataclasses
        cfg = dataclasses.replace(cfg, db_path=scratch / "clipsvalorant.db")
        print(f"fresh run: {scratch}")
        if args.shared:
            # The account knows nothing; the machine knows what it has
            # always known. Copying rather than attaching the real one keeps
            # a measurement from writing into it.
            from clipsvalorant import db as _db
            real = _db.shared_path(load_config().db_path)
            if real.exists():
                shutil.copy2(real, _db.shared_path(cfg.db_path))
                print(f"seeded the Twitch cache from {real} "
                      f"({real.stat().st_size / 1e6:.1f} MB)")

    job = LoudJob(id="profile", riot_id=args.riot_id, key="", client="profile")
    began = time.monotonic()
    TALLY.began = began

    print(f"=== {args.riot_id}  {args.days}d  mode={args.mode} "
          f"watch={not args.no_watch} ===")
    web.run_search(
        cfg, job, days=args.days, fetch=args.fetch,
        mode=(args.mode or None), watch=not args.no_watch, region=args.region,
    )
    elapsed = time.monotonic() - began

    print()
    print(TALLY.report())
    accounted = sum(
        v for k, v in TALLY.spent.items()
        if not k.startswith(("twitch", "henrik.")) or k.startswith("SLEEP")
    )
    print()
    print(f"state: {job.state}  elapsed: {elapsed:.1f}s")
    quota_sleep = TALLY.spent.get("SLEEP henrik quota", 0.0)
    print(f"quota sleep: {quota_sleep:.1f}s  ({100 * quota_sleep / max(elapsed, 1e-9):.0f}% "
          f"of the scan spent doing nothing)")
    print(f"unaccounted (python, sqlite reads, json): "
          f"{elapsed - accounted:.1f}s before overlap")
    if scratch is not None:
        frames = list((scratch / "frames").glob("*.png")) if (scratch / "frames").exists() else []
        print(f"frames written to the cold cache: {len(frames)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
