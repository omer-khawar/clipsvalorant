"""Does a new tensor shape on every batch cost more than the pixels in it?

Every measurement so far that fed the model a fixed shape got about 2.7ms for
a unit of crop width, and a real read gets 6.11ms on batches of the same
depth and width. The one thing a real read does that none of those did is
change shape constantly: `resize_norm_img` pads a batch to
`48 * max_wh_ratio`, which is a fresh width almost every time, and
onnxruntime plans memory for the shapes it is given.

So replay the real sequence. Arm one is the widths a real read actually
submitted, in the order it submitted them. Arm two rounds each width up to
the next step of a ladder, which is strictly *more* pixels of padding and so
strictly more arithmetic - if it still comes out faster, the cost being paid
is the shape and not the pixels. Arm three is the same count of batches all
at one width, as the floor.

Padding a crop further to the right cannot change what is recognised: it is
the operation rapidocr already performs to make a batch rectangular, and the
model is fed zeros there either way. So a ladder costs nothing in accuracy,
which is the reason this is worth measuring at all.
"""

from __future__ import annotations

import pathlib
import random
import statistics
import sys
import time

import numpy as np
import onnxruntime as ort

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import rapidocr_onnxruntime as r  # noqa: E402
from clipsvalorant import cpu, vision  # noqa: E402

REC = next(pathlib.Path(r.__file__).parent.rglob("*rec_infer.onnx"))
FRAMES = pathlib.Path(__file__).resolve().parent.parent / "data" / "frames"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 24
THREADS = cpu.readers()[1]

# ---- 1. what shapes does a real read submit? --------------------------
reader = vision.Reader(threads=THREADS)
assert reader.available
engine = reader._engine
rec = engine.text_recognizer
shapes: list[tuple[int, int]] = []
inner = rec.session


def spy(arr):
    shapes.append((arr.shape[0], arr.shape[3]))
    return inner(arr)


rec.session = spy
pngs = sorted(p for p in FRAMES.glob("*.png") if p.stat().st_size > 10_000)
random.seed(11)
picked = random.sample(pngs, min(N, len(pngs)))
engine(str(picked[0]))
shapes.clear()
for p in picked:
    engine(str(p))
rec.session = inner
del reader, engine, rec

widths = sorted({w for _b, w in shapes})
print(f"{len(shapes)} batches over {len(picked)} frames, "
      f"{len(widths)} distinct padded widths among them")
print(f"  widths {widths[0]}..{widths[-1]}px, "
      f"{100 * len(widths) / len(shapes):.0f}% of batches a shape of their own")


# ---- 2. replay each arm on a session of our own -----------------------
def build():
    opt = ort.SessionOptions()
    opt.log_severity_level = 4
    opt.enable_cpu_mem_arena = False          # rapidocr's own setting
    opt.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opt.intra_op_num_threads = THREADS
    opt.inter_op_num_threads = 1
    return ort.InferenceSession(
        str(REC), opt,
        providers=[("CPUExecutionProvider",
                    {"arena_extend_strategy": "kSameAsRequested"})])


def replay(seq: list[tuple[int, int]], label: str) -> tuple[float, float]:
    sess = build()
    name = sess.get_inputs()[0].name
    sess.run(None, {name: np.zeros((6, 3, 48, 192), np.float32)})
    began = time.perf_counter()
    for batch, width in seq:
        x = np.random.rand(batch, 3, 48, width).astype(np.float32)
        sess.run(None, {name: x})
    took = time.perf_counter() - began
    units = sum(b * w / 48 for b, w in seq)
    print(f"  {label:38s}{took:>7.2f}s{1000 * took / units:>9.2f}ms a unit"
          f"{len({w for _b, w in seq}):>6d} shapes")
    return took, units


def ladder(step: int) -> list[tuple[int, int]]:
    return [(b, max(step, -(-w // step) * step)) for b, w in shapes]


print(f"\nreplaying the same batches on one session, {THREADS} threads")
print(f"  {'arm':38s}{'wall':>8s}{'per unit':>18s}{'shapes':>12s}")
base, base_units = replay(shapes, "as a real read submits them")
for step in (48, 96, 160, 320):
    seq = ladder(step)
    took, units = replay(seq, f"rounded up to a multiple of {step}px")
    extra = 100 * (units - base_units) / base_units
    print(f"      {extra:+.1f}% more padded pixels, "
          f"{100 * (base - took) / base:+.1f}% wall")
flat = [(b, 320) for b, _w in shapes]
replay(flat, "every batch at one fixed width")

print("\n  A ladder pads further to the right and so does strictly more")
print("  arithmetic. Any wall-clock it wins is the cost of the shape itself.")
