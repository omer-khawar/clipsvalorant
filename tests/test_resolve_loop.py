"""The shape of one match's resolve pass.

Every lookup here is a round trip the process spends idle, and there is one
name search per player plus one broadcast listing per candidate. Doing them
one at a time is what made a scan of a fortnight take as long as it did, so
they are issued together - and that restructuring is exactly the kind that
can quietly drop a player, double-count a channel, or turn "we could not
look" into "there was nothing there". These pin all three down.
"""

import threading
import time

import pytest

from clipsvalorant import db
from clipsvalorant.resolve import resolve_match
from clipsvalorant.twitch import Vod


def _hit(login, channel_id=None):
    """One row of /search/channels, which carries no bio - only /helix/users
    does. Modelled exactly, because a search hit that looked like it had read
    a bio would stop the bio ever being read."""
    return {"id": channel_id or f"id-{login}", "broadcaster_login": login,
            "display_name": login}


class FakeTwitch:
    """Records every call, and how many ran at once."""

    def __init__(self, *, videos_for=None, search_fails=(), videos_fails=()):
        self.videos_for = videos_for or {}
        self.search_fails = set(search_fails)
        self.videos_fails = set(videos_fails)
        self.searched: list[str] = []
        self.videos_calls: list[str] = []
        self._lock = threading.Lock()
        self.peak = 0
        self._live = 0

    def _enter(self):
        with self._lock:
            self._live += 1
            self.peak = max(self.peak, self._live)

    def _leave(self):
        with self._lock:
            self._live -= 1

    def search_channels(self, name, *, limit=20):
        self._enter()
        try:
            with self._lock:
                self.searched.append(name)
            if name in self.search_fails:
                raise RuntimeError("twitch said no")
            return [_hit(name.lower())]
        finally:
            self._leave()

    def videos(self, channel_id, *, limit=100, kind="archive"):
        self._enter()
        try:
            with self._lock:
                self.videos_calls.append(channel_id)
            if channel_id in self.videos_fails:
                raise RuntimeError("videos exploded")
            return self.videos_for.get(channel_id, [])
        finally:
            self._leave()

    def users(self, *, logins=None, ids=None):
        return []

    def live_now(self, channel_ids):
        return {}

    def channel_clips(self, channel_id, started, ended):
        return []

    def clips_in_window(self, *a, **k):
        return []


@pytest.fixture
def resolved(cfg, sample_match):
    """Run resolve_match over the fixture lobby with a fake Twitch."""
    from clipsvalorant.ingest import persist_match

    me = sample_match.players[0]
    with db.session(cfg.db_path) as conn:
        persist_match(conn, sample_match, my_name=me.name, my_tag=me.tag,
                      region=cfg.region)
        conn.commit()

    def run(twitch, *, report=None, **kwargs):
        """`report` is passed in by the tests that run two matches over one
        scan's memory, because what those assert on accumulates across both."""
        from clipsvalorant.resolve import ResolveReport
        report = report if report is not None else ResolveReport()
        kwargs.setdefault("watcher", None)
        kwargs.setdefault("game_id", None)
        with db.session(cfg.db_path) as conn:
            resolve_match(
                conn, twitch, sample_match,
                my_puuid=me.puuid, report=report, **kwargs,
            )
        return report

    run.me = me
    return run


def test_every_lobby_member_is_searched_for(resolved, sample_match):
    """Nine other players, nine searches. Issuing them together must not
    drop one, and a dropped player is a streamer never found."""
    tw = FakeTwitch()
    report = resolved(tw)
    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    assert report.players_checked == len(others)
    assert sorted(tw.searched) == sorted(p.name for p in others)


def test_the_searches_actually_overlap(resolved):
    """The whole point of the change. One at a time is nine round trips.

    Proved with a barrier rather than a stopwatch: if the searches were still
    issued one after another, the first would wait for partners that cannot
    arrive and the barrier would time out.
    """
    gate = threading.Barrier(3, timeout=5)
    reached = []

    class Blocking(FakeTwitch):
        def search_channels(self, name, *, limit=20):
            with self._lock:
                self.searched.append(name)
            try:
                gate.wait()
                reached.append(name)
            except threading.BrokenBarrierError:
                pytest.fail("searches did not overlap: they are still serial")
            return [_hit(name.lower())]

    resolved(Blocking())
    assert len(reached) >= 3


def test_one_players_failed_search_does_not_cost_the_others(resolved, sample_match):
    """A thread pool that lets one exception escape loses the whole lobby."""
    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    doomed = others[0].name
    tw = FakeTwitch(search_fails={doomed})
    report = resolved(tw)

    assert any(doomed in err and "search failed" in err for err in report.errors)
    # everyone else still got looked at
    assert len(tw.videos_calls) >= len(others) - 1


def test_a_channel_is_asked_for_its_broadcasts_once(resolved, sample_match):
    """A name search routinely returns the same big streamer for several
    players. Fetching their listing once per candidate is pure waste."""
    class Collides(FakeTwitch):
        def search_channels(self, name, *, limit=20):
            self._enter()
            try:
                with self._lock:
                    self.searched.append(name)
                # Every player's name resolves to one channel: the extreme of
                # the real case, where one big streamer answers to several
                # lobby names at once.
                return [_hit(name.lower(), "shared-id")]
            finally:
                self._leave()

    tw = Collides()
    resolved(tw)
    assert len(tw.searched) > 1, "the lobby was not searched"
    assert tw.videos_calls.count("shared-id") == 1


def test_a_failed_listing_is_reported_not_read_as_no_broadcast(resolved, sample_match):
    """"We could not look" and "there was nothing there" are the two answers
    this program most needs to tell apart - the whole verdict ladder rests on
    it. A prefetch that swallowed the error would turn every outage into a
    confident rejection."""
    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    broken = f"id-{others[0].name.lower()}"
    tw = FakeTwitch(videos_fails={broken})
    report = resolved(tw)
    assert any("videos failed" in err and "videos exploded" in err
               for err in report.errors)


def test_a_lobby_with_no_candidates_asks_for_no_listings(resolved):
    class Nothing(FakeTwitch):
        def search_channels(self, name, *, limit=20):
            with self._lock:
                self.searched.append(name)
            return []

    tw = Nothing()
    resolved(tw)
    assert tw.videos_calls == []


def test_a_covering_broadcast_still_reaches_the_evidence(resolved, sample_match):
    """The restructure must not change what gather_evidence sees."""
    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    target = others[0]
    cid = f"id-{target.name.lower()}"
    start = int(sample_match.metadata.started_at.timestamp())
    vod = Vod(id="v9", channel_id=cid, stream_id=None, title="valorant ranked",
              created_at="", created_epoch=start - 600, duration_s=7200, url="")
    tw = FakeTwitch(videos_for={cid: [vod]})
    report = resolved(tw)

    filed = [c for c in report.candidates + report.confirmed
             if c.channel_id == cid]
    assert filed, "the candidate with a covering broadcast was not filed"
    assert filed[0].evidence.vod_overlap_s > 0


# ------------------------------------------- opening the broadcasts together

class _Frames:
    """Stands in for FrameReader, recording how the playlists were asked for."""

    def __init__(self):
        self.prefetched: list[list[str]] = []
        self.singles: list[str] = []
        self.order: list[str] = []
        self.looked: list[tuple[str, list[float]]] = []

    def prefetch_playlists(self, vod_ids, **kw):
        ids = list(vod_ids)
        self.prefetched.append(ids)
        self.order.append("prefetch")

    def playlist(self, vod_id):
        self.singles.append(vod_id)
        return "http://example.invalid/x.m3u8"

    def iter_frames(self, vod_id, offsets, **kw):
        self.order.append(f"look:{vod_id}")
        offsets = list(offsets)
        self.looked.append((vod_id, offsets))
        for off in offsets:
            yield off, None


class _Reader:
    available = True

    def read(self, path):
        return None


class _Watcher:
    def __init__(self):
        self.frames = _Frames()
        self.reader = _Reader()
        self.limit = 4
        self.ready = True
        # A machine too small to read two frames at once, which is the shape
        # the deployed box has and the one worth testing by default.
        self.spares = ()


def _vods_for(cands):
    return sorted({c.channel_id for c in cands})


def test_every_broadcast_is_opened_before_any_of_them_is_read(resolved, sample_match):
    """Resolving one VOD's playlist is about two and a half seconds of pure
    waiting - half of it yt-dlp starting up - so doing them one at a time
    inside the loop is the longest avoidable stall in a scan."""
    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    start = int(sample_match.metadata.started_at.timestamp())
    vods = {}
    for i, p in enumerate(others[:3]):
        cid = f"id-{p.name.lower()}"
        vods[cid] = [Vod(id=f"v{i}", channel_id=cid, stream_id=None,
                         title="valorant ranked", created_at="",
                         created_epoch=start - 600, duration_s=7200, url="")]
    watcher = _Watcher()
    resolved(FakeTwitch(videos_for=vods), watcher=watcher)

    assert watcher.frames.prefetched, "the playlists were never opened together"
    asked = [v for batch in watcher.frames.prefetched for v in batch]
    assert sorted(asked) == sorted(f"v{i}" for i in range(3)), asked

    # and nothing was read before they were all open
    first_look = next(i for i, step in enumerate(watcher.frames.order)
                      if step.startswith("look:"))
    assert watcher.frames.order[:first_look].count("prefetch") >= 1


def test_a_lobby_with_no_broadcasts_opens_nothing(resolved):
    watcher = _Watcher()
    resolved(FakeTwitch(), watcher=watcher)
    assert all(batch == [] for batch in watcher.frames.prefetched)
    assert not any(s.startswith("look:") for s in watcher.frames.order)


def test_the_summary_counts_likely_apart_from_unverified():
    """`candidates` holds two different things, and only one of them is shown.

    Reported from a real scan: the line said five confirmed and five
    unverified, so ten were expected on a page that only ever shows
    confirmed and likely. Counting them together turns "we could not judge
    this one" into a promise of something to watch.
    """
    from types import SimpleNamespace

    from clipsvalorant.resolve import ResolveReport

    report = ResolveReport()
    for verdict in ("confirmed", "likely", "unconfirmed", "unconfirmed", "rejected"):
        report.file(SimpleNamespace(verdict=verdict))

    assert len(report.confirmed) == 1
    assert len(report.likely) == 1
    assert len(report.unverified) == 2
    assert len(report.candidates) == 3  # likely and unconfirmed, as before

    line = report.summary()
    assert "1 confirmed" in line and "1 likely" in line
    assert "2 unverified" in line


# ------------------------------------------- where in the broadcast we look

def test_frames_are_sampled_where_the_match_is_not_where_its_timestamp_says(
    resolved, sample_match
):
    """`metadata.started_at` is the queue pop, not the first round.

    The map finishes loading about a hundred seconds later - 101, 109 and 125
    on the three broadcasts that were measured - so sampling at
    `started_at + time_in_match` aims every frame a buy phase and most of a
    round early. The round-end scoreboard is the one frame that returns all
    ten names at once, and it was being missed by more than a round, which is
    why confirming the same streamer twice could come out differently.

    The same ten frames, pointed at the right seconds: no extra call, no extra
    second, and `calibrate.FALLBACK_SHIFT_S` is the median of the three.
    """
    from clipsvalorant import calibrate

    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    target = others[0]
    cid = f"id-{target.name.lower()}"
    start = int(sample_match.metadata.started_at.timestamp())
    vod = Vod(id="v1", channel_id=cid, stream_id=None, title="valorant ranked",
              created_at="", created_epoch=start - 600, duration_s=7200, url="")
    watcher = _Watcher()
    resolved(FakeTwitch(videos_for={cid: [vod]}), watcher=watcher)

    looked = [offs for vid, offs in watcher.frames.looked if vid == "v1"]
    assert looked, "the broadcast was never opened"
    offsets = looked[0]
    # Every sample is the naive offset plus the shift, and the first kill of
    # the fixture match is 12s in - so without the shift one of these would
    # land at 600 + 14, before the map had finished loading.
    assert min(offsets) > 600 + calibrate.FALLBACK_SHIFT_S
    naive = [o - calibrate.FALLBACK_SHIFT_S for o in offsets]
    assert all(o >= 600 for o in naive)


# ------------------------------- what an interrupted scan leaves behind

MATCH_ID = "11111111-2222-3333-4444-555555555555"

# An hour ago on the real clock, because `last_resolved_at` is written with
# the real clock too. A fixed epoch for one and `utcnow()` for the other
# makes "resolved a moment ago" read as weeks stale, which is how the first
# version of this test passed while proving nothing.
STARTED = int(time.time()) - 3600


class _StubTwitch:
    """Enough of a client for the loop to turn over. The lookups are not
    what these tests are about - where the bookkeeping lands is."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def game_id(self, name):
        return "valorant"


def _one_match(cfg, payload, match_id=None):
    """One real match on disk, never looked at, ready to be resolved."""
    import json

    with db.session(cfg.db_path) as conn:
        conn.execute(
            "INSERT INTO match (id, started_at, started_at_epoch, ingested_at, "
            "raw_json) VALUES (?,?,?,?,?)",
            (match_id or MATCH_ID, "", STARTED, "", json.dumps(payload["data"])),
        )
        conn.commit()


def _bookkeeping(cfg):
    with db.session(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT last_resolved_at, resolve_attempts, resolve_finished FROM match"
        ).fetchone()
    return row["last_resolved_at"], row["resolve_attempts"]


def _finished(cfg):
    with db.session(cfg.db_path) as conn:
        return conn.execute(
            "SELECT resolve_finished AS n FROM match").fetchone()["n"]


@pytest.fixture()
def loop(cfg, sample_payload, monkeypatch):
    """A database with one match in it and no network underneath."""
    from clipsvalorant import resolve as resolve_mod

    _one_match(cfg, sample_payload)
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())
    return cfg


def test_the_attempt_is_recorded_before_the_work_not_after(loop, monkeypatch):
    """The failure this prevents is a scan that resumes perfectly and never
    advances. A host that stops part-way through a match used to leave no
    trace the match had been tried at all, so the next run chose the same
    one, died in the same place, and went on doing that forever."""
    from clipsvalorant import resolve as resolve_mod

    during: list[int] = []

    def peek(conn, *a, **k):
        during.append(
            conn.execute("SELECT resolve_attempts AS n FROM match").fetchone()["n"]
        )

    monkeypatch.setattr(resolve_mod, "resolve_match", peek)
    resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)

    assert during == [1], "the attempt was not on disk while the work was running"


def test_an_interrupted_match_keeps_its_attempt_but_no_resolved_stamp(
    loop, monkeypatch
):
    """`resolve_attempts` answers "how often did we start",
    `resolve_finished` answers "how often did we get to the end", and
    `last_resolved_at` answers "did we ever". A match killed part-way has to
    say yes to the first and no to the others, or the due-list cannot tell a
    match nobody has looked at from one that defeats every run it meets."""
    from clipsvalorant import resolve as resolve_mod

    def die(*a, **k):
        raise RuntimeError("the host stopped")

    monkeypatch.setattr(resolve_mod, "resolve_match", die)
    resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)

    stamped, attempts = _bookkeeping(loop)
    assert attempts == 1, "an interrupted match left no record of the attempt"
    assert stamped is None, "a match that never finished was stamped resolved"
    assert _finished(loop) == 0, "an interrupted start was counted as a look"


def test_one_match_failing_does_not_cost_the_rest_of_the_scan(loop, monkeypatch,
                                                              sample_payload):
    """A scan is a few dozen matches and anything can go wrong in one of
    them. Letting that escape aborts the run, so every match behind it is
    never reached - and they all still look settled afterwards, because the
    thing that would have marked them due is the look they never got."""
    from clipsvalorant import resolve as resolve_mod

    seen: list[str] = []

    def one_bad(conn, client, match, **kwargs):
        seen.append(match.id)
        if len(seen) == 1:
            raise RuntimeError("that one went wrong")

    _one_match(loop, sample_payload, match_id="second-match")
    monkeypatch.setattr(resolve_mod, "resolve_match", one_bad)
    report = resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)

    assert len(seen) == 2, "the scan stopped at the match that failed"
    assert any("went wrong" in e for e in report.errors)


def test_a_match_that_defeats_every_run_is_eventually_left_alone(loop, monkeypatch):
    """There still has to be a ceiling on being interrupted, or one match too
    slow to finish inside the window blocks everything behind it: every
    resumed scan picks it first, dies in the same place, and no later match
    is ever reached. It is simply a much weaker ceiling than the one on real
    looks, because the usual reason a start does not finish - a deploy, a
    host that stops on a timer - says nothing about the match."""
    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.sweep import MAX_ATTEMPTS, MAX_STARTS, matches_due

    monkeypatch.setattr(resolve_mod, "resolve_match",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cut off")))

    assert MAX_STARTS > MAX_ATTEMPTS

    for _ in range(MAX_ATTEMPTS):
        resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)
    with db.session(loop.db_path) as conn:
        due, _, _ = matches_due(conn, need_highlight=False)
    assert due, "being interrupted five times settled a match nobody examined"

    for _ in range(MAX_STARTS - MAX_ATTEMPTS):
        resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)
    with db.session(loop.db_path) as conn:
        due, _, _ = matches_due(conn, need_highlight=False)
    assert due == [], "a match that can never finish is still being retried"


def test_a_match_that_finishes_is_stamped_and_then_skipped(loop, monkeypatch):
    """The other half of the same contract, and the whole of picking up
    where a scan left off: a match that got to the end is not asked again,
    which is what makes a resumed scan shorter than the one it follows."""
    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.sweep import matches_due

    monkeypatch.setattr(resolve_mod, "resolve_match", lambda *a, **k: None)
    resolve_mod.resolve_recent(loop, limit=5, watch_vods=False)

    stamped, attempts = _bookkeeping(loop)
    assert stamped is not None, "a finished match was not stamped as resolved"
    assert attempts == 1

    with db.session(loop.db_path) as conn:
        due, _, settled = matches_due(conn, need_highlight=False)
    assert due == [], "a match resolved a moment ago was offered up again"
    assert settled == 1


# ------------------------------------- what the scan only has to ask once

def test_a_channel_is_listed_once_for_the_whole_scan(resolved, sample_match):
    """The measurement that made this worth doing. A cold fourteen-day scan
    of the author's account made 1,191 broadcast-listing calls covering 920
    distinct channels, and asked about one channel 29 separate times - once
    per match
    it was a candidate in. A listing cannot change inside one scan, and a
    listing taken now is a complete answer about any match that has already
    finished, so the second match must spend nothing."""
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = FakeTwitch()
    report = ResolveReport()
    shared = Lookups(tw, report)

    resolved(tw, lookups=shared, report=report)
    first = len(tw.videos_calls)
    assert first > 0, "the first match listed nothing"

    # The same lobby again, which is what a five-stack's evening looks like.
    resolved(tw, lookups=shared, report=report)

    assert len(tw.videos_calls) == first, "the second match listed them again"
    assert report.listings_reused >= first


def test_a_name_is_searched_once_for_the_whole_scan(resolved, sample_match):
    """333 name searches covered 225 distinct names on that same scan. A
    lobby-mate who turns up in four matches is one question, not four."""
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = FakeTwitch()
    report = ResolveReport()
    shared = Lookups(tw, report)

    resolved(tw, lookups=shared, report=report)
    first = len(tw.searched)
    assert first > 0

    resolved(tw, lookups=shared, report=report)
    assert len(tw.searched) == first, "the second match searched the names again"


def test_a_failed_search_is_still_reported_in_a_later_match(resolved, sample_match):
    """Remembering an answer must not swallow it. "We could not look" has to
    keep arriving as an error every match it affects, or a scan quietly
    reports a lobby it never managed to search."""
    from clipsvalorant.resolve import Lookups, ResolveReport

    others = [p for p in sample_match.players if p.puuid != resolved.me.puuid]
    doomed = others[0].name
    tw = FakeTwitch(search_fails={doomed})
    report = ResolveReport()
    shared = Lookups(tw, report)

    resolved(tw, lookups=shared, report=report)
    resolved(tw, lookups=shared, report=report)

    failures = [e for e in report.errors if doomed in e and "search failed" in e]
    assert len(failures) == 2, "the second match did not say it could not look"
    assert tw.searched.count(doomed) == 1, "and it should not have asked twice"


def test_bios_arrive_in_one_request_not_one_each(resolved, sample_match,
                                                 sample_payload):
    """/helix/users takes a hundred ids and was being called with one, so a
    lobby of forty candidates was forty round trips in a row.

    Every candidate here has a broadcast covering the match, because that is
    the only kind whose bio is ever read - see the test below, which pins the
    other half of the same rule.
    """
    from clipsvalorant.resolve import Lookups, ResolveReport

    class Bios(FakeTwitch):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.user_calls: list[int] = []

        def search_channels(self, name, *, limit=20):
            self._enter()
            try:
                with self._lock:
                    self.searched.append(name)
                # A distinct channel per player, so there is something to batch.
                return [_hit(name.lower(), f"id-{name.lower()}")]
            finally:
                self._leave()

        def videos(self, channel_id, *, limit=100, kind="archive"):
            with self._lock:
                self.videos_calls.append(channel_id)
            return [_vod_over(sample_payload, f"v-{channel_id}", channel_id)]

        def users(self, *, logins=None, ids=None):
            with self._lock:
                self.user_calls.append(len(ids or []))
            return [{"id": cid, "broadcaster_login": "x", "display_name": "x",
                     "description": ""} for cid in (ids or [])]

    tw = Bios()
    report = ResolveReport()
    resolved(tw, lookups=Lookups(tw, report), report=report)

    assert tw.user_calls, "nobody's bio was read at all"
    assert len(tw.user_calls) == 1, f"one call expected, got {tw.user_calls}"
    assert tw.user_calls[0] > 1, "the batch held a single id"


def test_no_bio_is_bought_for_a_channel_with_no_broadcast(resolved,
                                                          sample_match):
    """A bio can only change a verdict that got as far as a covering broadcast.

    `gather_evidence` returns before it reads one otherwise, so every bio
    bought for a channel with no archive was spent on nothing. Batching hid
    it: /helix/users takes a hundred ids, which made each bio look free while
    multiplying how many were bought. Measured on a cold hundred-match scan,
    211 requests covering 8,786 channels to answer a question about the 208
    of them that had a broadcast at all.
    """
    from clipsvalorant.resolve import Lookups, ResolveReport

    class Bios(FakeTwitch):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.user_calls: list[int] = []

        def users(self, *, logins=None, ids=None):
            with self._lock:
                self.user_calls.append(len(ids or []))
            return []

    tw = Bios()           # FakeTwitch.videos answers [] for every channel
    report = ResolveReport()
    resolved(tw, lookups=Lookups(tw, report), report=report)

    assert tw.videos_calls, "the listings were not even asked for"
    assert tw.user_calls == [], f"bios bought for nobody: {tw.user_calls}"


def test_the_next_match_is_looked_up_while_this_one_is_being_read(cfg,
                                                                  sample_payload,
                                                                  monkeypatch):
    """A scan alternates between waiting on Twitch and reading frames, and
    the two share nothing - one is a socket, the other is OCR on the CPU.
    Run a match ahead, the waiting happens inside the reading instead of
    beside it. This proves the lookups for the second match really are
    issued before the first match has finished being resolved."""
    import threading

    from clipsvalorant import resolve as resolve_mod

    _one_match(cfg, sample_payload)
    _one_match(cfg, sample_payload, match_id="second-match")

    searched: list[str] = []
    prefetch_happened = threading.Event()
    overlapped: list[bool] = []

    class Watching(_StubTwitch):
        def search_channels(self, name, *, limit=20):
            searched.append(name)
            prefetch_happened.set()
            return []

    monkeypatch.setattr(resolve_mod, "TwitchClient", lambda *a, **k: Watching())

    def slow_first(conn, client, match, **kwargs):
        """Stands in for Layer 5, which is where a real scan spends its time.

        `resolve_match` is replaced, so nothing else in this scan asks Twitch
        anything. A search arriving while this is running can only have come
        from the thread working a match ahead - and if no such thread exists,
        this waits out the timeout and says so.
        """
        overlapped.append(prefetch_happened.wait(timeout=5))

    monkeypatch.setattr(resolve_mod, "resolve_match", slow_first)
    resolve_mod.resolve_recent(cfg, limit=5, watch_vods=False)

    assert overlapped and overlapped[0], (
        "the first match finished without the second match's lookups being "
        "issued: the scan is still waiting on Twitch and reading frames in turn"
    )
    assert searched, "the prefetch thread asked Twitch nothing at all"


def test_a_prefetch_that_fails_is_not_allowed_to_fail_the_scan(cfg,
                                                               sample_payload,
                                                               monkeypatch):
    """Running ahead is a hint. Whatever it manages to fetch is already in
    hand when its turn comes, and whatever it does not is fetched then - so
    a prefetch that explodes may cost speed and nothing else."""
    from clipsvalorant import resolve as resolve_mod

    _one_match(cfg, sample_payload)
    _one_match(cfg, sample_payload, match_id="second-match")

    class Exploding(_StubTwitch):
        def search_channels(self, name, *, limit=20):
            raise RuntimeError("twitch fell over")

    monkeypatch.setattr(resolve_mod, "TwitchClient", lambda *a, **k: Exploding())
    monkeypatch.setattr(resolve_mod, "resolve_match", lambda *a, **k: None)

    report = resolve_mod.resolve_recent(cfg, limit=5, watch_vods=False)
    assert report.matches_checked == 2, "a failing prefetch stopped the scan"


def test_a_match_that_arrives_late_is_still_judged_in_this_scan(
        cfg, monkeypatch, sample_payload):
    """Ingest no longer buys every match before the resolve starts.

    The ones no bulk slice could reach are fetched on a thread while the
    broadcasts are read, so they land in the database after the loop has
    already been handed its list. `more` is how they get judged anyway, and
    without it they would sit unresolved until the next scan - which is the
    behaviour that made re-typing a Riot ID look as though it did nothing."""
    import clipsvalorant.resolve as resolve_mod

    _one_match(cfg, sample_payload, match_id="first")
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())

    seen: list[str] = []

    def record(conn, client, match, **kwargs):
        seen.append(kwargs.get("match_id") or match.metadata.match_id)

    monkeypatch.setattr(resolve_mod, "resolve_match", record)

    arrived = []

    def more(conn):
        """Stands in for the ingest thread: the match appears only now."""
        if arrived:
            return []
        arrived.append(True)
        _one_match(cfg, sample_payload, match_id="late")
        return ["late"]

    report = resolve_mod.resolve_recent(
        cfg, match_ids=["first"], watch_vods=False, more=more)

    assert report.matches_checked == 2, (
        "the match that arrived during the scan was never looked at"
    )
    assert len(seen) == 2


def test_the_later_matches_reuse_the_memory_the_scan_already_built(
        cfg, monkeypatch, sample_payload):
    """The whole reason `more` exists rather than a second resolve_recent.

    A scan's Twitch bill is about nine name searches and thirty-four
    broadcast listings a match, and Lookups is what stops the same channel
    being asked about once per match it appears in. Starting a second
    resolve would start from an empty memory and buy all of it again."""
    import clipsvalorant.resolve as resolve_mod

    _one_match(cfg, sample_payload, match_id="first")

    searched: list[str] = []

    class Counting(_StubTwitch):
        def search_channels(self, name, *, limit=20):
            searched.append(name)
            return []

    monkeypatch.setattr(resolve_mod, "TwitchClient", lambda *a, **k: Counting())

    # Both waves are the same lobby, so a shared memory means the second one
    # asks Twitch nothing at all.
    real = resolve_mod.resolve_match
    waves: list[int] = []

    def watching(conn, client, match, **kwargs):
        lookups = kwargs.get("lookups")
        assert lookups is not None, "the loop must pass its memory down"
        waves.append(len(searched))
        return real(conn, client, match, **kwargs)

    monkeypatch.setattr(resolve_mod, "resolve_match", watching)

    arrived = []

    def more_once(conn):
        if arrived:
            return []
        arrived.append(True)
        _one_match(cfg, sample_payload, match_id="late")
        return ["late"]

    resolve_mod.resolve_recent(
        cfg, match_ids=["first"], watch_vods=False, more=more_once)

    assert len(waves) == 2, "both waves should have run"
    assert waves[1] == len(searched), (
        "the second wave searched names the first wave had already bought"
    )


def test_a_more_that_fails_does_not_lose_the_scan(cfg, monkeypatch,
                                                  sample_payload):
    """It is fed by a thread doing network work, so it can raise. Every
    match already judged is already committed, and a scan that threw away a
    finished resolve because the tail failed would be worse than one that
    says the tail is missing."""
    import clipsvalorant.resolve as resolve_mod

    _one_match(cfg, sample_payload, match_id="first")
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())
    monkeypatch.setattr(resolve_mod, "resolve_match",
                        lambda *a, **k: None)

    def more(conn):
        raise RuntimeError("the ingest thread died")

    report = resolve_mod.resolve_recent(
        cfg, match_ids=["first"], watch_vods=False, more=more)

    assert report.matches_checked == 1
    assert any("the ingest thread died" in e for e in report.errors), (
        "a failed tail must be said out loud, not swallowed"
    )


# ---- resolving the next match's broadcasts while this one is read ---------
#
# `ytdlp playlist` was 49.5s of a 418s cold scan: 17 calls, one per broadcast
# opened, about 2.4s each of a subprocess starting and then waiting on
# Twitch, sitting on the critical path immediately in front of the frames
# that need it. There is nothing to batch it with inside one lobby - a lobby
# almost never has two broadcasts worth opening - so the only way to stop
# paying for it is to pay for it earlier, on the thread already running a
# match ahead.
#
# What these pin down is which VOD ids that thread chooses, because that is
# the half that can be wrong without anything reporting it: too few and the
# saving quietly disappears, too many and every candidate costs a Python
# interpreter on the common case, which is the wrong person.


class _WarmFrames:
    """Stands in for FrameReader, recording which playlists were asked for."""

    def __init__(self):
        self.asked: list[list[str]] = []
        self.workers: list[int] = []
        self._lock = threading.Lock()

    def prefetch_playlists(self, vod_ids, *, workers=6):
        with self._lock:
            self.asked.append(list(vod_ids))
            self.workers.append(workers)


class _WarmWatcher:
    def __init__(self):
        self.frames = _WarmFrames()
        self.reader = None
        self.limit = 10


class _Lookups:
    """Only the one method the playlist warmer uses."""

    def __init__(self, listings):
        self.listings = listings

    def listings_for(self, channel_ids):
        return {cid: self.listings[cid] for cid in channel_ids
                if isinstance(self.listings.get(cid), list)}


def _landed(value):
    from concurrent.futures import Future

    fut: "Future" = Future()
    fut.set_result(value)
    return fut


def _vod_over(payload, vod_id, channel_id, *, offset=-60, duration_s=7200):
    """A broadcast positioned relative to the fixture match's own clock."""
    from clipsvalorant.models import Match
    from clipsvalorant.resolve import match_window

    start, _ = match_window(Match.model_validate(payload["data"]))
    return Vod(id=vod_id, channel_id=channel_id, stream_id=None,
               title="VALORANT", created_at="",
               created_epoch=start + offset, duration_s=duration_s, url="")


def _row(payload):
    import json

    return {"raw_json": json.dumps(payload["data"])}


def test_the_next_matchs_broadcast_is_resolved_before_the_match_is_reached(
        sample_payload):
    """The contract: by the time a match is read, its playlist is in hand."""
    from clipsvalorant import resolve as resolve_mod

    watcher = _WarmWatcher()
    lookups = _Lookups({"chan-a": [_vod_over(sample_payload, "vod-a", "chan-a")]})

    resolve_mod._warm_vods(lookups, watcher, _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))

    assert watcher.frames.asked == [["vod-a"]], (
        "the broadcast covering the next match was not resolved ahead of it"
    )


def test_the_warmer_opens_the_same_broadcast_the_match_itself_would(
        sample_payload):
    """Two copies of "which broadcast holds this match" would drift silently.

    A drifted copy resolves the playlist for a VOD nobody opens while the one
    that is opened pays the full 2.4s, and the scan is slower with nothing
    anywhere saying why. Both sides go through `covering_vod`, so this feeds
    it a channel where the longer broadcast is the wrong answer: one that ran
    for two hours and stopped before the match began, beside a shorter one
    sitting on top of it.
    """
    from clipsvalorant import resolve as resolve_mod

    before = _vod_over(sample_payload, "vod-early", "chan-a",
                       offset=-7200, duration_s=7000)
    over = _vod_over(sample_payload, "vod-over", "chan-a",
                     offset=-30, duration_s=3600)

    watcher = _WarmWatcher()
    lookups = _Lookups({"chan-a": [before, over]})
    resolve_mod._warm_vods(lookups, watcher, _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))

    assert watcher.frames.asked == [["vod-over"]], (
        "the warmer picked a broadcast the match would not have opened"
    )


def test_a_channel_with_no_covering_broadcast_costs_no_subprocess(
        sample_payload):
    """56 of every 67 candidates are the wrong person and read nothing.

    Speculating a playlist for each would spend a Python interpreter per
    candidate - roughly 50MB and 1.25s of start-up - on the common case,
    which is the one shape of this change that could make a scan worse.
    """
    from clipsvalorant import resolve as resolve_mod

    watcher = _WarmWatcher()
    lookups = _Lookups({"chan-a": [_vod_over(sample_payload, "old", "chan-a",
                                             offset=-99999, duration_s=60)]})
    resolve_mod._warm_vods(lookups, watcher, _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))

    assert watcher.frames.asked == [], "a non-covering broadcast was resolved"


def test_only_this_matchs_candidates_are_speculated_on(sample_payload):
    """By the end of a fortnight the scan holds 920 channels' listings.

    Choosing covering broadcasts out of all of them rather than out of the
    channels this match makes candidates of would speculate on channels that
    are not candidates here at all, one subprocess each. `warm` reports its
    candidate set for exactly this reason.
    """
    from clipsvalorant import resolve as resolve_mod

    watcher = _WarmWatcher()
    lookups = _Lookups({
        "chan-a": [_vod_over(sample_payload, "vod-a", "chan-a")],
        "chan-stranger": [_vod_over(sample_payload, "vod-stranger",
                                    "chan-stranger")],
    })
    resolve_mod._warm_vods(lookups, watcher, _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))

    assert watcher.frames.asked == [["vod-a"]], (
        "a channel that is not a candidate in this match was resolved anyway"
    )


def test_the_number_of_broadcasts_warmed_has_a_ceiling(sample_payload):
    """17 broadcasts were opened across 90 matches, so eight in one lobby is
    already far past anything measured. Past the ceiling, resolving more is
    speculation bought with a subprocess each."""
    from clipsvalorant import resolve as resolve_mod

    listings = {
        f"chan-{i}": [_vod_over(sample_payload, f"vod-{i}", f"chan-{i}")]
        for i in range(resolve_mod.MAX_WARM_VODS + 5)
    }
    watcher = _WarmWatcher()
    resolve_mod._warm_vods(_Lookups(listings), watcher, _row(sample_payload),
                           "TestMe", "0001", _landed(set(listings)))

    assert len(watcher.frames.asked[0]) == resolve_mod.MAX_WARM_VODS


def test_warming_broadcasts_is_a_hint_and_cannot_fail_a_scan(sample_payload):
    """Everything on this thread is optional: `playlist` is what the match
    calls, and it answers from this cache only if the answer is there."""
    from concurrent.futures import Future

    from clipsvalorant import resolve as resolve_mod

    class Angry(_Lookups):
        def listings_for(self, channel_ids):
            raise RuntimeError("the lookups fell over")

    resolve_mod._warm_vods(Angry({}), _WarmWatcher(), _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))

    broken: "Future" = Future()
    broken.set_exception(RuntimeError("the lookups never landed"))
    resolve_mod._warm_vods(_Lookups({}), _WarmWatcher(), _row(sample_payload),
                           "TestMe", "0001", broken)


def test_nothing_is_warmed_without_an_ocr_engine(sample_payload):
    """No watcher means no frames will be read, so no playlist is wanted."""
    from clipsvalorant import resolve as resolve_mod

    resolve_mod._warm_vods(_Lookups({}), None, _row(sample_payload),
                           "TestMe", "0001", _landed({"chan-a"}))


def test_a_lobby_the_warmer_knows_nothing_about_warms_nothing(sample_payload):
    """`warm` returns None when it could not search at all, and an empty set
    when the lobby made no candidates. Neither is a reason to go looking
    through every listing the scan happens to hold."""
    from clipsvalorant import resolve as resolve_mod

    watcher = _WarmWatcher()
    lookups = _Lookups({"chan-a": [_vod_over(sample_payload, "vod-a", "chan-a")]})
    for nothing in (None, set()):
        resolve_mod._warm_vods(lookups, watcher, _row(sample_payload),
                               "TestMe", "0001", _landed(nothing))
    assert watcher.frames.asked == []


def test_a_small_host_resolves_fewer_playlists_at_once():
    """Six yt-dlp processes are six Python interpreters at roughly 50MB each,
    and the deployed Machine has 1GB with a scan already holding 600MB. The
    wall clock barely notices, because this is hidden behind OCR either way."""
    from clipsvalorant import cpu
    from clipsvalorant import resolve as resolve_mod

    assert resolve_mod.WARM_VOD_WORKERS == (
        2 if cpu.budget() <= 2 else resolve_mod.PLAYLIST_WORKERS
    )


def test_a_cancelled_warm_does_not_escape_as_an_exception():
    """`CancelledError` is not an `Exception`, and this is its common path.

    A scan shutting down cancels the warming futures while the playlist
    thread is sitting on one, so `except Exception` - which is what both
    waits used to say - lets it straight past. Nothing crashes, because
    nobody reads those futures, but "a hint must never fail a scan" was only
    true by luck.
    """
    from concurrent.futures import Future

    from clipsvalorant import resolve as resolve_mod

    cancelled: "Future" = Future()
    assert cancelled.cancel(), "a fresh future should be cancellable"

    watcher = _WarmWatcher()
    resolve_mod._warm_vods(_Lookups({}), watcher, {"raw_json": "{}"},
                           "TestMe", "0001", cancelled)
    assert watcher.frames.asked == []


def test_a_listing_that_could_not_be_fetched_is_counted(monkeypatch):
    """A failed listing is a silent false negative, so it has to be visible.

    `listings_read` counts attempts, so before this a scan where thirty
    listings failed read exactly like a scan where thirty channels had no
    archive. The difference matters more than most: a candidate whose
    listing failed has no broadcast, so it cannot be confirmed or even
    called likely, and it is ruled out beside the people who simply were not
    streaming. Measured once, on an interrupted scan of `d3mur#ari`: one
    failed listing, for a channel whose VOD covered the whole match, and
    with it the `likely` the same scan found when nothing failed.
    """
    from clipsvalorant import resolve as resolve_mod

    class Flaky:
        def videos(self, channel_id, *, limit=100):
            if channel_id == "bad":
                raise RuntimeError("502 from Twitch")
            return []

    report = resolve_mod.ResolveReport()
    got = resolve_mod._prefetch_videos(Flaky(), {"good", "bad"}, report)

    assert report.listings_failed == 1
    assert report.listings_read == 2, "attempts are still counted as attempts"
    assert isinstance(got["bad"], str), "the reason must be kept, not dropped"
    assert got["good"] == []
    assert "could not fetch" in report.summary()


def test_a_listing_that_was_simply_empty_is_not_counted_as_a_failure():
    """The whole point is telling the two apart.

    "We could not look" and "there was nothing there" are the two answers
    this program most needs to distinguish, and a counter that fires on both
    would make the warning meaningless - 92% of these answers are a genuine
    "no archive".
    """
    from clipsvalorant import resolve as resolve_mod

    class Empty:
        def videos(self, channel_id, *, limit=100):
            return []

    report = resolve_mod.ResolveReport()
    resolve_mod._prefetch_videos(Empty(), {"a", "b", "c"}, report)

    assert report.listings_failed == 0
    assert "could not fetch" not in report.summary()


# ------------------------------------- Layer 4's pool, bought a match ahead

class _ClipCounter:
    """A Twitch stand-in that counts clip-window walks and can stall or fail."""

    def __init__(self, *, fail_times=0, gate=None):
        self.calls = []
        self.fail_times = fail_times
        self.gate = gate
        self._lock = threading.Lock()

    def clips_in_window(self, game_id, started_at, ended_at, *, limit=200):
        with self._lock:
            self.calls.append((game_id, started_at, ended_at, limit))
            mine = len(self.calls)
        if self.gate is not None:
            self.gate.wait(5)
        if mine <= self.fail_times:
            raise RuntimeError("clips exploded")
        return [{"broadcaster_id": "c1", "broadcaster_login": "someone",
                 "broadcaster_name": "Someone"}]

    def users(self, *, logins=None, ids=None):
        return []


def test_the_clip_window_is_bought_once_however_many_threads_want_it():
    """The warmer and the match want the same pool whenever the warmer has not
    finished in time, and `/helix/clips` is a five-request walk. Without an
    in-flight guard the head start would cost exactly what it saves, and the
    Twitch bucket has only 45s of slack above the request floor on a hundred
    matches - so spending ten requests to learn one thing is not free."""
    from clipsvalorant.resolve import Lookups, ResolveReport

    gate = threading.Event()
    tw = _ClipCounter(gate=gate)
    shared = Lookups(tw, ResolveReport())
    out = []

    def ask():
        out.append(shared.clips("516575", 100, 200))

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    # Let every thread reach the guard before the first walk is allowed to
    # finish, which is the race this is about rather than a lucky ordering.
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join(5)

    assert len(tw.calls) == 1, f"one window, {len(tw.calls)} walks"
    assert len(out) == 4
    assert all(got is out[0] for got in out), "threads got different pools"


def test_a_match_finds_the_clip_pool_the_warmer_bought(sample_payload):
    """The contract, and the reason for the whole change: by the time a match
    runs Layer 4, its clip pool is already in hand. Measured on `razL#bibi`
    2026-12-02, this stage was 30.6s of a 69.0s resolve - 44%, the largest
    thing left on the critical path - at five requests a match for every
    match in the scan."""
    import json
    import tempfile
    from pathlib import Path

    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.models import Match
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = _ClipCounter()
    report = ResolveReport()
    shared = Lookups(tw, report)
    row = _row(sample_payload)

    resolve_mod._warm_clips(shared, row, "516575")
    assert len(tw.calls) == 1, "the warmer did not buy the pool"

    match = Match.model_validate(json.loads(row["raw_json"]))
    start, end = resolve_mod.match_window(match)
    with db.session(Path(tempfile.mkdtemp()) / "x.db") as conn:
        resolve_mod.clip_derived_candidates(
            conn, tw, match, [match.players[0]], start, end, "516575",
            report, shared,
        )

    assert len(tw.calls) == 1, "the match walked the clip window again"


def test_the_match_and_the_warmer_ask_for_the_same_clip_pool(sample_payload):
    """One home for the limit and the tail. Asked with a different size the
    answer is a different pool, so the match would walk it again and the
    warming would be pure cost - and `channels_worth_listing` records why a
    rule with two copies drifts in silence rather than loudly."""
    import json

    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.models import Match

    tw = _ClipCounter()
    row = _row(sample_payload)
    resolve_mod._warm_clips(
        resolve_mod.Lookups(tw, resolve_mod.ResolveReport()), row, "516575")

    match = Match.model_validate(json.loads(row["raw_json"]))
    start, end = resolve_mod.match_window(match)
    game_id, started_at, ended_at, limit = tw.calls[0]
    assert game_id == "516575"
    assert limit == resolve_mod.CLIP_WINDOW_LIMIT
    assert started_at == resolve_mod._iso(start)
    assert ended_at == resolve_mod._iso(end + resolve_mod.CLIP_WINDOW_TAIL_S)


def test_a_clip_window_that_failed_is_asked_again(sample_payload):
    """Everywhere else here a failed fetch is remembered, because "we could
    not look" and "there was nothing there" must never collapse into each
    other. A clip window is the exception, and deliberately: it is bought on a
    thread nobody waits on, and the match asks again a moment later. Keeping
    the warmer's bad luck would turn one transient error into a whole match
    with no Layer 4, which is a silent false negative bought for nothing."""
    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = _ClipCounter(fail_times=1)
    shared = Lookups(tw, ResolveReport())
    row = _row(sample_payload)

    # The warmer swallows it, as every hint here does.
    resolve_mod._warm_clips(shared, row, "516575")
    assert len(tw.calls) == 1

    got = shared.clips("516575", 100, 200)
    assert len(tw.calls) == 2, "the failure was remembered as an answer"
    assert got, "the second ask got nothing"


def test_the_warmer_the_main_thread_waits_on_buys_no_clips(sample_payload):
    """The trade this change is not allowed to make. A light match - nobody in
    the lobby had a broadcast - does almost no work of its own and is paced by
    the wait on `_warm_next`: 84 of them cost 0.74s each on `artifact#natty`.
    Putting a second of `/helix/clips` inside that future would make the cheap
    case slower to make the expensive case faster, and 84 of a hundred matches
    are the cheap case."""
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = FakeTwitch()
    clips = _ClipCounter()
    # One object, so a clip walk through either route would be counted.
    tw.clips_in_window = clips.clips_in_window
    shared = Lookups(tw, ResolveReport(), game_id="516575")

    shared.warm(["somebody", "another"], 100, 200)

    assert clips.calls == [], "the future the main thread waits on bought clips"


def test_a_clip_window_says_whether_a_warmer_or_a_match_walked_it(sample_payload):
    """A warmer that never lands is invisible: it spends the same requests one
    match earlier, finds the same candidates, and reads identically in the
    wall clock of a single run. The only way to tell a head start from a
    reshuffle is to count both, so the report does."""
    from clipsvalorant import resolve as resolve_mod
    from clipsvalorant.resolve import Lookups, ResolveReport

    tw = _ClipCounter()
    report = ResolveReport()
    shared = Lookups(tw, report)

    resolve_mod._warm_clips(shared, _row(sample_payload), "516575")
    shared.clips("516575", 900, 1800)

    assert report.clip_windows_read == 2
    assert report.clip_windows_prefetched == 1, "the warmer's walk was not counted"
    assert "1 of them bought a match ahead" in report.summary()


def test_only_a_few_clip_pools_are_kept_at_once(sample_payload, monkeypatch):
    """Five hundred clips is about 160 KB, and every other thing `Lookups`
    remembers is a handful of rows. Held for a whole scan that is 16 MB at a
    hundred matches and 40 MB at the 250 the page allows, on a box with 952 MB
    and onnxruntime already resident. Only the next match's pool is ever
    bought ahead, so there is nothing to keep beyond a couple."""
    from clipsvalorant import cpu
    from clipsvalorant.resolve import CLIP_WINDOWS_KEPT, Lookups, ResolveReport

    monkeypatch.setattr(cpu, "matches", lambda: 1)
    tw = _ClipCounter()
    shared = Lookups(tw, ResolveReport())
    for n in range(CLIP_WINDOWS_KEPT + 6):
        shared.clips("516575", n * 1000, n * 1000 + 900)

    assert len(shared._clips) <= CLIP_WINDOWS_KEPT


def test_the_clip_pool_is_kept_per_match_in_flight(sample_payload, monkeypatch):
    """The cap bounds memory; it must not evict a window somebody is about
    to want. The warmer buys one pool per match ahead, so with two matches
    running a four-deep cap drops a pool warmed for one worker before the
    other asks for it - and it is then bought a second time. Measured on
    `NJ SUPERSOLDIER#5193`: 52 clip windows over 40 matches against 40."""
    from clipsvalorant import cpu
    from clipsvalorant.resolve import CLIP_WINDOWS_KEPT, Lookups, ResolveReport

    monkeypatch.setattr(cpu, "matches", lambda: 2)
    tw = _ClipCounter()
    shared = Lookups(tw, ResolveReport())
    for n in range(CLIP_WINDOWS_KEPT * 2 + 4):
        shared.clips("516575", n * 1000, n * 1000 + 900)

    assert len(shared._clips) <= CLIP_WINDOWS_KEPT * 2
    assert len(shared._clips) > CLIP_WINDOWS_KEPT, (
        "two matches in flight have to be able to hold two matches' pools")


# ---- matches that overlap ------------------------------------------------
#
# The serial loop is still the one a single-core host runs, so these drive
# `_resolve_rows` directly with more than one watcher rather than going
# through `resolve_recent`, which would hand it one.


class _StubWatcher:
    """Stands in for Layer 5's machinery. These tests never read a frame;
    what is being pinned is where the bookkeeping lands when two matches are
    in the air, not what the OCR says."""

    def __init__(self, name):
        self.name = name
        self.frames = None


def _overlapped(cfg, n, resolve, *, watchers=2, on_match=None):
    """Run `n` matches through the loop with `watchers` of them in flight."""
    import json
    from concurrent.futures import ThreadPoolExecutor

    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import db

    report = resolve_mod.ResolveReport()
    cancel = resolve_mod.CancelToken()
    client = _StubTwitch()
    lookups = resolve_mod.Lookups(client, report)
    pools = [ThreadPoolExecutor(max_workers=1) for _ in range(3)]
    with db.session(cfg.db_path) as conn:
        rows = conn.execute(
            "SELECT id, raw_json FROM match ORDER BY id").fetchall()
        assert len(rows) == n, f"seeded {len(rows)} matches, wanted {n}"
        try:
            resolve_mod._resolve_rows(
                conn, client, cfg, rows, report=report, game_id="valorant",
                watchers=[_StubWatcher(i) for i in range(watchers)],
                cancel=cancel, lookups=lookups, warmer=pools[0],
                vodder=pools[1], clipper=pools[2], on_match=on_match,
            )
        finally:
            for pool in pools:
                pool.shutdown(wait=True)
    return report


def test_every_overlapped_match_is_resolved_exactly_once(
        cfg, monkeypatch, sample_payload):
    """A handed-out match must be handed out once. Two workers pulling from
    one list is the whole mechanism, and the failure it would hide is the
    quiet one: a match resolved twice costs a second set of listings and
    writes its encounters again, while a match resolved by neither looks
    exactly like a match where nobody was streaming."""
    import threading

    import clipsvalorant.resolve as resolve_mod

    for i in range(12):
        _one_match(cfg, sample_payload, match_id=f"m{i:02d}")
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())

    lock = threading.Lock()
    seen = []

    def record(conn, client, match, **kwargs):
        with lock:
            seen.append(threading.current_thread().name)

    monkeypatch.setattr(resolve_mod, "resolve_match", record)
    report = _overlapped(cfg, 12, record)

    assert len(seen) == 12, "a match was resolved twice or not at all"
    assert report.matches_checked == 12, "the merged report lost a match"
    assert len({n for n in seen if n.startswith("match")}) == 2, (
        "both workers should have taken matches")
    from clipsvalorant import db
    with db.session(cfg.db_path) as conn:
        stamped = conn.execute(
            "SELECT COUNT(*) AS n FROM match WHERE resolve_finished = 1"
        ).fetchone()["n"]
        tried = conn.execute(
            "SELECT COUNT(*) AS n FROM match WHERE resolve_attempts = 1"
        ).fetchone()["n"]
    assert stamped == 12 and tried == 12, (
        "every match should be attempted once and finished once")


def test_one_match_failing_does_not_cost_the_others_when_they_overlap(
        cfg, monkeypatch, sample_payload):
    """The serial loop already promises this and the promise is easier to
    break with a pool: an exception that escapes a worker kills that worker
    and silently halves the scan, leaving the matches it would have taken
    looking untouched rather than failed."""
    import threading

    import clipsvalorant.resolve as resolve_mod

    for i in range(8):
        _one_match(cfg, sample_payload, match_id=f"m{i:02d}")
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())

    lock = threading.Lock()
    count = []

    def sometimes(conn, client, match, **kwargs):
        with lock:
            count.append(1)
            n = len(count)
        if n % 3 == 0:
            raise RuntimeError("this one will not resolve")

    monkeypatch.setattr(resolve_mod, "resolve_match", sometimes)
    report = _overlapped(cfg, 8, sometimes)

    assert len(count) == 8, "a failure stopped the other worker"
    assert len(report.errors) == 2, f"errors not collected: {report.errors}"
    from clipsvalorant import db
    with db.session(cfg.db_path) as conn:
        tried = conn.execute(
            "SELECT COUNT(*) AS n FROM match WHERE resolve_attempts = 1"
        ).fetchone()["n"]
        done = conn.execute(
            "SELECT COUNT(*) AS n FROM match WHERE resolve_finished = 1"
        ).fetchone()["n"]
    assert tried == 8, "every match should carry its attempt"
    assert done == 6, "a match that raised must not be stamped as finished"


def test_a_single_watcher_still_runs_the_serial_loop(
        cfg, monkeypatch, sample_payload):
    """The deployed box grants one core, so `cpu.matches` gives it one
    watcher and it must keep running the loop it has always run. This is the
    property that lets the overlap be measured on a laptop without shipping
    any of it to a host that cannot afford to be wrong."""
    import clipsvalorant.resolve as resolve_mod

    _one_match(cfg, sample_payload, match_id="only")
    monkeypatch.setattr(resolve_mod, "TwitchClient",
                        lambda *a, **k: _StubTwitch())

    took = []
    real = resolve_mod._resolve_serially

    def spy(*a, **k):
        took.append("serial")
        return real(*a, **k)

    monkeypatch.setattr(resolve_mod, "_resolve_serially", spy)
    monkeypatch.setattr(resolve_mod, "_resolve_overlapped",
                        lambda *a, **k: took.append("overlapped"))
    monkeypatch.setattr(resolve_mod, "resolve_match",
                        lambda *a, **k: None)
    _overlapped(cfg, 1, None, watchers=1)

    assert took == ["serial"], "one watcher must not take the overlapped path"


def test_a_listing_two_matches_want_at_once_is_bought_once(cfg):
    """Asked by one thread, `listings` could only find a listing in hand or
    not. Asked by two, both can look before either stores, and the channel
    is bought twice - a straight addition to the request count, which is the
    budget a scan is actually up against. The second asker waits instead.

    Staggered rather than synchronised on a barrier: the second ask has to
    land while the first is still in flight, and that is the only timing
    this needs. A barrier inside the fetch would deadlock the very waiting
    it is meant to prove."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import db

    calls = []
    lock = threading.Lock()
    in_flight = threading.Event()

    class _SlowTwitch:
        def videos(self, channel_id, limit=100):
            with lock:
                calls.append(channel_id)
            in_flight.set()
            # Held open so the second ask arrives mid-fetch, which is
            # precisely the window the guard exists to cover.
            time.sleep(0.6)
            return []

    report = resolve_mod.ResolveReport()
    lookups = resolve_mod.Lookups(_SlowTwitch(), report)

    with db.session(cfg.db_path):
        pass                      # the schema, once, before either thread

    def ask():
        # `db.connect`, not `db.session`: the overlapped loop opens its
        # per-worker connections this way, and `session` runs the schema
        # and a journal-mode pragma on every open, which is DDL two
        # threads must not be doing at once.
        conn = db.connect(cfg.db_path)
        try:
            return lookups.listings({"chan-1"}, conn, 0)
        finally:
            conn.commit()
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ask)
        assert in_flight.wait(timeout=10), "the first fetch never started"
        second = pool.submit(ask)
        answers = [first.result(timeout=30), second.result(timeout=30)]

    assert calls == ["chan-1"], f"the listing was bought {len(calls)} times"
    assert all("chan-1" in a for a in answers), (
        "the thread that waited came away with no answer")


def test_a_name_two_matches_search_at_once_is_bought_once(cfg):
    """The same hazard as the listing, in the other Layer-1 question. Two
    matches a fortnight apart share most of a lobby, so two threads search
    the same name constantly; unclaimed, both buy it. Measured on
    `NJ SUPERSOLDIER#5193`, the two together were the whole 6.2% the request
    count rose by when matches began overlapping.

    The waiting thread has to come away with the answer, not an empty
    dict: a name with no search makes no candidates, and a player with no
    candidates is ruled out in silence."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import clipsvalorant.resolve as resolve_mod

    calls = []
    lock = threading.Lock()
    in_flight = threading.Event()

    class _SlowSearch:
        def search_channels(self, name, limit=40):
            with lock:
                calls.append(name)
            in_flight.set()
            time.sleep(0.6)
            return [{"id": "7", "broadcaster_login": "whoever"}]

    lookups = resolve_mod.Lookups(_SlowSearch(), resolve_mod.ResolveReport())

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lookups.search, ["Someone"])
        assert in_flight.wait(timeout=10), "the first search never started"
        second = pool.submit(lookups.search, ["someone"])
        answers = [first.result(timeout=30), second.result(timeout=30)]

    assert len(calls) == 1, f"the name was searched {len(calls)} times"
    assert all(a and list(a.values())[0] for a in answers), (
        "the thread that waited came away with no candidates")


def test_the_warmer_does_not_buy_a_listing_the_main_path_is_buying(cfg):
    """`warm` is the second place a listing is bought and it had no claim,
    so it raced the main path for every channel they shared - two threads'
    worth of overlap with one match in flight and four with two. Measured
    on `NJ SUPERSOLDIER#5193` over 40 matches: 747 listings against 658.

    It skips rather than waits, because a warm is a hint; what it may not
    do is spend a request on an answer already on its way."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import db

    calls = []
    lock = threading.Lock()
    in_flight = threading.Event()

    class _SlowTwitch:
        def videos(self, channel_id, limit=100):
            with lock:
                calls.append(channel_id)
            in_flight.set()
            time.sleep(0.6)
            return []

        def search_channels(self, name, limit=40):
            return [{"id": "chan-1", "broadcaster_login": name,
                     "display_name": name}]

    report = resolve_mod.ResolveReport()
    lookups = resolve_mod.Lookups(_SlowTwitch(), report,
                                  db_path=cfg.db_path)

    with db.session(cfg.db_path):
        pass

    def main_path():
        conn = db.connect(cfg.db_path)
        try:
            return lookups.listings({"chan-1"}, conn, 0)
        finally:
            conn.commit()
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        asking = pool.submit(main_path)
        assert in_flight.wait(timeout=10), "the first fetch never started"
        warming = pool.submit(lookups.warm, ["chan-1"], 0, 0)
        asking.result(timeout=30)
        warming.result(timeout=30)

    assert calls == ["chan-1"], (
        f"the warmer bought a listing already in flight: {calls}")


def test_a_claim_is_released_even_when_the_fetch_cannot_start(monkeypatch):
    """A claim that outlives its fetch is worse than no claim at all. The
    thread that wanted that channel waits out `LISTING_WAIT_S` and then
    buys it anyway, so one failure costs half a minute per match for the
    rest of the scan instead of one request.

    Raised where the per-job `except` cannot see it, because that is the
    failure the `finally` is for: a box with 952 MB that cannot start the
    pool's threads leaves nothing to catch."""
    import clipsvalorant.resolve as resolve_mod

    class _NoThreads:
        def __init__(self, *a, **k):
            raise RuntimeError("cannot start a thread")

    monkeypatch.setattr(resolve_mod, "ThreadPoolExecutor", _NoThreads)

    class _Twitch:
        def videos(self, channel_id, limit=100):
            return []

        def search_channels(self, name, limit=40):
            return [{"id": "chan-1", "broadcaster_login": name,
                     "display_name": name}]

    lookups = resolve_mod.Lookups(_Twitch(), resolve_mod.ResolveReport())
    with pytest.raises(RuntimeError):
        lookups.search(["Someone"])
    # A different name for the listing half, so a leaked search claim is
    # seen by the assertion rather than by `warm`, which would wait for it.
    lookups._searches["other"] = [
        {"id": "chan-1", "broadcaster_login": "other",
         "display_name": "other"}]
    lookups.warm(["other"], 0, 0)     # swallows, because a warm is a hint

    assert not lookups._searching, "a search claim outlived its fetch"
    assert not lookups._listing_now, "a listing claim outlived its fetch"


def test_an_answer_already_in_hand_is_never_waited_for(cfg):
    """The wait is for a thread that is still buying, so it has to be
    conditioned on what is still missing and not on what was asked for. A
    channel both answered and claimed is a state the claim holder never
    leaves - it stores and releases in the same breath - but one leaked
    claim makes it, and a caller that waits on the claim then waits for a
    notify that has already been sent. Found by leaking one: the caller
    sat in `wait` past a three-minute timeout with the answer in the dict
    beside it, which on the box is a scan that never finishes."""
    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import db

    class _Twitch:
        def videos(self, channel_id, limit=100):
            raise AssertionError("asked for a listing already in hand")

        def search_channels(self, name, limit=40):
            raise AssertionError("asked for a search already in hand")

    lookups = resolve_mod.Lookups(_Twitch(), resolve_mod.ResolveReport())
    lookups._searches["someone"] = []
    lookups._searching.add("someone")          # the leak
    lookups._listings["chan-1"] = []
    lookups._listing_now.add("chan-1")         # the leak

    # The wait is replaced rather than timed. The failure is a wait that
    # never ends, and a test that reproduces one hangs the suite instead of
    # failing it; this way the wrong decision raises on the spot.
    def _never(timeout=None):
        raise AssertionError("waited for an answer already in hand")

    lookups._lock.wait = _never

    with db.session(cfg.db_path):
        pass

    assert lookups.search(["Someone"]) == {"Someone": []}
    conn = db.connect(cfg.db_path)
    try:
        assert lookups.listings({"chan-1"}, conn, 0) == {"chan-1": []}
    finally:
        conn.commit()
        conn.close()


def test_overlapping_divides_the_readers_rather_than_adding_to_them(
        monkeypatch, tmp_path):
    """Over-asking onnxruntime is the one mistake in this codebase with a
    measured price: 2.03s a frame against 19.39s. Matches that run together
    must therefore split the width `cpu.readers` chose, never each take it,
    so the total number of engines is the same however many are in flight."""
    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import cpu

    monkeypatch.setattr(resolve_mod, "missing_tools", lambda: [])
    built = []

    class _Engine:
        def __init__(self, threads=1):
            built.append(threads)
            self.available = True

    monkeypatch.setattr(resolve_mod, "Reader", _Engine)
    monkeypatch.setattr(resolve_mod, "FrameReader", lambda d: object())
    monkeypatch.setattr(cpu, "readers", lambda: (4, 3))

    built.clear()
    one, why = resolve_mod.build_watchers(tmp_path, 1)
    alone = len(built)

    built.clear()
    two, why = resolve_mod.build_watchers(tmp_path, 2)
    shared = len(built)

    assert alone == shared == 4, (
        f"one match built {alone} engines, two built {shared}")
    assert len(two) == 2 and all(len(w.spares) == 1 for w in two), (
        "four engines across two matches should be two apiece")
    assert len({id(w.frames) for w in two}) == 1, (
        "the frame cache and its resolved playlists must stay shared")


def test_a_match_waiting_on_another_listing_still_gets_the_answer(cfg):
    """The dangerous half of sharing one fetch between two matches.

    Buying the channel twice only costs a request. *Returning without it*
    costs a streamer: a channel absent from this answer reads to the caller
    as a channel with no broadcast, and a candidate with no broadcast is
    ruled out without a word. So the asker that waits has to come away with
    the listing itself, not merely avoid paying for it."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant import db
    from clipsvalorant.twitch import Vod

    calls = []
    lock = threading.Lock()
    in_flight = threading.Event()

    def _vod(channel_id):
        return Vod(id=f"v-{channel_id}", channel_id=channel_id, stream_id="s",
                   title="", created_at="2026-01-01T00:00:00Z",
                   created_epoch=1, duration_s=60,
                   url="https://twitch.tv/videos/1")

    class _SlowTwitch:
        def videos(self, channel_id, limit=100):
            with lock:
                calls.append(channel_id)
            if channel_id == "slow":
                in_flight.set()
                time.sleep(0.6)
            return [_vod(channel_id)]

    report = resolve_mod.ResolveReport()
    lookups = resolve_mod.Lookups(_SlowTwitch(), report)

    with db.session(cfg.db_path):
        pass                      # the schema, once, before either thread

    def ask(wanted):
        conn = db.connect(cfg.db_path)
        try:
            return lookups.listings(set(wanted), conn, 0)
        finally:
            conn.commit()
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ask, ["slow"])
        assert in_flight.wait(timeout=10), "the first fetch never started"
        # Wants the one in flight *and* one of its own, which is the case
        # that used to return early with only its own.
        second = pool.submit(ask, ["slow", "mine"])
        got_first = first.result(timeout=30)
        got_second = second.result(timeout=30)

    assert sorted(calls) == ["mine", "slow"], (
        f"a listing was bought twice: {calls}")
    assert "slow" in got_second, (
        "the waiting match came away without the listing, which reads as "
        "a channel that was not streaming")
    assert "mine" in got_second and "slow" in got_first


def test_no_write_transaction_is_held_across_a_frame_read(
        cfg, sample_match, monkeypatch):
    """The lock that stopped a two-wide scan dead on match 37 of 40.

    `resolve_match` wrote the channels and the encounters and committed
    none of it until the match was over, so the transaction spanned the
    frame reading. One worker reading frames for ten seconds held the only
    write lock SQLite grants for ten seconds, and the other worker's
    bookkeeping sat out the whole busy timeout and raised
    `database is locked`.

    Pinned as a property of `resolve_match` rather than of the loop,
    because that is where the fix is and because it holds for the serial
    path too, where it simply costs nothing."""
    import clipsvalorant.resolve as resolve_mod
    from clipsvalorant.ingest import persist_match

    me = sample_match.players[0]
    with db.session(cfg.db_path) as conn:
        persist_match(conn, sample_match, my_name=me.name, my_tag=me.tag,
                      region=cfg.region)
        conn.commit()

    others = [p for p in sample_match.players if p.puuid != me.puuid]
    start = int(sample_match.metadata.started_at.timestamp())
    vods = {}
    for i, p in enumerate(others[:3]):
        cid = f"id-{p.name.lower()}"
        vods[cid] = [Vod(id=f"v{i}", channel_id=cid, stream_id=None,
                         title="valorant ranked", created_at="",
                         created_epoch=start - 600, duration_s=7200, url="")]

    watcher = _Watcher()
    held = []
    real_watch = resolve_mod.watch
    conn = db.connect(cfg.db_path)
    try:
        def spy(*args, **kwargs):
            held.append(conn.in_transaction)
            return real_watch(*args, **kwargs)

        monkeypatch.setattr(resolve_mod, "watch", spy)
        resolve_mod.resolve_match(
            conn, FakeTwitch(videos_for=vods), sample_match,
            my_puuid=me.puuid, report=resolve_mod.ResolveReport(),
            watcher=watcher, game_id=None,
        )
    finally:
        conn.commit()
        conn.close()

    assert held, "no frame was read at all, so this would pass on anything"
    assert not any(held), (
        "a write transaction was open while frames were being read - a "
        "second match in flight would wait out the busy timeout and raise")
