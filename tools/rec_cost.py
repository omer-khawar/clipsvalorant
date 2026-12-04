"""Is recognition priced per box, or per pixel of text?

It decides whether there is anything to win by merging boxes. rapidocr crops
every detected box, resizes each to a fixed height and recognises them in
batches sorted by aspect ratio. If the cost is per crop, then detection
splitting one line of text into three boxes is pure waste and merging them
back is free - `FrameRead.blob` already joins every box's text with spaces,
so a wider crop over the same pixels produces the same blob. If the cost is
per pixel of width, merging makes the crop *wider* than the two it replaces,
and there is nothing here.

So: read real frames, take the per-stage `elapse` rapidocr hands back, and
fit recognition against both. Reported as the correlation of each against
recognition time and as a two-term least squares, because the two are
themselves correlated - more boxes is usually more text - and the question
is which one carries the variance once the other is allowed for.
"""

from __future__ import annotations

import math
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipsvalorant import cpu, vision  # noqa: E402

FRAMES = Path(__file__).resolve().parent.parent / "data" / "frames"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 60

pngs = sorted(p for p in FRAMES.glob("*.png") if p.stat().st_size > 10_000)
random.seed(11)
picked = random.sample(pngs, min(N, len(pngs)))

wide, threads = cpu.readers()
reader = vision.Reader(threads=threads)
assert reader.available, "no OCR engine"
engine = reader._engine
engine(str(picked[0]))  # arena allocation is not frame one's cost

rows = []
for p in picked:
    began = time.perf_counter()
    result, elapse = engine(str(p))
    spent = time.perf_counter() - began
    parts = list(elapse or []) + [0.0, 0.0, 0.0]
    det, cls, rec = (float(x or 0.0) for x in parts[:3])
    boxes = result or []
    # The crop rapidocr recognises is resized to a fixed height, so its cost
    # scales with width over height, not with width in the frame.
    aspect = 0.0
    widest = 0.0
    for pts, _t, _s in boxes:
        xs = [q[0] for q in pts]
        ys = [q[1] for q in pts]
        w = max(xs) - min(xs)
        h = max(1.0, max(ys) - min(ys))
        aspect += w / h
        widest = max(widest, w / h)
    chars = sum(len(t) for _pts, t, _s in boxes)
    rows.append({"name": p.name, "total": spent, "det": det, "rec": rec,
                 "n": len(boxes), "aspect": aspect, "chars": chars,
                 "widest": widest})

print(f"{len(rows)} frames, one engine on {threads} threads\n")
print(f"{'frame':30s}{'total':>7s}{'det':>7s}{'rec':>7s}{'boxes':>7s}"
      f"{'aspect':>8s}{'chars':>7s}{'ms/box':>8s}{'ms/asp':>8s}")
for r in sorted(rows, key=lambda r: r["n"]):
    print(f"{r['name'][:29]:30s}{r['total']:>7.3f}{r['det']:>7.3f}"
          f"{r['rec']:>7.3f}{r['n']:>7d}{r['aspect']:>8.1f}{r['chars']:>7d}"
          f"{1000 * r['rec'] / max(1, r['n']):>8.1f}"
          f"{1000 * r['rec'] / max(0.1, r['aspect']):>8.1f}")


def corr(xs, ys):
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / dx / dy if dx and dy else float("nan")


rec = [r["rec"] for r in rows]
print("\n--- what recognition time tracks ---")
for key in ("n", "aspect", "chars"):
    print(f"  r(rec, {key:6s}) = {corr([r[key] for r in rows], rec):+.3f}")

# Two terms and an intercept, solved by hand because numpy is not worth a
# dependency here: rec = a + b*boxes + c*aspect.
def fit(keys):
    cols = [[1.0] + [float(r[k]) for k in keys] for r in rows]
    m = len(keys) + 1
    a = [[sum(c[i] * c[j] for c in cols) for j in range(m)] for i in range(m)]
    b = [sum(c[i] * y for c, y in zip(cols, rec)) for i in range(m)]
    for i in range(m):
        piv = max(range(i, m), key=lambda r2: abs(a[r2][i]))
        a[i], a[piv] = a[piv], a[i]
        b[i], b[piv] = b[piv], b[i]
        if abs(a[i][i]) < 1e-12:
            return None, float("nan")
        for r2 in range(m):
            if r2 == i:
                continue
            f = a[r2][i] / a[i][i]
            for c in range(i, m):
                a[r2][c] -= f * a[i][c]
            b[r2] -= f * b[i]
    sol = [b[i] / a[i][i] for i in range(m)]
    pred = [sol[0] + sum(s * float(r[k]) for s, k in zip(sol[1:], keys))
            for r in rows]
    my = statistics.mean(rec)
    ss = sum((y - my) ** 2 for y in rec)
    res = sum((y - p) ** 2 for y, p in zip(rec, pred))
    return sol, 1 - res / ss if ss else float("nan")


for keys in (["n"], ["aspect"], ["n", "aspect"]):
    sol, r2 = fit(keys)
    if sol is None:
        continue
    terms = "  ".join(f"{s:+.5f}*{k}" for s, k in zip(sol[1:], keys))
    print(f"\n  rec = {sol[0]:+.4f}  {terms}")
    print(f"      R2 = {r2:.3f}" + ("    <- both terms" if len(keys) > 1 else ""))

print(f"\n  mean rec {statistics.mean(rec):.3f}s over "
      f"{statistics.mean([r['n'] for r in rows]):.1f} boxes and "
      f"{statistics.mean([r['aspect'] for r in rows]):.1f} of total aspect")
