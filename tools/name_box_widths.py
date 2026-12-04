"""Recognition is billed by crop width, so is there a width that cannot hold a name?

The per-stage breakdown says recognition is 76% of OCR, and a least squares
over 60 real frames says it is priced per unit of crop aspect ratio - 6.7ms
for each box as wide as it is tall, with the box count carrying no cost of
its own once width is allowed for. So the only remaining way to recognise
less is to skip *wide* boxes, and detection hands back the box before
recognition runs, so width is knowable in time to skip one.

A lobby name is short. If name-bearing boxes were all narrow, every wide box
could be dropped - a line of stream chat is twenty aspect units and a Riot ID
is four, so a handful of wide boxes can be most of the bill.

This prices the whole trade rather than one threshold: for each cut, the
share of recognition cost removed against the name-bearing boxes lost. Run
over every OCR sidecar on disk against every lobby name in every database
here, which is a superset of what any one frame was searched for - so a box
counted as name-bearing for some other match's roster still counts, and the
losses reported are therefore the pessimistic side.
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
dbs = 0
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
        dbs += 1
    except sqlite3.Error:
        pass
print(f"{len(keys)} distinct lobby names from {dbs} databases")

cars = sorted(DATA.glob("frames/*.ocr.json"))
print(f"{len(cars)} frames with OCR on disk\n")

named: list[float] = []     # aspect of every box that carries a lobby name
plain: list[float] = []     # aspect of every box that does not
widest_named = ("", 0.0, "")

for car in cars:
    try:
        d = json.loads(car.read_text(encoding="utf-8"))
        w, h = int(d["w"]), int(d["h"])
        boxes = d["boxes"]
    except (OSError, ValueError, KeyError, TypeError):
        continue
    for text, x0, y0, x1, y1 in boxes:
        dx = (float(x1) - float(x0)) * w
        dy = max(1.0, (float(y1) - float(y0)) * h)
        aspect = dx / dy
        key = normalise(str(text))
        hit = len(key) >= MIN_NAME_LEN and any(k in key for k in keys)
        if hit:
            named.append(aspect)
            if aspect > widest_named[1]:
                widest_named = (car.name, aspect, str(text)[:60])
        else:
            plain.append(aspect)

every = named + plain
total_cost = sum(every)
print(f"{len(every):,} boxes, {len(named):,} of them carrying a lobby name "
      f"({100 * len(named) / len(every):.1f}%)")


def spread(label: str, xs: list[float]) -> None:
    xs = sorted(xs)
    def q(p: float) -> float:
        return xs[min(len(xs) - 1, int(p * len(xs)))]
    print(f"  {label:14s} n={len(xs):>7,}  median {statistics.median(xs):6.2f}"
          f"  p75 {q(0.75):6.2f}  p90 {q(0.90):6.2f}  p99 {q(0.99):7.2f}"
          f"  max {xs[-1]:8.2f}")


print("\n--- crop aspect ratio, which is what recognition is billed for ---")
spread("name-bearing", named)
spread("every box", every)
print(f"\n  the widest box that carried a name: aspect {widest_named[1]:.1f}")
print(f"    {widest_named[0]}")
print(f"    {widest_named[2]!r}")

print("\n--- skip every box wider than T ---")
print(f"{'T':>7s}{'cost removed':>15s}{'boxes skipped':>15s}"
      f"{'NAMES LOST':>13s}{'of names':>10s}")
for t in (4, 6, 8, 10, 12, 15, 20, 25, 30, 40, 60):
    cut = sum(a for a in every if a > t)
    skipped = sum(1 for a in every if a > t)
    lost = sum(1 for a in named if a > t)
    print(f"{t:>7d}{100 * cut / total_cost:>14.1f}%{skipped:>15,}"
          f"{lost:>13,}{100 * lost / len(named):>9.1f}%")

print("\n  (a cut that loses any name is a silent false negative, which is")
print("   the failure this project pays most for - so the only acceptable")
print("   row is one with zero in the NAMES LOST column.)")
