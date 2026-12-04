"""Does the padding ladder change a verdict, on every broadcast on record?

Laddering the recognition batch's padded width takes 23% off OCR. It cannot
move a pixel - every crop is resized against the true `max_wh_ratio` and only
the buffer it is written into is rounded up - but it does change the width of
the tensor, which sends onnxruntime down a different convolution blocking
path, so sums land in a different order and marginal boxes flip in and out.
Counted as strings that is symmetric noise: 119 lost against 114 gained over
120 frames. Counted as strings it is also the wrong question. What the
program does with a frame is reach a verdict, and the verdict rules are
coarse - four lobby names for `certain`, three frames and nothing for
`saw_nothing`, five frames and three Valorant ones for `other_valorant`. A
string that wobbles below those thresholds costs nothing at all.

So this asks the question at the altitude the answer is used. It replays the
real `watch` - not a reimplementation of it - over every encounter on record,
off the frames already on disk, and compares the three OCR-derived booleans
the verdict actually turns on. Everything else `Evidence.verdict` reads is
clips, bios and name shapes, identical in both arms by construction, so two
arms agreeing on these three agree on the verdict.

Two things are disabled for the run, both deliberately. `_load_sidecar`
would hand the laddered arm the unpatched engine's stored answer and make the
experiment a no-op; `_save_sidecar` would write laddered reads into
`data/frames`, which is a cache the rest of the project trusts. Neither arm
reads or writes a sidecar here.

`spares` is empty so a single reader works through the frames in one order,
which makes both arms reproducible rather than dependent on which thread
finished first.
"""

from __future__ import annotations

import io
import json
import math
import re
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace", line_buffering=True)

from clipsvalorant import calibrate, cpu, vision  # noqa: E402
from clipsvalorant.vision import wanted_names  # noqa: E402
from clipsvalorant.watch import (KILLFEED_FIRST, MAX_FRAMES,  # noqa: E402
                                 end_anchors, sample_offsets, watch)

DATA = ROOT / "data"
FRAMES = DATA / "frames"
STEP = int(sys.argv[1]) if len(sys.argv) > 1 else 64

# Neither arm may touch the sidecar cache: see the docstring.
vision._load_sidecar = lambda path: None
vision._save_sidecar = lambda path, read: None
vision.OCR_CACHE_MAX = 10 ** 6          # one memo per arm, nothing evicted


class CachedFrames:
    """`iter_frames` over what is already on disk, and nothing else.

    A frame that was never fetched is handed back as None, which is exactly
    how `watch` already treats a frame ffmpeg could not produce. Both arms
    see the same disk, so a missing frame is missing identically in both.
    """

    def __init__(self) -> None:
        self.asked = 0
        self.served = 0

    def iter_frames(self, vod_id, offsets, *, ahead=0):
        for at in offsets:
            self.asked += 1
            path = FRAMES / f"{vod_id}_{int(at)}.png"
            if path.exists():
                self.served += 1
                yield float(at), path
            else:
                yield float(at), None


def laddered(rec, step):
    """rapidocr's own resize, with only the output buffer rounded up."""
    import cv2
    channels, height, _ = rec.rec_image_shape

    def resize_norm_img(img, max_wh_ratio):
        true_w = int(height * max_wh_ratio)
        h, w = img.shape[:2]
        ratio = w / float(h)
        resized_w = (true_w if math.ceil(height * ratio) > true_w
                     else int(math.ceil(height * ratio)))
        out = cv2.resize(img, (resized_w, height)).astype("float32")
        out = out.transpose((2, 0, 1)) / 255
        out -= 0.5
        out /= 0.5
        pad_w = max(step, -(-true_w // step) * step)
        buf = np.zeros((channels, height, pad_w), dtype=np.float32)
        buf[:, :, 0:resized_w] = out
        return buf

    return resize_norm_img


def encounters() -> list[tuple]:
    """Every encounter on record whose match has kills and a lobby."""
    rows = []
    seen = set()
    for path in sorted(DATA.glob("*.db")):
        if path.name == "twitch.db":
            continue
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            got = conn.execute(
                """SELECT e.riot_id, e.channel_login, e.vod_id, e.match_id,
                          e.verdict, m.started_at_epoch AS start,
                          m.game_length_ms, v.created_epoch, v.end_epoch,
                          (SELECT shift_s FROM match_vod_offset o
                            WHERE o.match_id = e.match_id
                              AND o.vod_id = e.vod_id
                              AND o.method = 'measured') AS shift
                   FROM encounter e JOIN match m ON m.id = e.match_id
                   JOIN twitch_vod v ON v.id = e.vod_id
                   WHERE m.game_length_ms IS NOT NULL"""
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in got:
            key = (row["vod_id"], row["match_id"], row["riot_id"])
            if key in seen:
                continue
            players = [(r["name"], bool(r["is_me"])) for r in conn.execute(
                "SELECT name, is_me FROM match_player WHERE match_id = ?",
                (row["match_id"],))]
            kills = [(k["round"], k["time_in_match_ms"] / 1000)
                     for k in conn.execute(
                         "SELECT round, time_in_match_ms FROM kill "
                         "WHERE match_id = ? ORDER BY time_in_match_ms",
                         (row["match_id"],))]
            lobby = wanted_names(players)
            if not lobby or not kills:
                continue
            names = dict(lobby)
            own = re.sub(r"[^a-z0-9]", "",
                         row["riot_id"].partition("#")[0].lower())
            names.pop(own, None)
            if not names:
                continue
            seen.add(key)
            rows.append((dict(row), names, kills))
        conn.close()
    return rows


def geometry(row):
    start, vod_end = row["start"], row["end_epoch"]
    end = start + (row["game_length_ms"] or 0) // 1000
    shift = row["shift"] if row["shift"] is not None \
        else calibrate.FALLBACK_SHIFT_S
    base = start - row["created_epoch"] + shift
    lo = max(0.0, row["created_epoch"] - start - shift)
    hi = min(float(end - start), vod_end - start - shift)
    length = float(end - start)
    tail = max(0.0, (vod_end - start - shift) - length)
    return base, (lo, hi), length, tail


def run_arm(label: str, step: int | None, rows) -> dict:
    reader = vision.Reader(threads=cpu.readers()[1])
    assert reader.available, "no OCR engine"
    if step:
        rec = reader._engine.text_recognizer
        rec.resize_norm_img = laddered(rec, step)

    frames = CachedFrames()
    out = {}
    began = time.perf_counter()
    for n, (row, names, kills) in enumerate(rows, 1):
        base, window, length, tail = geometry(row)
        if not sample_offsets(kills, limit=MAX_FRAMES, window=window):
            continue
        seen = watch(reader, frames, row["vod_id"], base, kills, names,
                     limit=MAX_FRAMES, window=window,
                     match_end_s=length, tail_s=tail)
        if seen.frames_read == 0:
            continue                     # nothing on disk: says nothing here
        out[(row["vod_id"], row["match_id"], row["riot_id"])] = {
            "names": frozenset(seen.names),
            "certain": seen.certain,
            "saw_nothing": seen.saw_nothing,
            "other_valorant": seen.other_valorant,
            "frames_read": seen.frames_read,
            "valorant_frames": seen.valorant_frames,
            "stored": row["verdict"],
            "channel": row["channel_login"],
        }
        if n % 25 == 0:
            print(f"  [{label}] {n}/{len(rows)} encounters, "
                  f"{len(out)} with frames, {time.perf_counter() - began:.0f}s",
                  flush=True)
    print(f"  [{label}] done: {len(out)} broadcasts actually read, "
          f"{time.perf_counter() - began:.0f}s", flush=True)
    return out


rows = encounters()
print(f"{len(rows):,} distinct encounters on record, step {STEP}px\n")

plain = run_arm("plain", None, rows)
lad = run_arm(f"ladder{STEP}", STEP, rows)

keys = sorted(set(plain) | set(lad))
print(f"\n{len(keys)} broadcasts read in at least one arm")

only_plain = [k for k in keys if k not in lad]
only_lad = [k for k in keys if k not in plain]
if only_plain or only_lad:
    print(f"  !! {len(only_plain)} read only unpatched, "
          f"{len(only_lad)} read only laddered")

shared = [k for k in keys if k in plain and k in lad]
flips = []
for k in shared:
    a, b = plain[k], lad[k]
    for field in ("certain", "saw_nothing", "other_valorant"):
        if a[field] != b[field]:
            flips.append((k, field, a, b))

print("\n--- the three OCR-derived booleans a verdict turns on ---")
for field in ("certain", "saw_nothing", "other_valorant"):
    pa = sum(1 for k in shared if plain[k][field])
    pb = sum(1 for k in shared if lad[k][field])
    print(f"  {field:16s} unpatched {pa:>4d}   laddered {pb:>4d}   "
          f"{'SAME' if pa == pb else 'DIFFERENT COUNT'}")

print(f"\n  broadcasts whose booleans differ: {len(flips)}")
for k, field, a, b in flips[:25]:
    print(f"    {a['channel']}  {field}: {a[field]} -> {b[field]}   "
          f"(stored {a['stored']}, names {len(a['names'])} -> {len(b['names'])}"
          f", frames {a['frames_read']} -> {b['frames_read']})")

print("\n--- lobby names seen, which only moves the wording ---")
lost = sum(len(plain[k]["names"] - lad[k]["names"]) for k in shared)
gained = sum(len(lad[k]["names"] - plain[k]["names"]) for k in shared)
total = sum(len(plain[k]["names"]) for k in shared)
print(f"  {total} name readings unpatched; {lost} lost, {gained} gained")
narrowed = [k for k in shared
            if plain[k]["certain"] and len(lad[k]["names"]) < 4]
print(f"  broadcasts that were certain and would no longer be: {len(narrowed)}")

print()
if flips:
    print("  A VERDICT MOVED - the ladder does not ship")
else:
    print(f"  No verdict moved on any of {len(shared)} broadcasts read.")
    print("  Every `certain`, `saw_nothing` and `other_valorant` is unchanged.")

(DATA / "verdict_arms.json").write_text(json.dumps(
    {"shared": len(shared), "flips": len(flips), "lost": lost,
     "gained": gained,
     "detail": [{"channel": a["channel"], "field": f,
                 "from": a[f], "to": b[f], "stored": a["stored"]}
                for _k, f, a, b in flips]}, indent=2), encoding="utf-8")
