"""Which boxes on a frame actually carry a lobby name, and where do they sit?

Recognition is 76.4% of OCR and costs 34.5ms a box, with 30.2 boxes on an
average frame - so the only lever on frame cost that is not a frame fewer or
a smaller picture is *recognising fewer boxes*. Detection hands back a box's
coordinates before recognition runs on it, so position is the one thing that
can be known in time to skip one.

`names_present` matches a name against the whole frame's text joined into one
blob, but the join inserts a space and `normalise` is applied per box, so a
name key can only ever match inside a single box. Name evidence is therefore
always attributable to exactly one box, and this asks where those boxes are.

Measured over every OCR sidecar on disk against every lobby name in every
database here - a superset of the names any one frame was being searched for,
which makes the "never carries a name" regions reported below conservative:
a box counted as name-bearing for some other match's roster is still counted.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
import statistics
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from clipsvalorant.vision import MIN_NAME_LEN, normalise  # noqa: E402

DATA = pathlib.Path(__file__).resolve().parent.parent / "data"

keys: set[str] = set()
for db in sorted(DATA.glob("*.db")):
    if db.name == "twitch.db":
        continue
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        for (name,) in conn.execute("SELECT DISTINCT name FROM match_player"):
            k = normalise(name)
            if len(k) >= MIN_NAME_LEN:
                keys.add(k)
        conn.close()
    except sqlite3.Error as exc:
        print(f"  ! {db.name}: {exc}")
print(f"{len(keys)} distinct lobby names, {MIN_NAME_LEN} characters or more, "
      f"from {len(list(DATA.glob('*.db'))) - 1} databases")

cars = sorted(DATA.glob("frames/*.ocr.json"))
print(f"{len(cars)} frames with OCR on disk")

all_boxes = 0
named_boxes = 0
frames_with = 0
pos_named: list[tuple[float, float, float]] = []   # cx, cy, height share
pos_all: list[tuple[float, float, float]] = []

for car in cars:
    try:
        d = json.loads(car.read_text(encoding="utf-8"))
    except Exception:
        continue
    w, h = d.get("w") or 0, d.get("h") or 0
    if not w or not h:
        continue
    hit = False
    for text, x0, y0, x1, y1 in d.get("boxes") or []:
        norm = normalise(text)
        where = ((x0 + x1) / 2 / w, (y0 + y1) / 2 / h, (y1 - y0) / h)
        all_boxes += 1
        pos_all.append(where)
        if norm and any(k in norm for k in keys):
            named_boxes += 1
            pos_named.append(where)
            hit = True
    frames_with += 1 if hit else 0

print(f"\n{all_boxes} boxes over {len(cars)} frames "
      f"({all_boxes / max(1, len(cars)):.1f} a frame)")
print(f"{named_boxes} of them carry a lobby name "
      f"({100 * named_boxes / max(1, all_boxes):.2f}%), on {frames_with} frames")

if not pos_named:
    raise SystemExit("no name-bearing boxes found - the key set is wrong")


def band(rows, lo, hi, axis):
    return sum(1 for r in rows if lo <= r[axis] < hi)


print("\nwhere the name-bearing boxes are, by height down the screen:")
print(f"{'band':12s}{'named':>8s}{'all':>9s}{'named share':>13s}"
      f"{'of all boxes':>14s}")
for lo in [x / 10 for x in range(10)]:
    hi = lo + 0.1
    n, a = band(pos_named, lo, hi, 1), band(pos_all, lo, hi, 1)
    print(f"  y {lo:.1f}-{hi:.1f}{n:>10d}{a:>9d}"
          f"{100 * n / len(pos_named):>12.1f}%{100 * a / len(pos_all):>13.1f}%")

print("\nand across the screen:")
for lo in [x / 10 for x in range(10)]:
    hi = lo + 0.1
    n, a = band(pos_named, lo, hi, 0), band(pos_all, lo, hi, 0)
    print(f"  x {lo:.1f}-{hi:.1f}{n:>10d}{a:>9d}"
          f"{100 * n / len(pos_named):>12.1f}%{100 * a / len(pos_all):>13.1f}%")

hs_named = [r[2] for r in pos_named]
hs_all = [r[2] for r in pos_all]
print(f"\nbox height as a share of the frame:")
print(f"  name-bearing  median {statistics.median(hs_named):.4f}   "
      f"5th {sorted(hs_named)[len(hs_named) // 20]:.4f}   "
      f"95th {sorted(hs_named)[len(hs_named) * 19 // 20]:.4f}")
print(f"  all boxes     median {statistics.median(hs_all):.4f}   "
      f"5th {sorted(hs_all)[len(hs_all) // 20]:.4f}   "
      f"95th {sorted(hs_all)[len(hs_all) * 19 // 20]:.4f}")
