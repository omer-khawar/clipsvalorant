"""Writing down who is live on Valorant, so the past can be queried later.

The expensive question this program asks Twitch is *did this channel have a
broadcast covering this match?*, and it asks it once per candidate channel:
3,243 of a hundred-match scan's 4,336 requests, which at 800 points a minute
is four and a half minutes of waiting before a frame is read. There is no
batch form of it - `/helix/videos` takes a list for `id` but honours only one
`user_id`, checked 2026-12-01.

So it is answered from a local index instead, and this module fills the
index. PLAN.md section C3 designed it and nothing ever built it:

    A VOD is retroactive: one created today describes a stream that already
    happened, so a nightly sweep loses nothing. Resolving "who was
    broadcasting during my match" is then a local interval query, zero API
    calls.

Two things are swept. The *roster* - who is live on Valorant right now - comes
from `/helix/streams?game_id=`, which paginates the entire category in 29
requests and 3.3 seconds (measured 2026-12-01, 2,340 distinct channels). That
is about 3.6% of the bucket at a sweep a minute, and it is the only way to
have a historical answer to "what game was this broadcast?", which PLAN.md
section 1 records that Twitch sells no endpoint for.

The *archive index* is the broadcast listings themselves, kept current in the
background for channels the roster knows about, so that a scan finds them
already on disk.

Nothing here is on anybody's critical path. A sweep that fails is a sweep that
did not happen, and the scan falls back to asking Twitch exactly as it does
today.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from clipsvalorant.twitch import TwitchClient, to_epoch

log = logging.getLogger(__name__)

# How often the roster is swept. The start of every interval is exact
# whatever this is - a stream row carries its own `started_at` - so this only
# decides how precisely the *end* of a broadcast is known, and the end is the
# side that matters least: a match inside [started_at, last_seen] is inside
# the broadcast whether or not the final minute was observed.
#
# Two minutes costs about 15 points a minute of an 800-point bucket. A scan
# running at the same time has the other 98%.
SWEEP_EVERY_S = 120

# A broadcast older than this cannot matter: Twitch deletes VODs at 14 days
# for an unsubscribed channel and 60 for a partner, and the scan's own window
# is a fortnight. Sixty days keeps the longest retention anyone has and stops
# the table growing without bound.
KEEP_LIVE_DAYS = 60

# How often the loop above actually calls `prune`. It had no caller at all
# until this was measured: 23,258 broadcast rows accumulated in the first
# 18.5 hours of unbroken sweeping, which is about 30,000 a day and 1.8
# million over the sixty days above - a few hundred megabytes on a box with
# 952 MB and onnxruntime already resident, and `live_during`'s index queries
# slowing down with it.
#
# Six hours rather than every sweep because `prune` filters `twitch_live` on
# `last_seen_epoch`, and the indexes on that table are
# `(started_epoch, last_seen_epoch)`, `started_epoch` and `channel_id` -
# none of which that predicate can use. So the delete is a table scan, which
# is fine twice a day and absurd every two minutes.
PRUNE_EVERY_S = 6 * 3600

# A sweep that lands later than this leaves a hole, and a hole is a stretch
# where "no broadcast" and "we were not looking" cannot be told apart. Three
# sweep periods, so one slow pass or one restart does not invalidate a
# fortnight of recording, and anything longer is treated as the index having
# been asleep.
MAX_SWEEP_GAP_S = 3 * SWEEP_EVERY_S

# The longest a Twitch broadcast can run, used only to put a floor under the
# interval query in `live_during` so SQLite can use the index. Twitch's own
# limit is 48 hours; generous is free here and a wrong-but-too-large value
# only costs a slightly wider range scan.
MAX_BROADCAST_S = 72 * 3600


@dataclass
class SweepReport:
    requests: int = 0
    rows: int = 0
    channels: int = 0
    new_streams: int = 0
    seconds: float = 0.0
    error: str = ""

    def summary(self) -> str:
        if self.error:
            return f"roster sweep failed: {self.error}"
        return (
            f"roster: {self.channels} channels live, {self.new_streams} new "
            f"broadcasts, {self.requests} requests, {self.seconds:.1f}s"
        )


def _remember_live_channel(conn: sqlite3.Connection, row: dict, now: str) -> None:
    """Note the channel behind a live stream without touching what we know of it.

    A stream row carries `user_login` and `user_name` and nothing else about
    the channel. In particular it has no bio, so this must coalesce rather
    than overwrite: `description IS NULL` means "never looked", and a sweep
    that wrote NULL over a bio already read would turn a fact into a question
    - the same reason `_remember_channel` coalesces.
    """
    conn.execute(
        "INSERT INTO shared.twitch_channel (id, login, display_name, first_seen, last_seen) "
        "VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "login = excluded.login, "
        "display_name = COALESCE(excluded.display_name, twitch_channel.display_name), "
        "last_seen = excluded.last_seen",
        (row.get("user_id"), row.get("user_login") or "", row.get("user_name") or "",
         now, now),
    )


def sweep_once(client: TwitchClient, conn: sqlite3.Connection,
               game_id: str) -> SweepReport:
    """One pass over the live category, written down as intervals.

    `first_seen_epoch` is kept beside `started_at` deliberately. They differ
    when a broadcast was already running before this machine started
    sweeping, and the difference is exactly the stretch of that broadcast we
    are trusting Twitch's own timestamp for rather than having observed. A
    later question about how far back the index is sound can be answered from
    the table instead of from a guess.
    """
    report = SweepReport()
    begun = time.time()
    before = client.requests
    try:
        rows = client.streams_in_game(game_id)
    except Exception as exc:
        report.error = str(exc)
        report.requests = client.requests - before
        report.seconds = time.time() - begun
        return report
    report.requests = client.requests - before
    now_epoch = int(time.time())
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    seen: set[str] = set()
    for row in rows:
        sid = str(row.get("id") or "")
        cid = str(row.get("user_id") or "")
        if not sid or not cid:
            continue
        started = to_epoch(row.get("started_at")) or now_epoch
        conn.execute(
            "INSERT INTO shared.twitch_live "
            "(stream_id, channel_id, login, game_id, title, started_epoch, "
            " last_seen_epoch, first_seen_epoch) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(stream_id) DO UPDATE SET "
            "last_seen_epoch = excluded.last_seen_epoch, "
            "title = COALESCE(excluded.title, twitch_live.title)",
            (sid, cid, row.get("user_login") or "", str(row.get("game_id") or ""),
             row.get("title") or "", started, now_epoch, now_epoch),
        )
        _remember_live_channel(conn, row, now)
        seen.add(cid)
        report.rows += 1
    conn.commit()
    # Asked of the table rather than inferred from rowcount, which SQLite
    # reports as 1 for the insert and 1 for the update alike.
    report.new_streams = conn.execute(
        "SELECT COUNT(*) FROM shared.twitch_live WHERE first_seen_epoch = ?",
        (now_epoch,),
    ).fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO shared.twitch_sweep (at_epoch, channels) "
        "VALUES (?,?)", (now_epoch, len(seen)))
    conn.commit()
    report.channels = len(seen)
    report.seconds = time.time() - begun
    return report


def prune(conn: sqlite3.Connection, *, days: int = KEEP_LIVE_DAYS,
          now: int | None = None) -> int:
    """Drop broadcasts and sweeps past the horizon. Returns rows deleted.

    `now` is injectable because every other function here takes it and this
    one did not, which is why it had no test: asked about synthetic epochs it
    compared them against the real clock and deleted the entire table.

    Pruning cannot shrink what the index vouches for. `covered_since` walks
    the sweeps backwards from now and stops at the first gap, so it reports
    the current unbroken run, and deleting rows from before the horizon
    cannot shorten that run unless the run is older than the horizon itself.
    If it ever were, the matches it used to cover would go back to being
    asked about one channel at a time - slower, and never wrong.
    """
    now = int(time.time()) if now is None else now
    cutoff = now - days * 86400
    cur = conn.execute("DELETE FROM shared.twitch_live WHERE last_seen_epoch < ?",
                       (cutoff,))
    gone = cur.rowcount or 0
    conn.execute("DELETE FROM shared.twitch_sweep WHERE at_epoch < ?", (cutoff,))
    conn.commit()
    return gone


def live_during(conn: sqlite3.Connection, start: int, end: int,
                *, game_id: str | None = None) -> dict[str, str]:
    """Channels whose broadcast overlapped [start, end], mapped to a stream id.

    An interval query and nothing else - this is the whole point of the
    table.

    The lower bound on `started_epoch` is not cosmetic. Written as the
    obvious `started_epoch <= end AND last_seen_epoch >= start`, SQLite can
    only use the leading column of the index and then walks every broadcast
    that ever began before this match - which on a fortnight of sweeping is
    most of the table, once per match. Bounding the start from below as well
    turns it into the short range scan it should have been, and the bound is
    sound because a Twitch broadcast cannot outlive `MAX_BROADCAST_S`.
    """
    sql = ("SELECT channel_id, stream_id FROM shared.twitch_live "
           "WHERE started_epoch BETWEEN ? AND ? AND last_seen_epoch >= ?")
    args: list[object] = [start - MAX_BROADCAST_S, end, start]
    if game_id:
        sql += " AND game_id = ?"
        args.append(game_id)
    return {r["channel_id"]: r["stream_id"] for r in conn.execute(sql, args)}


def live_during_if_covered(conn: sqlite3.Connection, start: int, end: int,
                           *, game_id: str | None = None,
                           now: int | None = None) -> set[str] | None:
    """Who was on Valorant during [start, end], or None if we were not watching.

    The None is the whole safety of this. A scan asking about a fortnight
    reaches back past the moment the index woke up, and an empty set there
    would read as "nobody in this match was streaming" - which would rule out
    every near-miss in every match older than the sweep, silently, and look
    exactly like a quiet afternoon. So coverage is answered first and the
    caller falls back to asking Twitch when the answer is no.

    Coverage is judged against the *start* of the match. A sweep that began
    halfway through it would miss a broadcast that had already stopped, and
    that broadcast is precisely the one holding the early rounds.
    """
    since = covered_since(conn, now=now)
    if since is None or since > start:
        return None
    return set(live_during(conn, start, end, game_id=game_id))


def covered_since(conn: sqlite3.Connection, *,
                  max_gap_s: int = MAX_SWEEP_GAP_S,
                  now: int | None = None) -> int | None:
    """How far back this index can be trusted, as an epoch, or None.

    Not the earliest row in the table, which is the tempting answer and the
    wrong one twice over. A broadcast already running when sweeping started
    contributes a `started_epoch` from before anything was observed, so the
    table reaches further back than the sweep does. And a sweeper that was
    down for a day leaves a hole that the rows either side of it say nothing
    about - every channel that began and ended inside the hole is missing,
    and a missing channel is indistinguishable from a channel that was not
    streaming, which is exactly the false negative this whole index must not
    manufacture.

    So the sweeps themselves are recorded and this walks them backwards from
    now, stopping at the first gap. What it returns is the start of the
    current unbroken run, and a scan older than that falls back to asking
    Twitch.
    """
    now = int(time.time()) if now is None else now
    rows = [r[0] for r in conn.execute(
        "SELECT at_epoch FROM shared.twitch_sweep ORDER BY at_epoch DESC")]
    if not rows or now - rows[0] > max_gap_s:
        return None
    unbroken = rows[0]
    for at in rows[1:]:
        if unbroken - at > max_gap_s:
            break
        unbroken = at
    return unbroken
