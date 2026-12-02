"""How many frames a second this machine can read, and at what shape.

A scan reads its frames one at a time. Every other expensive thing in this
program was made concurrent years ago - eight threads walk the candidate
lookups, four decoders run ahead of the frame reader, the next match's VODs
are resolved while this one is being judged - and the single most expensive
thing in a scan was left serial because onnxruntime "already uses every core".

It does, and cpu.py already measured what that is worth: twelve threads read a
frame in 0.85s and one thread reads it in 1.34s. Twelve threads on one frame
buy 1.6x. Twelve frames on one thread each would buy twelve, if the machine
really has twelve cores to give - the model is small enough to be waiting on
memory, which is exactly the case that shares well.

So this measures the whole surface: W readers running at once, each engine
told T threads, against the same frames. What it prints is frames per second
for the machine as a whole, which is the only number a scan's wall clock
cares about. It says nothing about text - every arm here runs the identical
engine on the identical frames, so the words that come back are the same by
construction, and that is the point.

    .venv/Scripts/python.exe tools/ocr_parallel.py [--frames 48]
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipsvalorant import vision  # noqa: E402


def build(threads: int):
    """An engine pinned to `threads`, whatever the host advertises."""
    from rapidocr_onnxruntime import RapidOCR
    was = os.environ.get("CLIPS_CPU")
    os.environ["CLIPS_CPU"] = str(threads)
    try:
        with vision._threads_capped():
            return RapidOCR()
    finally:
        if was is None:
            os.environ.pop("CLIPS_CPU", None)
        else:
            os.environ["CLIPS_CPU"] = was


def arm(frames: list[Path], workers: int, threads: int) -> tuple[float, int]:
    """Read every frame across `workers` engines; seconds, and boxes read.

    One engine per worker rather than one shared between them. rapidocr holds
    per-call state on the detector when it is handed keyword arguments, and
    more to the point a session that several threads enter at once is the
    oversubscription this is trying to avoid, wearing a different hat.
    """
    engines = [build(threads) for _ in range(workers)]
    boxes = 0
    begun = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def one(job: tuple[int, Path]) -> int:
            i, path = job
            result, _ = engines[i % workers](str(path))
            return len(result or ())
        for got in pool.map(one, list(enumerate(frames))):
            boxes += got
    return time.time() - begun, boxes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", type=int, default=48)
    ap.add_argument("--dir", default="data/frames")
    args = ap.parse_args()

    cores = os.cpu_count() or 1
    every = sorted(Path(args.dir).glob("*.png"))
    if not every:
        print(f"no frames in {args.dir}")
        return 1
    step = max(1, len(every) // args.frames)
    frames = every[::step][: args.frames]
    print(f"{len(frames)} frames, {cores} cores reported")

    shapes = [(1, cores), (1, 1), (2, cores // 2 or 1), (4, cores // 4 or 1),
              (cores, 1)]
    seen = set()
    print(f"\n{'workers':>8}{'threads':>9}{'seconds':>10}{'s/frame':>10}"
          f"{'frames/s':>10}{'boxes':>8}")
    base = None
    for workers, threads in shapes:
        if (workers, threads) in seen:
            continue
        seen.add((workers, threads))
        seconds, boxes = arm(frames, workers, threads)
        rate = len(frames) / seconds
        if base is None:
            base = rate
        print(f"{workers:>8}{threads:>9}{seconds:>10.1f}"
              f"{seconds / len(frames):>10.3f}{rate:>10.2f}{boxes:>8}"
              f"   {rate / base:.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
