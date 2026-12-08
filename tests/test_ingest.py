"""End-to-end persistence, without touching the network."""

from clipsvalorant import db
from clipsvalorant.ingest import ingest_file, persist_match

FIXTURE = "tests/fixtures/match_v4_sample.json"


def test_ingest_file_stores_everything(cfg):
    report = ingest_file(cfg, FIXTURE)
    assert report.stored == 1
    assert report.highlights == 9

    with db.session(cfg.db_path) as conn:
        match = conn.execute("SELECT * FROM match").fetchone()
        assert match["map"] == "Ascent"
        assert match["mode"] is None or match["queue"] == "Competitive"
        assert match["my_team"] == "Blue"
        assert match["my_team_won"] == 1
        assert match["rounds_won"] == 13
        assert match["game_length_ms"] == 1_920_000

        # started_at 2026-11-15T20:04:11Z, plus a 1,920,000ms game
        assert match["ended_at_epoch"] == match["started_at_epoch"] + 1920

        assert conn.execute("SELECT COUNT(*) c FROM match_player").fetchone()["c"] == 10
        assert conn.execute("SELECT COUNT(*) c FROM kill").fetchone()["c"] == 68
        assert conn.execute("SELECT COUNT(*) c FROM highlight").fetchone()["c"] == 9

        mine = conn.execute("SELECT COUNT(*) c FROM kill WHERE is_mine").fetchone()["c"]
        # rounds 0/2/4/6/8/10/12/14 contribute 1+5+3+2+2+6+4+5,
        # then the revive rounds 16/18/20 add 1+2+2
        assert mine == 33

        me = conn.execute("SELECT * FROM match_player WHERE is_me").fetchone()
        assert me["name"] == "TestMe"
        assert me["agent"] == "Jett"

        acct = conn.execute("SELECT * FROM riot_account WHERE is_me").fetchone()
        assert acct["name"] == "TestMe"
        assert conn.execute("SELECT COUNT(*) c FROM riot_account").fetchone()["c"] == 10


def test_ingest_is_idempotent(cfg):
    ingest_file(cfg, FIXTURE)
    ingest_file(cfg, FIXTURE)

    with db.session(cfg.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) c FROM match").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM kill").fetchone()["c"] == 68
        assert conn.execute("SELECT COUNT(*) c FROM highlight").fetchone()["c"] == 9
        assert conn.execute("SELECT COUNT(*) c FROM match_player").fetchone()["c"] == 10


def test_wrong_riot_id_fails_loudly(cfg, sample_match):
    """The most likely first-run mistake is a typo'd RIOT_NAME, so say so clearly."""
    import pytest

    with db.session(cfg.db_path) as conn:
        with pytest.raises(LookupError) as excinfo:
            persist_match(
                conn, sample_match, my_name="Typo", my_tag="9999", region="eu"
            )
    message = str(excinfo.value)
    assert "Typo#9999" in message
    assert "TestMe#0001" in message  # the real roster is shown


def test_raw_json_is_preserved(cfg):
    """Schemas drift; the raw payload is the source of truth."""
    import json

    ingest_file(cfg, FIXTURE)
    with db.session(cfg.db_path) as conn:
        raw = conn.execute("SELECT raw_json FROM match").fetchone()["raw_json"]
    restored = json.loads(raw)
    assert restored["metadata"]["map"]["name"] == "Ascent"
    assert len(restored["kills"]) == 68


def test_known_match_ids(cfg):
    with db.session(cfg.db_path) as conn:
        assert db.known_match_ids(conn) == set()
    ingest_file(cfg, FIXTURE)
    with db.session(cfg.db_path) as conn:
        assert db.known_match_ids(conn) == {"11111111-2222-3333-4444-555555555555"}


# ------------------------------------------------- the window, before fetching

class _Entry:
    """A row of the stored-matches listing: an id, a date, a queue and a map.

    The map is not decoration. It is what the bulk slices are chosen from,
    so a fake without one would be testing an ingest that cannot happen.
    """

    def __init__(self, match_id, started_at, mode=None, map_name=None):
        self.meta = type(
            "M", (), {"id": match_id, "started_at": started_at, "mode": mode,
                      "map_name": map_name},
        )()


class _Client:
    """A HenrikDev client that pages the way the real listing does.

    Newest first, `size` at a time, offset by `page` - so a walk that varies
    the size between calls gets overlapping pages, which is what the real
    endpoint does and what the fake has to do if the test is to mean
    anything. `honours_page=False` is the other failure worth modelling: a
    parameter that is accepted and ignored.
    """

    def __init__(self, listed, *, honours_page=True, bulk=None, details=None):
        self.listed = listed
        self.honours_page = honours_page
        self.calls = []
        self.modes = []
        self.detail_calls = []
        self.bulk = list(bulk or [])
        self.bulk_calls = []
        # Only the tests that care what a fallback stores supply these. The
        # rest want a detail call to be visible and nothing more.
        self.details = {m.metadata.match_id: m for m in (details or [])}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stored_matches(self, name, tag, region, *, mode=None, size=20, page=1):
        self.calls.append((size, page))
        self.modes.append(mode)
        if not self.honours_page:
            page = 1
        start = (page - 1) * size
        return self.listed[start:start + size]

    def recent_matches(self, name, tag, region, *, mode=None, size=10,
                       map_name=None):
        self.bulk_calls.append((mode, size, map_name))
        if map_name is None:
            return self.bulk
        # The real endpoint filters before it counts the ten, which is the
        # whole reason slicing by map reaches further back than one call can.
        return [m for m in self.bulk
                if (m.metadata.map_name or None) == map_name][:size]

    def match_detail(self, match_id, region):
        self.detail_calls.append(match_id)
        if match_id in self.details:
            return self.details[match_id]
        raise LookupError("detail not needed for this test")


def _listing(now, ages_days, maps=None):
    """A listing. `maps` is one map name per entry, or None for a listing
    that carries no map at all - which is a real case, because a field that
    moves or vanishes must cost a slower ingest rather than a missing match."""
    from datetime import timedelta
    return [_Entry(f"m{i}", now - timedelta(days=d),
                   map_name=(maps[i] if maps else None))
            for i, d in enumerate(ages_days)]


def test_a_match_past_the_window_is_never_fetched(cfg, monkeypatch):
    """The listing already carries the date, and the detail call is the
    expensive half - HenrikDev charges per call plus whatever Riot requests it
    triggers, and sleeps the window out when it runs dry. Fetching forty
    matches to resolve twelve was most of the wall clock."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    client = _Client(_listing(now, [1, 3, 20, 40, 2]))
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    cutoff = int(now.timestamp()) - 14 * 86400
    report = ingest(cfg, limit=20, since_epoch=cutoff)

    assert report.too_old == 2                      # the 20 and 40 day old ones
    assert sorted(client.detail_calls) == ["m0", "m1", "m4"]
    assert "past the window" in report.summary()


def test_no_window_means_fetch_everything_listed(cfg, monkeypatch):
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    client = _Client(_listing(now, [1, 40]))
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)
    assert report.too_old == 0
    assert len(client.detail_calls) == 2


def test_a_listing_with_no_date_is_fetched_rather_than_assumed(cfg, monkeypatch):
    """A field that moved or vanished must not silently empty a whole scan."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    entry = _Entry("m0", None)
    client = _Client([entry])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=5, since_epoch=int(now.timestamp()))
    assert report.too_old == 0
    assert client.detail_calls == ["m0"]


# ------------------------------------------------- walking the listing's pages

def _walk(client, *, limit, since_epoch=None):
    """Run the listing walk on its own, and hand back what it kept."""
    from types import SimpleNamespace

    from clipsvalorant import ingest as mod
    from clipsvalorant.cancel import NullToken

    report = mod.IngestReport()
    cfg = SimpleNamespace(riot_name="TestMe", riot_tag="0001", region="eu")
    kept = mod._list_window(
        client, cfg, mode="competitive", limit=limit,
        since_epoch=since_epoch, report=report, cancel=NullToken(),
    )
    return kept, report


def _daily(count):
    """`count` matches, one a day, newest first - the shape of a real history."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    return now, _listing(now, list(range(1, count + 1)))


def _cutoff(now, days):
    from datetime import timedelta
    return int((now - timedelta(days=days)).timestamp())


def test_a_window_wider_than_one_page_asks_for_the_next_one(monkeypatch):
    """The whole bug in one test: 100 is the biggest page the endpoint
    returns, so a window that holds more than a page of matches can only be
    covered by asking for page two. Choosing 30 days used to mean 'the 100
    most recent matches', which for an active player was 21 days."""
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed)

    kept, report = _walk(client, limit=100, since_epoch=_cutoff(now, 25))

    assert client.calls == [(10, 1), (10, 2), (10, 3)]
    assert report.pages == 3
    assert len(kept) == 30
    assert report.complete is True


def test_the_walk_stops_at_the_cutoff_not_at_the_end_of_history(monkeypatch):
    """Depth comes from the window. Pages past it are calls nobody needs."""
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed)

    kept, report = _walk(client, limit=100, since_epoch=_cutoff(now, 15))

    assert client.calls == [(10, 1), (10, 2)]   # page 3 is all past the window
    assert len(kept) == 20
    assert report.complete is True


def test_the_page_size_never_changes_mid_walk(monkeypatch):
    """Which matches page two holds depends on the size page one was asked
    with. Shrinking the size to fit the remaining ceiling asks for a page
    that overlaps the one already read, and that overlap is indistinguishable
    from the end of the history."""
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(40)
    client = _Client(listed)

    kept, report = _walk(client, limit=25, since_epoch=_cutoff(now, 35))

    assert {size for size, _ in client.calls} == {10}
    assert [e.meta.id for e in kept] == [f"m{i}" for i in range(25)]
    assert report.complete is False


def test_a_page_parameter_that_does_nothing_stops_the_walk(monkeypatch):
    """A full page of matches already read means `page` was accepted and
    ignored. That is not the end of the history, and it must not be reported
    as a window covered."""
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed, honours_page=False)

    kept, report = _walk(client, limit=100, since_epoch=_cutoff(now, 25))

    assert len(client.calls) == 2        # asked twice, got the same page
    assert len(kept) == 10
    assert report.complete is False


def test_a_short_page_is_the_end_of_the_history(monkeypatch):
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(14)
    client = _Client(listed)

    kept, report = _walk(client, limit=100, since_epoch=_cutoff(now, 30))

    assert client.calls == [(10, 1), (10, 2)]
    assert len(kept) == 14
    assert report.complete is True       # 14 matches is all there is


def test_the_ceiling_stopping_the_walk_is_not_called_complete(monkeypatch):
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed)

    kept, report = _walk(client, limit=12, since_epoch=_cutoff(now, 25))

    assert len(kept) == 12
    assert report.complete is False
    assert "stopped at the ceiling" in report.summary()


def test_a_page_that_crosses_the_cutoff_and_fills_the_ceiling_is_complete(monkeypatch):
    """Everything the trim threw away was already past the window, so the
    window was covered. Warning here would cry wolf on every busy scan."""
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed)

    kept, report = _walk(client, limit=12, since_epoch=_cutoff(now, 11))

    assert len(kept) == 12
    assert report.complete is True
    assert "stopped at the ceiling" not in report.summary()


def test_the_oldest_listed_is_what_was_kept_not_what_was_fetched(monkeypatch):
    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(30)
    client = _Client(listed)

    kept, report = _walk(client, limit=12, since_epoch=_cutoff(now, 11))

    assert report.oldest_listed == _cutoff(now, 12)


def test_a_small_ceiling_still_costs_exactly_one_call(monkeypatch):
    """The default 40-match scan must not become four calls."""
    now, listed = _daily(60)
    client = _Client(listed)

    kept, report = _walk(client, limit=40, since_epoch=_cutoff(now, 30))

    assert client.calls == [(40, 1)]
    assert report.pages == 1
    assert len(kept) == 40


def test_ingest_walks_the_pages_and_still_drops_what_is_past_the_window(cfg, monkeypatch):
    """End to end: the walk is wired in, and the window filter it feeds
    still keeps the expensive detail call off matches that are too old."""
    from clipsvalorant.ingest import ingest

    monkeypatch.setattr("clipsvalorant.ingest.PAGE_SIZE", 10)
    now, listed = _daily(25)
    client = _Client(listed)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=100, since_epoch=_cutoff(now, 20))

    assert report.pages == 3
    assert report.seen == 25
    assert len(client.detail_calls) == 20
    assert report.too_old == 5
    assert report.complete is True
    assert "3 listing pages" in report.summary()


# ------------------------------------------------- the queue nobody looked at

def test_other_modes_counts_only_what_the_filter_hides(cfg, monkeypatch):
    """A scan fixed to Competitive can miss a third of a fortnight. Saying
    '45 matches' while 24 sit in Swiftplay and custom games is the truth
    about the wrong number, and a match played in the wrong queue looks
    from the outside exactly like a scanner that found nobody."""
    from datetime import datetime, timedelta, timezone

    from clipsvalorant.ingest import other_modes

    now = datetime.now(timezone.utc)
    listed = [
        _Entry("m0", now - timedelta(days=1), "Competitive"),
        _Entry("m1", now - timedelta(days=2), "Swiftplay"),
        _Entry("m2", now - timedelta(days=3), "Deathmatch"),
        _Entry("m3", now - timedelta(days=4), "Swiftplay"),
        _Entry("m4", now - timedelta(days=40), "Custom Game"),
    ]
    client = _Client(listed)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    found = other_modes(
        cfg, mode="competitive",
        since_epoch=int((now - timedelta(days=14)).timestamp()),
    )

    assert dict(found) == {"Swiftplay": 2, "Deathmatch": 1}
    assert client.modes == [None]      # asked without the filter, once
    assert len(client.calls) == 1


def test_other_modes_asks_nothing_when_nothing_is_filtered(cfg, monkeypatch):
    """`mode=None` already scans every queue, so there is nothing hidden to
    report and no call worth spending to find it out."""
    from clipsvalorant.ingest import other_modes

    client = _Client([])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    assert other_modes(cfg, mode=None, since_epoch=None) == {}
    assert client.calls == []


# --------------------------------------- a fortnight for the price of a map

def _bulk_match(sample_payload, match_id, started_at, map_name="Ascent"):
    """One real match payload, re-labelled, the way the bulk answer returns it."""
    import json

    from clipsvalorant.models import Match

    data = json.loads(json.dumps(sample_payload["data"]))
    data["metadata"]["match_id"] = match_id
    data["metadata"]["started_at"] = started_at.isoformat().replace("+00:00", "Z")
    data["metadata"]["map"] = dict(data["metadata"].get("map") or {},
                                   name=map_name)
    return Match.model_validate(data).with_raw(data)


def test_the_window_is_bought_a_map_at_a_time(cfg, monkeypatch, sample_payload):
    """The measurement this exists to keep. /v4/matches returns ten whole
    matches for one point and ignores `page`, so unsliced it only ever
    reached the ten most recent and the rest of the window cost a call each.
    The map filter is applied before the ten are counted, so each map answers
    with its own ten most recent - measured 2026-11-22, the author's Lotus
    slice reached 5 November where the unfiltered call stopped at the 18th.
    Six matches over two maps must therefore cost two calls, not six."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    maps = ["Lotus", "Haven", "Lotus", "Haven", "Lotus", "Haven"]
    listed = _listing(now, [1, 2, 3, 4, 5, 6], maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, m)
            for e, m in zip(listed, maps)]
    client = _Client(listed, bulk=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert report.in_bulk == 6
    assert report.slices == 2
    assert sorted(m for _, _, m in client.bulk_calls) == ["Haven", "Lotus"]
    assert client.detail_calls == [], "nothing should have cost a call of its own"


def test_a_map_the_slice_could_not_reach_still_costs_a_call(cfg, monkeypatch,
                                                            sample_payload):
    """A slice holds ten. The eleventh match on one map inside the window is
    the one case slicing cannot cover, and it must fall back rather than go
    missing - a match quietly dropped is the failure this project is most
    careful about."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest
    from clipsvalorant.henrik import BULK_SIZE

    now = datetime.now(timezone.utc)
    count = BULK_SIZE + 2
    maps = ["Lotus"] * count
    listed = _listing(now, list(range(1, count + 1)), maps)
    # The endpoint answers with its ten most recent on that map; the two
    # oldest are past what one slice can hold.
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, "Lotus")
            for e in listed]
    client = _Client(listed, bulk=bulk, details=bulk[BULK_SIZE:])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert report.in_bulk == BULK_SIZE
    assert report.slices == 1
    assert client.detail_calls == [f"m{BULK_SIZE}", f"m{BULK_SIZE + 1}"]
    assert report.stored == count, "every match in the window is still stored"


def test_the_map_slices_are_bought_together(cfg, monkeypatch, sample_payload):
    """A fortnight is spread over eight or nine maps and none of their slices
    can answer for another - the filter is applied before the ten are
    counted, so a slice returns matches on its own map and nothing else. They
    were still bought one after another, which on `canezerra#0114` was 9.42s
    of a 12.7s ingest on a quick run and about 38s of a 52.0s one, and ingest
    is the whole of what keeps a hundred matches over five minutes.

    Proved with a barrier rather than a clock: two calls have to be inside
    the endpoint at the same moment, which is not a thing a serial loop can
    do however fast it is. The barrier has a timeout so that a serial loop
    fails this in two seconds instead of hanging the suite."""
    import threading
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    together = threading.Barrier(2, timeout=5.0)
    reached = []

    class _Concurrent(_Client):
        quota_left = 30          # a window with room, so the burst is allowed

        def recent_matches(self, *a, **k):
            try:
                together.wait()
                reached.append(k.get("map_name"))
            except threading.BrokenBarrierError:
                pass
            return super().recent_matches(*a, **k)

    now = datetime.now(timezone.utc)
    maps = ["Lotus", "Haven", "Lotus", "Haven"]
    listed = _listing(now, [1, 2, 3, 4], maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, m)
            for e, m in zip(listed, maps)]
    client = _Concurrent(listed, bulk=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert len(reached) == 2, (
        "the two slices were never inside the endpoint at the same time")
    assert report.slices == 2
    assert report.in_bulk == 4
    assert client.detail_calls == []


def test_a_slice_burst_is_never_wider_than_the_window_allows(cfg):
    """Hitting a rate limit is a bug, not a cost. `_wait_for_quota` paces by
    reading what the key has left, so several threads can read the same
    healthy number and all fire - which means the only safe burst is one no
    wider than the points actually in hand, a point being what a slice
    costs. A client that cannot say stays serial rather than guessing."""
    from clipsvalorant.ingest import SLICE_WORKERS, _slice_width

    class _Says:
        def __init__(self, left):
            self.quota_left = left

    assert _slice_width(_Says(30), 9) == min(SLICE_WORKERS, 9)
    assert _slice_width(_Says(3), 9) == 2, "two points left, two in flight"
    assert _slice_width(_Says(1), 9) == 1
    assert _slice_width(_Says(0), 9) == 1
    assert _slice_width(_Says(None), 9) == 1, "nothing to count: stay serial"
    assert _slice_width(object(), 9) == 1, "cannot say: stay serial"
    assert _slice_width(_Says(30), 2) == 2, "never more threads than maps"


def test_one_slice_failing_does_not_cost_the_others_when_bought_together(
        cfg, monkeypatch, sample_payload):
    """The serial loop caught `HenrikError` per map and let the rest through.
    Buying them together must keep that: one map's slice raising has to leave
    the other maps sliced and only its own matches falling back to a call
    each, rather than raising out of the pool and costing the whole window."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest
    from clipsvalorant.henrik import HenrikError

    class _OneBadMap(_Client):
        quota_left = 30

        def recent_matches(self, *a, **k):
            if k.get("map_name") == "Haven":
                self.bulk_calls.append((k.get("mode"), k.get("size"), "Haven"))
                raise HenrikError("no bulk answer for Haven")
            return super().recent_matches(*a, **k)

    now = datetime.now(timezone.utc)
    maps = ["Lotus", "Haven", "Lotus", "Haven"]
    listed = _listing(now, [1, 2, 3, 4], maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, m)
            for e, m in zip(listed, maps)]
    client = _OneBadMap(listed, bulk=bulk, details=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert report.slices == 1, "only the map that answered counts as a slice"
    assert report.in_bulk == 2, "Lotus was still sliced"
    assert sorted(client.detail_calls) == ["m1", "m3"], (
        "only Haven's matches fall back to a call each")
    assert report.stored == 4, "every match in the window is still stored"


def test_one_match_on_a_map_does_not_buy_a_slice(cfg, monkeypatch, sample_payload):
    """It is the same single call either way, and a point spent to save a
    point is a point spent."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    listed = _listing(now, [1, 2], ["Lotus", "Haven"])
    client = _Client(listed, bulk=[])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    ingest(cfg, limit=20)

    assert client.bulk_calls == []
    assert client.detail_calls == ["m0", "m1"]


def test_a_listing_with_no_map_still_ingests_every_match(cfg, monkeypatch,
                                                         sample_payload):
    """The slices are chosen off a field the listing happens to carry. If it
    moves or vanishes the ingest gets slower, and that is all it may do."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    listed = _listing(now, [1, 2, 3])
    client = _Client(listed, bulk=[])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    ingest(cfg, limit=20)

    assert client.bulk_calls == []
    assert client.detail_calls == ["m0", "m1", "m2"]


def test_a_slice_is_never_bought_for_matches_already_on_disk(cfg, monkeypatch,
                                                             sample_payload):
    """People re-enter the same Riot ID constantly. The second scan should
    cost the listing and nothing else - no slices, no details."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    maps = ["Lotus", "Lotus", "Lotus"]
    listed = _listing(now, [1, 2, 3], maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, "Lotus")
            for e in listed]
    client = _Client(listed, bulk=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    first = ingest(cfg, limit=20)
    assert first.stored == 3

    again = _Client(listed, bulk=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: again)
    second = ingest(cfg, limit=20)

    assert second.skipped == 3
    assert again.bulk_calls == []
    assert again.detail_calls == []


def test_a_slice_is_never_bought_for_matches_past_the_window(cfg, monkeypatch,
                                                             sample_payload):
    """The window is applied before the slices are chosen. A map played only
    outside it must not buy a call, because nothing it answers with would be
    stored."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    maps = ["Lotus", "Lotus", "Haven", "Haven"]
    listed = _listing(now, [1, 2, 30, 40], maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, m)
            for e, m in zip(listed, maps)]
    client = _Client(listed, bulk=bulk)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    cutoff = int(now.timestamp()) - 14 * 86400
    report = ingest(cfg, limit=20, since_epoch=cutoff)

    assert [m for _, _, m in client.bulk_calls] == ["Lotus"]
    assert report.too_old == 2


def test_a_bulk_answer_that_never_comes_costs_only_itself(cfg, monkeypatch):
    """A new endpoint must not be able to break ingest. If it fails, every
    match it would have covered costs its own call, exactly as before."""
    from datetime import datetime, timezone
    from clipsvalorant.henrik import HenrikError
    from clipsvalorant.ingest import ingest

    now = datetime.now(timezone.utc)
    listed = _listing(now, [1, 2, 3], ["Lotus", "Lotus", "Lotus"])
    client = _Client(listed)

    def explode(*a, **k):
        raise HenrikError("500 on /valorant/v4/matches")

    client.recent_matches = explode
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient", lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert report.in_bulk == 0
    assert client.detail_calls == ["m0", "m1", "m2"]


def test_a_match_no_slice_could_reach_is_left_for_later(cfg, monkeypatch,
                                                        sample_payload):
    """The leftovers are the only part of ingest that can exhaust the quota,
    and nothing in the resolve is waiting on them.

    A slice holds ten per map, so a hundred matches leaves about thirty that
    cost a detail call each - measured on aliii#2008, 27 of them took 98
    seconds and 73 of those were spent asleep waiting out a HenrikDev
    window, all of it before the first broadcast was opened. With
    `defer_misses` the ids come back instead, for a caller that can buy them
    on a thread while the resolve reads frames."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest
    from clipsvalorant.henrik import BULK_SIZE

    now = datetime.now(timezone.utc)
    count = BULK_SIZE + 3
    maps = ["Lotus"] * count
    listed = _listing(now, list(range(1, count + 1)), maps)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, "Lotus")
            for e in listed]
    client = _Client(listed, bulk=bulk, details=bulk[BULK_SIZE:])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient",
                        lambda *a, **k: client)

    report = ingest(cfg, limit=20, defer_misses=True)

    assert client.detail_calls == [], "a deferred match must cost nothing yet"
    assert report.deferred == [f"m{BULK_SIZE + i}" for i in range(3)]
    assert report.stored == BULK_SIZE, "only what a slice reached is stored"


def test_nothing_is_deferred_unless_it_is_asked_for(cfg, monkeypatch,
                                                    sample_payload):
    """The default has to stay the whole answer. `ingest` is also called by
    the CLI and the sweep, which have no second thread to finish the job on,
    and a flag that quietly halves what they store would look exactly like
    matches going missing."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import ingest
    from clipsvalorant.henrik import BULK_SIZE

    now = datetime.now(timezone.utc)
    count = BULK_SIZE + 2
    listed = _listing(now, list(range(1, count + 1)), ["Lotus"] * count)
    bulk = [_bulk_match(sample_payload, e.meta.id, e.meta.started_at, "Lotus")
            for e in listed]
    client = _Client(listed, bulk=bulk, details=bulk[BULK_SIZE:])
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient",
                        lambda *a, **k: client)

    report = ingest(cfg, limit=20)

    assert report.deferred == []
    assert report.stored == count


def test_the_deferred_matches_are_bought_then_stored_by_their_caller(
        cfg, monkeypatch, sample_payload):
    """The fetch and the write are separate on purpose.

    SQLite permits one writer, and this fetch runs on a thread beside a
    resolve that holds its transaction for as long as a match takes to
    read. So the matches come back in memory and the caller - which already
    has the connection the resolve is using - is what writes them."""
    from datetime import datetime, timezone
    from clipsvalorant import db
    from clipsvalorant.ingest import fetch_deferred, store_fetched

    now = datetime.now(timezone.utc)
    wanted = ["m0", "m1", "m2"]
    details = [_bulk_match(sample_payload, mid, now, "Lotus")
               for mid in wanted]
    client = _Client([], details=details)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient",
                        lambda *a, **k: client)

    matches, report = fetch_deferred(cfg, wanted)

    assert client.detail_calls == wanted
    assert len(matches) == 3
    assert report.stored == 0, "the fetch writes nothing by itself"

    with db.session(cfg.db_path) as conn:
        landed = store_fetched(conn, cfg, matches, report)
        stored = {r["id"] for r in conn.execute("SELECT id FROM match")}
    assert sorted(landed) == wanted
    assert report.stored == 3
    assert stored == set(wanted)


def test_a_deferred_match_that_cannot_be_bought_is_reported_not_swallowed(
        cfg, monkeypatch, sample_payload):
    """A match nobody could fetch is a match nobody looked at. The count has
    to survive to the caller, because the one failure mode this project pays
    most for is a scan presenting a subset as the whole answer."""
    from datetime import datetime, timezone
    from clipsvalorant.ingest import fetch_deferred

    now = datetime.now(timezone.utc)
    # Only the middle one answers; the others raise from the fake.
    details = [_bulk_match(sample_payload, "m1", now, "Lotus")]
    client = _Client([], details=details)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient",
                        lambda *a, **k: client)

    matches, report = fetch_deferred(cfg, ["m0", "m1", "m2"])

    assert len(matches) == 1
    assert report.failed == 2
    assert report.seen == 3
    assert len(report.errors) == 2


def test_deferred_matches_still_arrive_while_a_resolve_holds_the_database(
        cfg, monkeypatch, sample_payload):
    """The whole point of the thread is that it runs beside a resolve.

    This is the test the first two attempts at that thread did not have, and
    both of them shipped broken because of it. A resolve holds its
    transaction open for as long as a match takes to read - a VOD fetch and
    ten frames of OCR - so anything writing beside it has to tolerate a
    write lock being held. The first version opened a db.session, whose
    init_schema takes a write lock of its own the moment executescript
    starts; it lost the race, raised "database is locked", and 23 of 91
    matches were silently never checked.

    So the contract is behavioural: with another connection sitting inside
    an open write transaction, the deferred matches must still land.
    """
    from datetime import datetime, timezone
    from clipsvalorant import db
    from clipsvalorant.ingest import fetch_deferred, store_fetched

    now = datetime.now(timezone.utc)
    wanted = ["m0", "m1"]
    details = [_bulk_match(sample_payload, mid, now, "Lotus")
               for mid in wanted]
    client = _Client([], details=details)
    monkeypatch.setattr("clipsvalorant.ingest.HenrikClient",
                        lambda *a, **k: client)

    with db.session(cfg.db_path):
        pass
    # Stand in for the resolve: a connection sitting inside an open write
    # transaction, exactly as it is while a match's frames are being read.
    holder = db.connect(cfg.db_path)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "INSERT INTO riot_account (puuid, name, tag, region, is_me, "
        "first_seen, last_seen) VALUES ('held','Held','0000','eu',0,'','')"
    )
    try:
        # Must not block or raise: it touches no database at all.
        matches, report = fetch_deferred(cfg, wanted)
        assert report.failed == 0, f"a lock cost us matches: {report.errors}"
        assert len(matches) == 2
        # And the write goes through the connection that holds the lock,
        # which is the only writer there is.
        landed = store_fetched(holder, cfg, matches, report)
        assert sorted(landed) == wanted
    finally:
        holder.close()

    with db.session(cfg.db_path) as conn:
        stored = {r["id"] for r in conn.execute("SELECT id FROM match")}
    assert stored == set(wanted)
