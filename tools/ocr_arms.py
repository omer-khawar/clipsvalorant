"""What a frame costs to read, and what changing the engine costs in text.

Reading a frame is the one expense in a scan that nothing hides: it does not
overlap with the network, and on the deployed box it is 7.89s a frame warm,
which over the frames a hundred-match scan reads is longer than the whole
five-minute budget. So the engine's settings are worth measuring rather than
accepting - but only against the thing that matters, which is whether the same
text comes back.

Two measurements, and they have to be taken together. The first is where the
time goes: rapidocr reports detection, angle classification and recognition
separately, and nothing in this repository had ever looked. The second is
agreement: every arm's blob is compared to the baseline's, character for
character, over the same frames. An arm that is faster and reads something
else has not improved anything - `names_present` is a substring test against a
blob, and a dropped box is a streamer who was there and was not seen.

Note what is *not* being changed. `limit_side_len` caps what the **detector**
sees; the crops handed to the recogniser are taken from the original image at
full size (`get_crop_img_list(img, dt_boxes)` in rapidocr's api), so this is
not the pre-OCR downscale that turned `imjustawawffle` into `imjustawawfle`.
That remains forbidden. What it can cost is a *box*: text too small to find in
a smaller picture is never recognised at all. Which is why agreement is
counted per frame and the losses are printed rather than summarised.

Arms are interleaved frame by frame rather than run end to end, so that the
operating system's page cache for the frame file falls on all of them equally.

    .venv/Scripts/python.exe tools/ocr_arms.py [--frames 120]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipsvalorant import vision  # noqa: E402

# rapidocr's `update_det_params` indexes `model_path` before it checks it, so
# every arm that touches the detector has to name it even to say "the default
# one". Same for the recogniser and the classifier.
ARMS: list[tuple[str, dict]] = [
    ("baseline", {}),
    ("det max 960", {"det_limit_type": "max", "det_limit_side_len": 960,
                     "det_model_path": None}),
    ("det max 736", {"det_limit_type": "max", "det_limit_side_len": 736,
                     "det_model_path": None}),
    ("no angle cls", {"use_angle_cls": False}),
    ("max 960, no cls", {"det_limit_type": "max", "det_limit_side_len": 960,
                         "det_model_path": None, "use_angle_cls": False}),
]


def build(kwargs: dict):
    from rapidocr_onnxruntime import RapidOCR
    with vision._threads_capped():
        return RapidOCR(**kwargs)


def blob_of(result) -> str:
    return " ".join(vision.normalise(text) for _box, text, _conf in (result or []))


def tokens(blob: str) -> set[str]:
    return set(blob.split())


# A token this long is a line of prose the detector merged into one box - an
# agent description, a stream title, a chat message. It is never a lobby name;
# 40% of the searchable names in these databases are six characters or fewer
# and the longest Riot ID is sixteen. Losing one changes no verdict, and
# counting it alongside the names drowns them.
NAME_SIZED = range(vision.MIN_NAME_LEN, 17)


def unfindable(base_blob: str, arm_blob: str) -> tuple[list[str], int]:
    """Baseline text this arm could no longer be asked for.

    Not a set difference. `names_present` is `key in blob`, so a detector that
    splits one line into two boxes has lost nothing a verdict depends on even
    though every token changed - and a detector that *merges* two lines has
    lost the ability to find either. Asking the substring question directly is
    the only comparison that tracks what the program does with the answer.
    """
    small, large = [], 0
    for t in tokens(base_blob):
        if t in arm_blob:
            continue
        if len(t) in NAME_SIZED:
            small.append(t)
        else:
            large += 1
    return small, large


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", type=int, default=120)
    ap.add_argument("--dir", default="data/frames")
    args = ap.parse_args()

    every = sorted(Path(args.dir).glob("*.png"))
    if not every:
        print(f"no frames in {args.dir}")
        return 1
    step = max(1, len(every) // args.frames)
    frames = every[::step][: args.frames]
    print(f"{len(frames)} frames of {len(every)} on disk, "
          f"threads capped to {vision.cpu.budget()}")

    engines = []
    for label, kwargs in ARMS:
        begun = time.time()
        engines.append((label, build(kwargs)))
        print(f"  built {label:<16} in {time.time() - begun:5.1f}s")

    seconds = {label: 0.0 for label, _ in ARMS}
    stages = {label: [0.0, 0.0, 0.0] for label, _ in ARMS}
    blobs: dict[str, list[str]] = {label: [] for label, _ in ARMS}

    for i, path in enumerate(frames):
        # Rotate which arm goes first so that reading the file from disk,
        # which only the first arm pays for, is shared out evenly.
        order = engines[i % len(engines):] + engines[: i % len(engines)]
        for label, engine in order:
            begun = time.time()
            try:
                result, elapse = engine(str(path))
            except Exception as exc:
                print(f"  ! {label} failed on {path.name}: {str(exc)[:70]}")
                result, elapse = None, None
            seconds[label] += time.time() - begun
            for j, part in enumerate(elapse or ()):
                if isinstance(part, (int, float)):
                    stages[label][j] += float(part)
            blobs[label].append(blob_of(result))
        if (i + 1) % 20 == 0:
            print(f"  {i + 1}/{len(frames)}")

    base = blobs[ARMS[0][0]]
    n = len(frames)
    gone: dict[str, list[str]] = {}
    print()
    print(f"{'arm':<17}{'s/frame':>9}{'det':>8}{'cls':>8}{'rec':>8}"
          f"{'frames hurt':>13}{'names lost':>12}{'prose lost':>12}")
    for label, _ in ARMS:
        small: list[str] = []
        prose = hurt = 0
        for mine, theirs in zip(blobs[label], base):
            missing, long_ones = unfindable(theirs, mine)
            if missing:
                hurt += 1
            small.extend(missing)
            prose += long_ones
        gone[label] = small
        det, cls, rec = (s / n for s in stages[label])
        print(f"{label:<17}{seconds[label] / n:>9.3f}{det:>8.3f}{cls:>8.3f}"
              f"{rec:>8.3f}{hurt / n:>12.0%}{len(small):>12}{prose:>12}")

    # The count says how much, never what. A lobby name and a stray fragment
    # of the shop both count one, and only one of them is a streamer missed,
    # so they are printed to be read by eye.
    for label, _ in ARMS[1:]:
        if gone[label]:
            print(f"\n{label}: name-sized text the baseline could find and this cannot")
            print("  " + " ".join(sorted(set(gone[label]))[:40]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
