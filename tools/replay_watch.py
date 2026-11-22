"""When, in the order it actually samples, does a broadcast give up its names?

The frame budget is the whole CPU cost of a scan: ten frames per broadcast
opened, 0.72s of OCR apiece, and a hundred matches opens about thirty
broadcasts. Measured 2026-11-22, 74 of the 104 broadcasts ever opened showed
nothing at all and spent all ten frames discovering it. Stopping those early
is the only large saving left that does not need a bigger machine.

The reason that has never been done is a single counter-example.
`kazuhira323` was confirmed on its NINTH frame, on a broadcast where no frame
carried a Valorant UI word - so "stop when it looks like nothing" would have
destroyed a real confirmation. What nobody had checked is whether it was
showing *nothing* up to frame nine, or whether it was already handing back
one or two names and only crossed the bar of four at the end. Those are
completely different rules, and only one of them is dangerous.

This replays every broadcast this project has ever opened, in the exact
order `watch` samples it, off the frames and OCR sidecars already on disk.
It costs no network and no OCR. For each one it reports the sample position
at which the first lobby name appeared and the position at which the answer
became certain, so a stopping rule can be priced against every encounter on
record rather than against an intuition.

    .venv/Scripts/python.exe tools/replay_watch.py
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from clipsvalorant import calibrate  # noqa: E402
from clipsvalorant.vision import FrameRead, TextBox, wanted_names  # noqa: E402
from clipsvalorant.watch import (ANCHOR_AFTER, CERTAIN_NAMES,  # noqa: E402
                                 ENOUGH_TO_STAY, KILLFEED_FIRST, MAX_FRAMES,
                                 end_anchors, sample_offsets)

DATA = Path(__file__).resolve().parent.parent / "data"
FRAMES = DATA / "frames"


def _read_sidecar(path: Path) -> FrameRead | None:
    """The OCR of a frame we already paid for, or None if it is not here."""
    note = path.with_name(path.name + ".ocr.json")
    try:
        blob = json.loads(note.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        boxes = tuple(
            TextBox(str(t), float(x0), float(y0), float(x1), float(y1))
            for t, x0, y0, x1, y1 in blob["boxes"]
        )
        return FrameRead(boxes, int(blob["w"]), int(blob["h"]))
    except (KeyError, TypeError, ValueError):
        return None


def _offsets(row, kills, cal_shift):
    """Exactly the offsets `watch` would sample, in order.

    Mirrors `watch`'s two groups: the first few killfeed frames, then the
    anchors or the rest of the killfeed. The branch between those depends on
    what has been seen so far, so it is decided during the replay below;
    this hands back both halves.
    """
    start, vod_end = row["start"], row["end_epoch"]
    end = start + (row["game_length_ms"] or 0) // 1000
    shift = cal_shift if cal_shift is not None else calibrate.FALLBACK_SHIFT_S
    base = start - row["created_epoch"] + shift
    lo = max(0.0, row["created_epoch"] - start - shift)
    hi = min(float(end - start), vod_end - start - shift)
    length = float(end - start)
    tail = max(0.0, (vod_end - start - shift) - length)
    killfeed = sample_offsets(kills, limit=MAX_FRAMES, window=(lo, hi))
    return base, killfeed, end_anchors(length, tail)


def main() -> int:
    rows = []
    for path in sorted(DATA.glob("*.db")):
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            got = conn.execute(
                """SELECT e.riot_id, e.channel_login, e.vod_id, e.match_id,
                          e.verdict, m.started_at_epoch AS start, m.game_length_ms,
                          v.created_epoch, v.end_epoch,
                          (SELECT shift_s FROM match_vod_offset o
                            WHERE o.match_id = e.match_id AND o.vod_id = e.vod_id
                              AND o.method = 'measured') AS shift
                   FROM encounter e JOIN match m ON m.id = e.match_id
                   JOIN twitch_vod v ON v.id = e.vod_id
                   WHERE m.game_length_ms IS NOT NULL"""
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in got:
            players = [(r["name"], bool(r["is_me"])) for r in conn.execute(
                "SELECT name, is_me FROM match_player WHERE match_id = ?",
                (row["match_id"],))]
            kills = [(k["round"], k["time_in_match_ms"] / 1000) for k in conn.execute(
                "SELECT round, time_in_match_ms FROM kill WHERE match_id = ? "
                "ORDER BY time_in_match_ms", (row["match_id"],))]
            lobby = wanted_names(players)
            if lobby and kills:
                rows.append((path.name, dict(row), lobby, kills))
        conn.close()

    seen_pairs = set()
    results = []
    for db_name, row, lobby, kills in rows:
        key = (row["vod_id"], row["match_id"], row["riot_id"])
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        names = dict(lobby)
        own = row["riot_id"].partition("#")[0]
        import re
        own_key = re.sub(r"[^a-z0-9]", "", own.lower())
        names.pop(own_key, None)
        if not names:
            continue

        base, killfeed, anchors = _offsets(row, kills, row["shift"])
        if not killfeed:
            continue

        # Replay `watch`'s own ordering, including the branch that lets the
        # anchors displace killfeed frames.
        order = list(killfeed[:KILLFEED_FIRST])
        found: set[str] = set()
        read = 0
        first_name_at = None
        certain_at = None
        valorant_by = []
        rest_chosen = False
        i = 0
        while i < len(order) and read < MAX_FRAMES:
            at = order[i]
            i += 1
            path = FRAMES / f"{row['vod_id']}_{int(base + at)}.png"
            got = _read_sidecar(path)
            if got is None:
                # Not on disk: this replay cannot speak for that frame.
                if i >= len(order) and not rest_chosen:
                    rest_chosen = True
                    tail = list(killfeed[KILLFEED_FIRST:])
                    if ANCHOR_AFTER <= len(found) < ENOUGH_TO_STAY:
                        tail = anchors + tail
                    order += tail
                continue
            read += 1
            hits = got.names_present(names)
            if hits and first_name_at is None:
                first_name_at = read
            found |= hits
            valorant_by.append(got.looks_like_valorant)
            if len(found) >= CERTAIN_NAMES and certain_at is None:
                certain_at = read
                break
            if i >= len(order) and not rest_chosen:
                rest_chosen = True
                tail = list(killfeed[KILLFEED_FIRST:])
                if ANCHOR_AFTER <= len(found) < ENOUGH_TO_STAY:
                    tail = anchors + tail
                order += tail

        if read == 0:
            continue
        results.append({
            "db": db_name, "who": row["riot_id"], "channel": row["channel_login"],
            "verdict": row["verdict"], "read": read, "names": len(found),
            "first_name_at": first_name_at, "certain_at": certain_at,
            "valorant_frames": sum(valorant_by),
        })

    print(f"replayed {len(results)} broadcasts off frames already on disk\n")

    worth = [r for r in results if r["names"] >= CERTAIN_NAMES]
    nothing = [r for r in results if r["names"] == 0]
    some = [r for r in results if 0 < r["names"] < CERTAIN_NAMES]
    print(f"  reached {CERTAIN_NAMES} names (a confirmation): {len(worth)}")
    print(f"  gave back some names but not enough:            {len(some)}")
    print(f"  gave back nothing at all:                       {len(nothing)}")

    print(f"\n--- the {len(worth)} that confirmed: when the FIRST name arrived ---")
    firsts = Counter()
    for r in sorted(worth, key=lambda r: (r["first_name_at"] or 99)):
        firsts[r["first_name_at"]] += 1
        print(f"  {r['who'][:20]:21} {r['channel'][:18]:19} "
              f"first name at frame {str(r['first_name_at']):>4}, "
              f"certain at {str(r['certain_at']):>4}, read {r['read']:2}, "
              f"valorant frames {r['valorant_frames']}")
    print(f"\n  first-name frame positions: {dict(sorted(firsts.items(), key=lambda kv: (kv[0] is None, kv[0])))}")

    print("\n--- what an early stop would have cost ---")
    for cutoff in (3, 4, 5, 6, 7):
        lost = [r for r in worth
                if r["first_name_at"] is not None and r["first_name_at"] > cutoff]
        saved = sum(max(0, r["read"] - cutoff) for r in results
                    if r["names"] == 0)
        print(f"  stop after {cutoff} frames with no name at all: "
              f"saves {saved:4} frames, loses {len(lost)} confirmation(s)"
              + (f" ({', '.join(r['who'] for r in lost)})" if lost else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
