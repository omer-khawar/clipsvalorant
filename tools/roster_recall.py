"""Does the roster sweep actually see everyone who is streaming Valorant?

The five-minute budget turns on being able to say, locally and for nothing,
"this channel was not streaming Valorant when that match was played".
`twitch_live` can only say that if the sweep behind it sees everyone, and
there is a specific reason to doubt it: `/helix/streams?game_id=` paginates
in viewer order and the tail of a category churns under the cursor, so the
channels most likely to be dropped are the small ones - who are exactly the
lobby-mates this program exists to find.

So the claim is checked against an endpoint with no pagination in it.
`/helix/streams?user_id=` takes a hundred ids and answers authoritatively for
each one. Ask it of every channel this machine has heard of, and anything it
calls live on Valorant that the sweep has no row for is a miss, counted
rather than assumed.

Two recalls are reported and they answer different questions. The *sweep*
recall is one pass over the category, which is what a single sweep would
know. The *roster* recall is the accumulated table, which is what the scan
would actually consult - a channel missed by one pass is caught by the next
one, and only a channel missed by all of them is lost.

    .venv/Scripts/python.exe tools/roster_recall.py
"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipsvalorant import db  # noqa: E402
from clipsvalorant.config import load_config  # noqa: E402
from clipsvalorant.twitch import TwitchClient  # noqa: E402


def main() -> int:
    cfg = load_config(require_api_key=False)
    shared = db.shared_path(cfg.db_path)
    conn = sqlite3.connect(f"file:{shared.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    known = [r[0] for r in conn.execute("SELECT id FROM twitch_channel")]
    span = conn.execute(
        "SELECT MIN(first_seen_epoch) a, MAX(last_seen_epoch) b, "
        "COUNT(*) n, COUNT(DISTINCT channel_id) c FROM twitch_live").fetchone()
    if span["a"] is None:
        print("twitch_live is empty - nothing to check yet.")
        return 1
    print(f"roster: {span['c']} channels over {span['n']} broadcasts, "
          f"{(span['b'] - span['a']) / 3600:.1f}h of sweeping")
    print(f"known channels to ask about: {len(known)}")

    with TwitchClient(cfg.twitch_client_id, cfg.twitch_client_secret) as client:
        game_id = client.game_id("VALORANT")
        swept = {r["user_id"] for r in client.streams_in_game(game_id)}
        one_pass = client.requests
        print(f"one category sweep: {len(swept)} channels, {one_pass} requests")

        now = int(time.time())
        truth: set[str] = set()
        for i in range(0, len(known), 100):
            chunk = known[i:i + 100]
            try:
                got = client._get("/streams", {"user_id": chunk}).get("data", [])
            except Exception as exc:
                print(f"  ! batch at {i} failed: {str(exc)[:80]}")
                continue
            for row in got:
                if str(row.get("game_id")) == str(game_id):
                    truth.add(row["user_id"])
        print(f"authoritative pass: {client.requests - one_pass} requests, "
              f"{len(truth)} of them live on Valorant")

    # The accumulated table, asked the way a scan asks it: is there a
    # broadcast row whose interval contains this moment?
    rostered = {r[0] for r in conn.execute(
        "SELECT DISTINCT channel_id FROM twitch_live "
        "WHERE started_epoch <= ? AND last_seen_epoch >= ?",
        (now, now - 600))}
    conn.close()

    if not truth:
        print("nobody we know is live on Valorant; try again later.")
        return 1
    print()
    print(f"{'':<34}{'found':>8}{'missed':>8}{'recall':>9}")
    for label, got in (("one category sweep", swept),
                       ("the accumulated roster", rostered)):
        hit = len(truth & got)
        print(f"{label:<34}{hit:>8}{len(truth) - hit:>8}{hit / len(truth):>9.1%}")
    missed = sorted(truth - rostered)
    print(f"\nmissed by the roster: {len(missed)}")
    print("  " + " ".join(missed[:20]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
