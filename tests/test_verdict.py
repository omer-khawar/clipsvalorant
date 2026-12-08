"""The collision regression.

A lobby-mate called Curry was matched to twitch.tv/curry, a radiant Valorant
streamer, on an exact name match plus a broadcast that happened to span the match.
It was the wrong person: the broadcast in question was a Deadlock stream, and the
real Curry was a friend with no Twitch channel. The rule that came out of it is
that a name and a broadcast clock can never confirm anything by themselves - only
evidence tying a channel to *this* match can.
"""

import dataclasses
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from clipsvalorant import db

from clipsvalorant.models import Player
from clipsvalorant.resolve import (
    BIO_TTL_S,
    MIN_PREFIX_LEN,
    Evidence,
    ResolveReport,
    _fresh_bios,
    LISTING_CEILING,
    _no_archive_before,
    _prefetch_videos,
    _prefix_related,
    _stored_listings,
    _remember_channel,
    _same_id,
    _tags_in,
    bio_names,
    clip_derived_candidates,
    game_from_title,
    normalise,
    riot_ids_in,
    vod_link,
)
from clipsvalorant.twitch import Vod
from clipsvalorant.watch import CERTAIN_NAMES


def _player(name: str = "Vaerie", tag: str = "1234") -> Player:
    return Player(puuid="p1", name=name, tag=tag, team="Blue")


def _ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
        timespec="seconds")


def _vod(created: int, duration: int, title: str = "") -> Vod:
    return Vod(
        id="1", channel_id="c", stream_id=None, title=title, created_at="",
        created_epoch=created, duration_s=duration, url="",
    )


# --- the verdict ladder -------------------------------------------------


def test_name_match_plus_a_broadcast_is_never_confirmed():
    """The exact shape of the curry mistake."""
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        vod_title="SECRET DEADLOCK STREAM",
    )
    assert ev.verdict() == "unconfirmed"
    assert ev.confirmed_by() is None


def test_a_valorant_clip_inside_the_match_does_not_confirm():
    """twitch.tv/NeonQuin, reported as NeoN#Rage in a match it was never in.

    A clip cut from the covering VOD, filed under Valorant, at an offset inside
    the match says one thing: Valorant was on screen during those minutes. For
    a channel that streams Valorant daily that is true of every match its
    broadcast overlaps, so it cannot separate the player from a stranger. It is
    worth showing and it is not worth an alias.
    """
    ev = Evidence(
        name_prefix=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        clips_on_vod=36, valorant_clips_on_vod=36, clips_inside_match=3,
    )
    assert ev.verdict() == "likely"
    assert not ev.ties_to_this_match


def test_a_different_game_rules_a_channel_out():
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        clips_on_vod=12, valorant_clips_on_vod=0,
    )
    assert ev.wrong_game
    assert ev.verdict() == "rejected"


def test_valorant_on_the_vod_but_not_in_the_match_is_only_likely():
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        clips_on_vod=9, valorant_clips_on_vod=9, clips_inside_match=0,
    )
    assert ev.verdict() == "likely"


def test_an_advertised_riot_id_confirms_without_any_clips():
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        advertised_ids=("PlayerOne#NA1",), id_confirms=True,
    )
    assert ev.verdict() == "confirmed"


def test_an_advertised_riot_id_belonging_to_someone_else_rules_out():
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        advertised_ids=("SomeoneElse#1234",), id_conflicts=True,
    )
    assert ev.verdict() == "rejected"


def test_only_the_screen_outvotes_an_advertised_id():
    """A streamer with two accounts should not be rejected over the one in
    their bio -- but it takes the lobby on screen to say so.

    Clips used to do this job and could not: they say Valorant was on, which
    an advertised Riot ID belonging to somebody else already implied.
    """
    clipped = Evidence(
        vod_covers=True, match_len_s=1516, vod_overlap_s=1516, clips_inside_match=2,
        valorant_clips_on_vod=5, clips_on_vod=5,
        advertised_ids=("Smurf#9999",), id_conflicts=True,
    )
    assert clipped.verdict() == "rejected"
    watched = dataclasses.replace(
        clipped, lobby_names_seen=tuple(str(i) for i in range(CERTAIN_NAMES))
    )
    assert watched.verdict() == "confirmed"


def test_no_usable_broadcast_is_rejected():
    assert Evidence(name_exact=True, match_len_s=1516, vod_overlap_s=0).verdict() == "rejected"
    # 40% of the match is not enough to be worth a link.
    assert Evidence(
        name_exact=True, match_len_s=1500, vod_overlap_s=600
    ).verdict() == "rejected"


def test_a_late_start_keeps_a_mostly_covering_vod():
    ev = Evidence(name_exact=True, match_len_s=1516, vod_overlap_s=1387, vod_late_start_s=129)
    assert ev.vod_usable
    assert "began 129s after the match did" in " ".join(ev.reasons())


# --- VOD arithmetic ----------------------------------------------------


def test_overlap_counts_only_the_shared_seconds():
    match_start, match_end = 1000, 2000
    assert _vod(900, 2000).overlap_s(match_start, match_end) == 1000   # spans it
    assert _vod(1200, 2000).overlap_s(match_start, match_end) == 800   # joined late
    assert _vod(900, 600).overlap_s(match_start, match_end) == 500     # left early
    assert _vod(5000, 600).overlap_s(match_start, match_end) == 0      # different day


def test_covers_is_stricter_than_overlap():
    vod = _vod(1200, 2000)
    assert vod.overlap_s(1000, 2000) == 800
    assert not vod.covers(1000, 2000, slack_s=45)


# --- the Riot ID harvest ------------------------------------------------


def test_riot_ids_survive_surrounding_prose():
    found = riot_ids_in("main acct PlayerOne#NA1, sub is vae#100")
    assert "PlayerOne#NA1" in found and "vae#100" in found


def test_hash_numbers_in_titles_are_not_riot_ids():
    assert riot_ids_in("FINDING #1 HUSH") == set()
    assert riot_ids_in("clip #42") == set()
    assert riot_ids_in("top 10 na radiant !hand") == set()


def test_an_id_matches_only_when_the_name_and_tag_both_agree():
    me = Player(puuid="p", name="PlayerOne", tag="NA1", team="Blue")
    assert _same_id("PlayerOne#NA1", me)
    assert _same_id("acct PlayerOne#NA1", me) is False
    assert _same_id("PlayerOne#9999", me) is False
    assert _same_id("Someone#NA1", me) is False


def test_conflict_is_judged_on_taglines():
    assert _tags_in(("Nope#1234", "sub acct PlayerOne#NA1")) == {"1234", "na1"}


# --- odds and ends ------------------------------------------------------


def test_prefix_relation_needs_three_characters():
    assert _prefix_related("vae", "vaerie")
    assert _prefix_related("vaerie", "vae")
    assert not _prefix_related("ab", "abcdef")
    assert not _prefix_related("zed", "vaerie")


def test_normalise_strips_everything_but_letters_and_digits():
    assert normalise("Bigger Boy") == "biggerboy"
    assert normalise("OutlawJC_") == "outlawjc"


def test_vod_links_never_go_negative():
    assert vod_link("7", -50).endswith("t=00h00m00s")
    assert vod_link("7", 3725).endswith("t=01h02m05s")


# --- the false-negative regression -------------------------------------
#
# klips found a streamer in a Sunset match that we reported as empty. It was
# CocaPup#slay -> twitch.tv/cocapuppy: a VOD titled "short valo stream!! !nt
# !lurk" covering the whole match, a bio reading "I am CocaPup!!", and nobody
# had ever clipped it. Two separate rules kept it invisible. Layer 1 demanded an
# exact name match, so no candidate was ever created; and confirmation demanded
# a clip, which a brand-new streamer will never have. Requiring clips does not
# just lose coverage, it biases the whole tool toward streamers with an audience.


def test_a_small_streamer_with_no_clips_reaches_the_page_but_not_the_alias_table():
    """A bio naming the player in plain words is the signal that reaches
    streamers nobody clips, and it is still only a resemblance plus a claim.

    `bio_names_player` is a substring of free text -- "I am Nuke!!" -- and the
    page is where it belongs. `id_confirms`, where the channel publishes the
    whole Riot ID including the tagline, is the one that confirms.
    """
    ev = Evidence(
        name_prefix=True, vod_covers=True, match_len_s=2348, vod_overlap_s=2348,
        clips_on_vod=0, bio_names_player=True, title_says_valorant=True,
    )
    assert ev.verdict() == "likely"
    assert dataclasses.replace(ev, id_confirms=True).verdict() == "confirmed"


def test_the_name_alone_is_still_not_enough():
    """Same channel shape, but the bio does not name them: not confirmed."""
    ev = Evidence(
        name_prefix=True, vod_covers=True, match_len_s=2348, vod_overlap_s=2348,
        title_says_valorant=True,
    )
    assert ev.verdict() == "likely"


def test_a_title_naming_another_game_rules_out_even_an_exact_name():
    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1516, vod_overlap_s=1516,
        title_says_other_game="deadlock",
    )
    assert ev.verdict() == "rejected"


def test_watching_valorant_is_not_playing_valorant():
    assert game_from_title("VCT OQ Watchparty") == (False, "watchparty")
    assert game_from_title("short valo stream!! !nt !lurk") == (True, "")
    assert game_from_title("SECRET DEADLOCK STREAM") == (False, "deadlock")


def test_a_bio_names_a_player_but_not_through_an_email():
    assert bio_names("WELCOME!!! I am CocaPup!! I am a new streamer", "CocaPup")
    # The one that would have re-confirmed the wrong curry.
    assert not bio_names("BUSINESS : curry@proxy.gg", "Curry")
    assert not bio_names("follow me at curry.gg for more", "Curry")
    assert not bio_names("stand on my money im 4'8", "vae")


def test_prefix_generation_needs_a_long_enough_name():
    """'Nuke' resembles hundreds of channels; 'CocaPup' resembles a handful."""
    assert _prefix_related("CocaPup", "cocapuppy", min_len=5)
    assert not _prefix_related("Nuke", "nuke73", min_len=5)


# --- the clip pool's own name bar ---------------------------------------

def test_the_clip_pool_uses_the_same_name_bar_as_the_name_search():
    """Four letters of a shared prefix is a coincidence, and it cost a result.

    `_prefix_related` defaults to three characters, which Layer 1 overrides to
    five and Layer 4 did not. So NeoN#Rage matched twitch.tv/NeonQuin - a
    channel that merely begins with those four letters - and because NeonQuin
    was being clipped on Valorant during the match, the candidate went straight
    to confirmed and the alias was written down. The frames said otherwise:
    NeonQuin was four rounds into a different game.
    """
    assert _prefix_related("NeoN", "neonquin")              # the old default
    assert not _prefix_related("NeoN", "neonquin", min_len=MIN_PREFIX_LEN)
    assert _prefix_related("Vaerie", "vae", min_len=MIN_PREFIX_LEN) is False
    assert _prefix_related("CocaPup", "cocapuppy", min_len=MIN_PREFIX_LEN)


def test_six_characters_is_the_shortest_name_that_can_still_be_a_candidate():
    """The floor sits on an edge with no slack, so it is pinned here.

    Broadcast listings are 3,243 of a hundred-match scan's 4,336 Twitch
    requests, and this constant is most of what decides how many there are:
    measured over every distinct lobby name in aliii#2008's fortnight, 6
    buys a fifth fewer listings than 5 and reaches exactly the same 11 of 14
    confirmed ties and 7 of 7 likely ones.

    What makes it an edge rather than a setting is HENKYY. Its channel,
    henkyyyval, is tied to it by a six-character name and nothing else, so a
    floor of 7 would cost a confirmation outright - and the frames behind
    that one are the broadcast where four lobby names were read off screens
    carrying no Valorant UI word at all, which is the evidence this whole
    funnel exists to reach.
    """
    assert MIN_PREFIX_LEN == 6
    assert _prefix_related("HENKYY", "henkyyyval", min_len=MIN_PREFIX_LEN)
    assert not _prefix_related("HENKYY", "henkyyyval", min_len=7)
    # Five characters no longer buy a prefix path. Curry#2622 ->
    # curryocorre is the shape being dropped, and it never reached better
    # than unconfirmed, which the page does not show.
    assert not _prefix_related("Curry", "curryocorre", min_len=MIN_PREFIX_LEN)


def test_a_channel_from_the_clip_pool_needs_five_characters_to_be_tied_to_a_player():
    """The regression in one call, with nothing else in the lobby to decide it."""
    from clipsvalorant import db
    from clipsvalorant.resolve import ResolveReport, clip_derived_candidates

    short = Player(puuid="p1", name="NeoN", tag="Rage", team="Blue")
    long = Player(puuid="p2", name="CocaPup", tag="slay", team="Blue")

    class _Clips:
        def clips_in_window(self, *a, **k):
            return [
                {"broadcaster_id": "c1", "broadcaster_login": "neonquin",
                 "broadcaster_name": "NeonQuin"},
                {"broadcaster_id": "c2", "broadcaster_login": "cocapuppy",
                 "broadcaster_name": "cocapuppy"},
            ]

        def users(self, *, logins=None, ids=None):
            return []

    class _Match:
        id = "m1"

    with db.session(Path(tempfile.mkdtemp()) / "x.db") as conn:
        found = clip_derived_candidates(
            conn, _Clips(), _Match(), [short, long],
            0, 1800, "516575", ResolveReport(),
        )
    tied = {c.channel_login: c.player.name for c in found}
    assert tied == {"cocapuppy": "CocaPup"}


# --- the channels that have no broadcasts at all ------------------------


def _asked_at(conn, epoch: int) -> None:
    """Rewind when every listing note says it was taken.

    Two tables record that now. `twitch_no_archive` holds the empty answer
    and `twitch_listing` holds the whole listing, and both rest on the same
    comparison against the match rather than against a clock, so a test that
    rolled back only one of them would be asserting about half the cache.
    """
    conn.execute("UPDATE twitch_no_archive SET asked_at_epoch = ?", (epoch,))
    conn.execute("UPDATE twitch_listing SET listed_at_epoch = ?", (epoch,))


def _listings(answers: dict):
    """A client whose listing for each channel is given, and a log of the asking.

    An answer that is an exception is raised rather than returned, which is
    the "we could not look" case the cache must never confuse with an empty
    archive.
    """
    asked: list[str] = []

    class _Client:
        def videos(self, channel_id, *, limit=100, kind="archive"):
            asked.append(channel_id)
            got = answers.get(channel_id, [])
            if isinstance(got, Exception):
                raise got
            return got

    return _Client(), asked


def test_a_channel_with_no_archive_is_not_asked_about_again():
    """Asking is the most-made request in the program and the answer is usually no.

    Measured over a twenty-four match replay, 880 of 1,193 Twitch requests
    were broadcast listings and 756 of them came back empty. `twitch_vod`
    cannot answer any of that, because it only ever holds a row for a channel
    that *has* a broadcast, so the absence was thrown away every time and
    bought again on the next match.

    The skipped channel reads as an empty list and not as a string, which is
    the distinction `gather_evidence` branches on: "there was nothing there"
    rather than "we could not look".
    """
    client, asked = _listings({"c1": []})
    report = ResolveReport()
    with _fresh_db() as conn:
        _prefetch_videos(client, {"c1"}, report, conn, 1000)
        out = _prefetch_videos(client, {"c1"}, report, conn, 1000)
    assert asked == ["c1"]
    assert out["c1"] == [] and not isinstance(out["c1"], str)
    # Answered the second time by the whole-listing note rather than by the
    # empty-archive one, which is the general form of the same argument.
    assert (report.listings_read, report.listings_stored) == (1, 1)


def test_a_channel_asked_about_before_the_match_ended_is_asked_again():
    """The whole soundness of this rests on comparing against the match, not a clock.

    An empty listing is permanent only for matches that were already over when
    we asked: nothing covering an earlier match can appear afterwards, and a
    broadcast starting later cannot reach back over a match already finished.
    Asked *before* the match ended, the answer says nothing about it, and a
    timed cache would have happily used it anyway.
    """
    client, asked = _listings({"c1": []})
    with _fresh_db() as conn:
        _prefetch_videos(client, {"c1"}, ResolveReport(), conn, 0)
        _asked_at(conn, 500)
        assert _no_archive_before(conn, ["c1"], 1000) == set()
        _prefetch_videos(client, {"c1"}, ResolveReport(), conn, 1000)
    assert asked == ["c1", "c1"]


def test_a_broadcast_that_turns_up_later_removes_the_note():
    """A negative must never outlive the broadcast that disproves it."""
    with _fresh_db() as conn:
        empty, _ = _listings({"c1": []})
        _prefetch_videos(empty, {"c1"}, ResolveReport(), conn, 1000)
        assert conn.execute("SELECT COUNT(*) FROM twitch_no_archive").fetchone()[0] == 1
        _asked_at(conn, 0)
        streaming, _ = _listings({"c1": [_vod(0, 3600)]})
        _prefetch_videos(streaming, {"c1"}, ResolveReport(), conn, 1000)
        assert conn.execute("SELECT COUNT(*) FROM twitch_no_archive").fetchone()[0] == 0


def test_a_listing_we_could_not_fetch_changes_nothing_we_knew():
    """A rate limit or a 502 is not an answer about the channel either way.

    It must not be written down as an empty archive, and it must not erase a
    note already earned - the failure arrives as a string where a list is
    expected, and anything truthy reads as "has broadcasts" to the writer. A
    bad minute on Twitch's side should cost one request later at worst, which
    is the same rule as everywhere else here: "we could not look" and "there
    was nothing there" never collapse into each other.
    """
    def count(conn, cid):
        return conn.execute(
            "SELECT COUNT(*) FROM twitch_no_archive WHERE channel_id = ?",
            (cid,)).fetchone()[0]

    with _fresh_db() as conn:
        answered, _ = _listings({"c2": []})
        _prefetch_videos(answered, {"c2"}, ResolveReport(), conn, 1000)
        # Old enough to be asked about again, so the failure reaches the writer.
        conn.execute("UPDATE twitch_no_archive SET asked_at_epoch = 0")
        broke, _ = _listings({"c2": RuntimeError("502 from Twitch")})
        _prefetch_videos(broke, {"c2"}, ResolveReport(), conn, 1000)
        kept = count(conn, "c2")

        never, asked = _listings({"c1": RuntimeError("502 from Twitch")})
        out = _prefetch_videos(never, {"c1"}, ResolveReport(), conn, 1000)
        stored = count(conn, "c1")

    assert (kept, stored) == (1, 0)
    assert out["c1"] == "502 from Twitch"
    assert asked == ["c1"]


def test_the_listings_are_still_all_fetched_without_a_database_to_ask():
    """The audit path calls this with no connection, and must be unaffected."""
    client, asked = _listings({"c1": [], "c2": []})
    out = _prefetch_videos(client, {"c1", "c2"}, ResolveReport())
    assert sorted(asked) == ["c1", "c2"]
    assert out == {"c1": [], "c2": []}


# --- bios the clip pool has already been asked for ----------------------


class _Lobby:
    """Enough of a Match for Layer 4, which only ever reads the id."""

    id = "m1"


def _pool(*ids: str, bio: str = "no riot id in here"):
    """A clip pool of these broadcasters, and a record of whose bios we paid for.

    The bio the fake hands back is the *live* one, so a test can tell which
    path produced a tie: anything found in a different bio came off the disk.
    """
    asked: list[str] = []

    class _Client:
        def clips_in_window(self, *a, **k):
            return [{"broadcaster_id": i, "broadcaster_login": i,
                     "broadcaster_name": i} for i in ids]

        def users(self, *, logins=None, ids=None):
            asked.extend(ids or [])
            return [{"id": i, "login": i, "display_name": i, "description": bio}
                    for i in (ids or [])]

    return _Client(), asked


def _fresh_db():
    return db.session(Path(tempfile.mkdtemp()) / "x.db")


def test_a_bio_already_on_disk_is_not_fetched_again():
    """The clip pool repeats, and a second scan must not pay for it twice.

    The pool is every Valorant clip created worldwide in those minutes, so the
    few hundred channels with an audience come back match after match and scan
    after scan. Measured against four real matches of an account already in
    the database, 684 of 684 pool channels had their bio stored and the nine
    /helix/users calls became none.

    This docstring used to call that most of what a match with no broadcast
    costs, which was wrong and measured wrong. A scan does not pay by the bio:
    /helix/users takes a hundred ids, so eighty cached bios out of a hundred
    can still cost the same single request. Replayed properly it is about 1.4%
    of a scan's requests and 0.07s a match against 4.7s. Worth having and
    nearly free, but the listings were where the requests actually were.
    """
    client, asked = _pool("c1", "c2")
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "login": "c1",
                                 "description": "already read this one"})
        clip_derived_candidates(conn, client, _Lobby(), [_player()],
                                0, 1800, "516575", ResolveReport())
    assert asked == ["c2"]


def test_a_stored_bio_still_ties_a_channel_to_the_player():
    """The saving must not cost the layer its reach.

    Reading bios is the only part of Layer 4 that reaches a channel whose name
    says nothing about the Riot ID, so a cache that quietly stopped finding
    those would be a straight loss. The stored bio names the player and the
    live one does not, so only the disk can produce this tie.
    """
    client, asked = _pool("c1")
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "login": "someoneelse",
                                 "description": "main: Vaerie#1234"})
        found = clip_derived_candidates(conn, client, _Lobby(), [_player()],
                                        0, 1800, "516575", ResolveReport())
    assert asked == []
    assert [(c.channel_login, c.source) for c in found] == [("c1", "clip_window+bio")]


def test_a_bio_too_old_to_trust_is_read_again():
    """A cached bio can only cost a link by being out of date.

    The one way this loses something is a streamer who put their Riot ID in
    their bio after we last looked. Fourteen days bounds that, and it is
    Twitch's own retention for a channel without a subscription - so a bio
    older than the cutoff could only have mattered to a match whose broadcast
    is already gone.
    """
    client, asked = _pool("c1")
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "login": "c1", "description": "old"})
        conn.execute(
            "UPDATE twitch_channel SET description_fetched_at = ?, first_seen = ?",
            (_ago(BIO_TTL_S + 60), _ago(BIO_TTL_S + 60)),
        )
        clip_derived_candidates(conn, client, _Lobby(), [_player()],
                                0, 1800, "516575", ResolveReport())
    assert asked == ["c1"]


def test_a_channel_known_only_from_a_clip_has_no_bio_to_reuse():
    """Only /helix/users carries a bio, and the pool itself does not.

    Every channel in the pool gets written down as a side effect of being
    there, so if the absence of a bio were read as an empty one, the first
    sighting would poison the cache for a fortnight and the layer would stop
    finding anything at all.
    """
    client, asked = _pool("c1")
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "broadcaster_login": "c1",
                                 "display_name": "c1"})
        assert _fresh_bios(conn, ["c1"]) == {}
        clip_derived_candidates(conn, client, _Lobby(), [_player()],
                                0, 1800, "516575", ResolveReport())
    assert asked == ["c1"]


def test_a_sighting_without_a_bio_does_not_make_an_old_one_look_fresh():
    """`last_seen` moves on every sighting; the bio's own stamp must not.

    A channel turns up in a clip pool constantly, and each of those is a write
    to its row. If that write moved the bio's timestamp, a bio read once would
    look freshly checked forever and the fortnight would never elapse.
    """
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "login": "c1", "description": "x"})
        old = _ago(BIO_TTL_S + 60)
        conn.execute("UPDATE twitch_channel SET description_fetched_at = ?", (old,))
        _remember_channel(conn, {"id": "c1", "broadcaster_login": "c1"})
        row = conn.execute(
            "SELECT description, description_fetched_at AS at FROM twitch_channel"
        ).fetchone()
    assert (row["description"], row["at"]) == ("x", old)


def test_an_unstamped_bio_is_read_again_rather_than_guessed_at():
    """Every row written before the column existed has no stamp at all.

    `first_seen` stands in, which is the earliest the bio can have been read.
    An unknown age therefore reads as the oldest plausible one and the bio is
    fetched, rather than trusted on the strength of a guess.
    """
    with _fresh_db() as conn:
        _remember_channel(conn, {"id": "c1", "login": "c1", "description": "x"})
        conn.execute(
            "UPDATE twitch_channel SET description_fetched_at = NULL, first_seen = ?",
            (_ago(BIO_TTL_S + 60),),
        )
        assert _fresh_bios(conn, ["c1"]) == {}
        conn.execute("UPDATE twitch_channel SET first_seen = ?", (_ago(60),))
        assert _fresh_bios(conn, ["c1"]) == {"c1": "x"}


# --- re-reading what is already on disk ---------------------------------

def _encounter(conn, *, riot_id, login, verdict, evidence, channel_id="c1"):
    import json

    if conn.execute("SELECT 1 FROM match WHERE id = 'm1'").fetchone() is None:
        conn.execute(
            "INSERT INTO match (id, started_at, started_at_epoch, ingested_at,"
            " raw_json) VALUES ('m1','',0,'','{}')"
        )
    conn.execute(
        "INSERT INTO encounter (match_id, puuid, riot_id, channel_id, channel_login,"
        " vod_id, confidence, verified_how, verdict, evidence, found_at)"
        " VALUES ('m1','p',?,?,?,'v',0.95,'clip_window',?,?,'')",
        (riot_id, channel_id, login, verdict, json.dumps(evidence.__dict__)),
    )


def test_a_withdrawn_rule_is_applied_to_what_was_already_written_down():
    """The expensive half of a verdict is the evidence, and it is on the row.

    So a rule we have stopped believing can be withdrawn from the whole
    database for nothing - no Twitch call, no frame - which is the only way a
    match whose broadcasts Twitch has already deleted ever gets corrected.
    Without it, NeoN#Rage -> twitch.tv/NeonQuin would have been fixed on the
    18 November match and left standing on the 6 November one forever.
    """
    import tempfile
    from pathlib import Path

    from clipsvalorant import db
    from clipsvalorant.resolve import restate_verdicts

    ev = Evidence(
        name_prefix=True, vod_covers=True, match_len_s=1745, vod_overlap_s=1745,
        clips_on_vod=2, valorant_clips_on_vod=1, clips_inside_match=1,
    )
    path = Path(tempfile.mkdtemp()) / "x.db"
    with db.session(path) as conn:
        _encounter(conn, riot_id="NeoN#Rage", login="neonquin",
                   verdict="confirmed", evidence=ev)
        conn.execute(
            "INSERT INTO alias (riot_name, riot_tag, channel_id, source,"
            " confidence, confirmed_at) VALUES ('NeoN','Rage','c1','clip_window',0.95,'')"
        )
        out = restate_verdicts(conn)

        assert out.withdrawn == 1
        assert out.aliases_dropped == 1
        row = conn.execute("SELECT verdict FROM encounter").fetchone()
        # The prefix was never good enough either, so nothing is left of it.
        assert row["verdict"] == "unconfirmed"
        assert conn.execute("SELECT COUNT(*) AS n FROM alias").fetchone()["n"] == 0


def test_restating_leaves_a_confirmation_the_screen_paid_for_alone():
    import tempfile
    from pathlib import Path

    from clipsvalorant import db
    from clipsvalorant.resolve import restate_verdicts

    ev = Evidence(
        name_exact=True, vod_covers=True, match_len_s=1745, vod_overlap_s=1745,
        lobby_names_seen=tuple(str(i) for i in range(CERTAIN_NAMES)),
    )
    path = Path(tempfile.mkdtemp()) / "y.db"
    with db.session(path) as conn:
        _encounter(conn, riot_id="CocaPup#slay", login="cocapuppy",
                   verdict="confirmed", evidence=ev)
        out = restate_verdicts(conn)
        assert out.changed == 0
        assert conn.execute(
            "SELECT verdict FROM encounter"
        ).fetchone()["verdict"] == "confirmed"


def test_an_expired_broadcast_does_not_delete_a_confirmation():
    """Reported on the author's account: twitch.tv/cocapuppy was confirmed off
    ten of ten lobby names, and a later scan dropped it from the page.

    Nothing about the streamer had changed. Twitch had deleted the broadcast,
    so the re-run reached "no VOD holds enough of the match" and wrote that
    over the row. It is the one rejection every match earns eventually, it is
    a fact about retention rather than about the lobby, and the confirmation
    it overwrites can never be made again - the video is gone.
    """
    import tempfile
    from pathlib import Path

    from clipsvalorant import db
    from clipsvalorant.resolve import Candidate, _remember_encounter

    seen = Evidence(
        vod_covers=True, match_len_s=1745, vod_overlap_s=1745,
        lobby_names_seen=tuple(str(i) for i in range(CERTAIN_NAMES)),
    )
    player = Player(puuid="p", name="CocaPup", tag="slay", team="Blue")
    path = Path(tempfile.mkdtemp()) / "z.db"
    with db.session(path) as conn:
        conn.execute(
            "INSERT INTO match (id, started_at, started_at_epoch, ingested_at,"
            " raw_json) VALUES ('m1','',0,'','{}')"
        )
        was = Candidate("m1", player, "c1", "cocapuppy", "cocapuppy",
                        "name_prefix", evidence=seen)
        _remember_encounter(conn, "m1", was, True)
        assert was.verdict == "confirmed"

        # The same channel, the same match, a fortnight later: the broadcast
        # is gone and nothing else was learned.
        expired = Candidate("m1", player, "c1", "cocapuppy", "cocapuppy",
                            "name_prefix",
                            evidence=Evidence(name_prefix=True, match_len_s=1745))
        assert expired.verdict == "rejected"
        _remember_encounter(conn, "m1", expired, True)
        assert conn.execute(
            "SELECT verdict FROM encounter"
        ).fetchone()["verdict"] == "confirmed"


def test_a_rejection_we_actually_learned_is_still_written_down():
    """The guard above must not turn into "confirmations are permanent". A
    broadcast we read and found a different game in is a real change of mind."""
    import tempfile
    from pathlib import Path

    from clipsvalorant import db
    from clipsvalorant.resolve import Candidate, _remember_encounter

    player = Player(puuid="p", name="NeoN", tag="Rage", team="Blue")
    path = Path(tempfile.mkdtemp()) / "w.db"
    with db.session(path) as conn:
        conn.execute(
            "INSERT INTO match (id, started_at, started_at_epoch, ingested_at,"
            " raw_json) VALUES ('m1','',0,'','{}')"
        )
        _remember_encounter(conn, "m1", Candidate(
            "m1", player, "c1", "neonquin", "NeonQuin", "clip_window",
            evidence=Evidence(
                vod_covers=True, match_len_s=1745, vod_overlap_s=1745,
                lobby_names_seen=tuple(str(i) for i in range(CERTAIN_NAMES)))), True)
        later = Candidate("m1", player, "c1", "neonquin", "NeonQuin",
                          "clip_window",
                          evidence=Evidence(vod_covers=True, match_len_s=1745,
                                            vod_overlap_s=1745, frames_read=10,
                                            valorant_ui_frames=7,
                                            vod_other_match=True))
        assert later.verdict == "rejected"
        _remember_encounter(conn, "m1", later, True)
        assert conn.execute(
            "SELECT verdict FROM encounter"
        ).fetchone()["verdict"] == "rejected"


# --- the stored listing, which is what buys the five minutes -------------


def _vod_on(channel: str, vid: str, created: int, duration: int) -> Vod:
    return Vod(id=vid, channel_id=channel, stream_id=None, title="", created_at="",
               created_epoch=created, duration_s=duration, url="")


def test_a_stored_listing_is_handed_back_without_a_request():
    """The listing is the request this program makes most and never reused.

    `twitch_no_archive` wrote down the empty answer and `twitch_vod` wrote
    down the broadcasts, but nothing wrote down *when* the listing was taken,
    so a channel that has an archive was re-listed on every scan that saw it:
    3,243 of a hundred-match scan's 4,336 Twitch requests, with no batch form
    of the question to fall back on. Holding the listing is the only way to
    stop paying for it.
    """
    client, asked = _listings({"c1": [_vod_on("c1", "v1", 0, 3600)]})
    report = ResolveReport()
    with _fresh_db() as conn:
        first = _prefetch_videos(client, {"c1"}, report, conn, 1000)
        again = _prefetch_videos(client, {"c1"}, report, conn, 1000)
    assert asked == ["c1"]
    assert [v.id for v in again["c1"]] == [v.id for v in first["c1"]] == ["v1"]
    assert (report.listings_read, report.listings_stored) == (1, 1)


def test_a_listing_taken_before_the_match_ended_is_asked_for_again():
    """The same comparison the empty answer rests on, applied to the whole thing.

    A listing is a complete answer only about matches that had already
    finished when it was read - a broadcast that began afterwards can cover a
    later match and will not be in it. Comparing against a clock instead
    would hand back a listing that is simply missing the broadcast we are
    looking for, and a missing broadcast reads exactly like a player who was
    not streaming.
    """
    client, asked = _listings({"c1": [_vod_on("c1", "v1", 0, 3600)]})
    with _fresh_db() as conn:
        _prefetch_videos(client, {"c1"}, ResolveReport(), conn, 1000)
        _asked_at(conn, 500)
        assert _stored_listings(conn, ["c1"], 1000) == {}
        _prefetch_videos(client, {"c1"}, ResolveReport(), conn, 1000)
    assert asked == ["c1", "c1"]


def test_a_broadcast_that_has_been_deleted_leaves_the_index():
    """A VOD read back from disk must still exist, or it is a dead link.

    Twitch deletes broadcasts at 14 days for an unsubscribed channel, and an
    index that only ever adds would keep offering one long after it was gone -
    chosen as the covering broadcast, opened, and found to be nothing. The
    listing that no longer mentions it is the evidence that it went.
    """
    with _fresh_db() as conn:
        two, _ = _listings({"c1": [_vod_on("c1", "v1", 0, 3600),
                                   _vod_on("c1", "v2", 7200, 3600)]})
        _prefetch_videos(two, {"c1"}, ResolveReport(), conn, 1000)
        _asked_at(conn, 0)
        one, _ = _listings({"c1": [_vod_on("c1", "v2", 7200, 3600)]})
        _prefetch_videos(one, {"c1"}, ResolveReport(), conn, 1000)
        left = {r[0] for r in conn.execute("SELECT id FROM twitch_vod")}
    assert left == {"v2"}


def test_a_listing_that_hit_its_ceiling_does_not_delete_what_it_could_not_reach():
    """Pruning is bounded by how far back the listing actually got.

    `videos` asks for a hundred broadcasts, so a busy channel's older ones
    are absent because the page ran out rather than because they were
    deleted. Reading that as an absence would throw away exactly the rows a
    long window needs, and silently.
    """
    full = [_vod_on("c1", f"v{i}", 100_000 + i * 7200, 3600)
            for i in range(LISTING_CEILING)]
    with _fresh_db() as conn:
        old, _ = _listings({"c1": [_vod_on("c1", "ancient", 0, 3600)]})
        _prefetch_videos(old, {"c1"}, ResolveReport(), conn, 1000)
        _asked_at(conn, 0)
        recent, _ = _listings({"c1": full})
        _prefetch_videos(recent, {"c1"}, ResolveReport(), conn, 1000)
        left = {r[0] for r in conn.execute("SELECT id FROM twitch_vod")}
    assert "ancient" in left and len(left) == LISTING_CEILING + 1


# --- the roster deciding who is worth a listing -------------------------


def _sweeping(conn, *, since: int, until: int, every: int = 120) -> None:
    """Record an unbroken run of sweeps over [since, until]."""
    at = since
    while at <= until:
        conn.execute("INSERT OR REPLACE INTO twitch_sweep (at_epoch, channels) "
                     "VALUES (?,?)", (at, 1))
        at += every


def _was_live(conn, channel_id: str, start: int, end: int,
              game_id: str = "516575") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO twitch_live (stream_id, channel_id, login, "
        "game_id, title, started_epoch, last_seen_epoch, first_seen_epoch) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (f"s-{channel_id}", channel_id, channel_id, game_id, "", start, end, start))


def test_a_match_the_roster_was_not_awake_for_is_answered_as_before():
    """An index that was asleep must say so, not say nobody was streaming.

    A scan reaches back a fortnight and the sweep has only been running since
    whenever the box was last up. An empty answer there would rule out every
    near-miss in every older match at once - silently, and looking exactly
    like an ordinary afternoon where nobody in the lobby happened to be
    streaming. This is the same distinction `_prefetch_videos` keeps between
    an empty listing and a failed one.
    """
    from clipsvalorant import roster

    with _fresh_db() as conn:
        _sweeping(conn, since=10_000, until=20_000)
        assert roster.live_during_if_covered(
            conn, 5_000, 6_000, now=20_050) is None
        assert roster.live_during_if_covered(
            conn, 15_000, 16_000, now=20_050) == set()


def test_a_gap_in_the_sweeping_is_not_coverage():
    """A sweeper that was down leaves a hole its own rows cannot show.

    Every channel that began and ended inside the hole is simply missing, and
    a missing channel reads as a channel that was not streaming. So the
    sweeps are recorded separately and coverage is the current unbroken run,
    not the earliest row in the table.
    """
    from clipsvalorant import roster

    with _fresh_db() as conn:
        _sweeping(conn, since=10_000, until=12_000)
        _sweeping(conn, since=50_000, until=60_000)
        assert roster.covered_since(conn, now=60_050) == 50_000
        assert roster.live_during_if_covered(
            conn, 11_000, 11_500, now=60_050) is None


def test_a_stale_roster_covers_nothing_at_all():
    """If the sweeper is not running now, it cannot vouch for a minute ago."""
    from clipsvalorant import roster

    with _fresh_db() as conn:
        _sweeping(conn, since=10_000, until=20_000)
        assert roster.covered_since(conn, now=20_050) == 10_000
        assert roster.covered_since(conn, now=99_000) is None


def test_a_near_miss_the_roster_never_saw_is_not_worth_a_listing():
    """The question the prefix floor and the cap were both approximating.

    Without the roster the only thing separating a near-miss worth a
    broadcast listing from one that is not is the name, so the floor has to
    be high and the count capped - and OPEN.md section 5 measures what that
    costs. With it, the question is simply whether the channel was in fact
    streaming Valorant while the match was played.
    """
    from clipsvalorant.resolve import channels_worth_listing

    hits = [
        {"id": "a", "broadcaster_login": "vaerie", "display_name": "vaerie"},
        {"id": "b", "broadcaster_login": "vaelynn", "display_name": "vaelynn"},
    ]
    assert channels_worth_listing("vae", hits, live={"a"}) == ["a"]
    assert channels_worth_listing("vae", hits, live=set()) == []


def test_a_three_letter_name_reaches_its_channel_once_the_roster_can_answer():
    """`vae#100` -> `vaerie` is one of three confirmations a floor of six loses.

    The floor was only ever about cost: a three-letter Riot ID resembles a
    hundred channels and each one used to be a Twitch request. It is not
    about confidence - confirmation is four lobby names off a post-game
    scoreboard either way, which is a far stronger gate than the clip test
    that let `NeoN#Rage` -> `NeonQuin` through when the floor was last three.
    """
    from clipsvalorant.resolve import channels_worth_listing

    hits = [{"id": "a", "broadcaster_login": "vaerie", "display_name": "vaerie"}]
    assert channels_worth_listing("vae", hits) == []
    assert channels_worth_listing("vae", hits, live={"a"}) == ["a"]


def test_an_exact_name_match_is_listed_whether_the_roster_saw_it_or_not():
    """The roster decides among near-misses; it does not overrule a name.

    Its recall is 99.2% and measured, not 100%, and the one candidate that
    must never be lost to that last fraction is the channel actually called
    what the player is called.
    """
    from clipsvalorant.resolve import channels_worth_listing

    hits = [{"id": "a", "broadcaster_login": "curry", "display_name": "curry"}]
    assert channels_worth_listing("Curry", hits, live=set()) == ["a"]


def test_old_broadcasts_are_dropped_and_recent_ones_are_not():
    """`prune` was written with the table and never called by anything.

    Measured on the box once the sweep had run unbroken for 18.5 hours:
    23,258 broadcast rows, about 30,000 a day, which over the sixty days
    `KEEP_LIVE_DAYS` allows is 1.8 million rows and a few hundred megabytes
    on a machine with 952 MB and onnxruntime already in it.
    """
    from clipsvalorant import roster

    now = 100 * 86400
    with _fresh_db() as conn:
        _was_live(conn, "ancient", now - 90 * 86400, now - 90 * 86400 + 600)
        _was_live(conn, "recent", now - 2 * 86400, now - 2 * 86400 + 600)
        _sweeping(conn, since=now - 90 * 86400, until=now - 90 * 86400 + 600)
        _sweeping(conn, since=now - 600, until=now)
        conn.commit()

        gone = roster.prune(conn, days=60, now=now)

        left = {r[0] for r in conn.execute("SELECT channel_id FROM twitch_live")}
        assert gone == 1
        assert left == {"recent"}, "prune took the wrong broadcasts"
        oldest = conn.execute("SELECT MIN(at_epoch) FROM twitch_sweep").fetchone()[0]
        assert oldest >= now - 600, "a sweep older than the horizon survived"


def test_pruning_cannot_shrink_what_the_roster_vouches_for():
    """The one way pruning could manufacture a false negative, pinned.

    `covered_since` walks the sweeps backwards from now and stops at the
    first gap, so what it returns is the start of the current unbroken run.
    Deleting rows from before the horizon therefore cannot shorten that run
    unless the run is itself older than the horizon - but if it ever did,
    every near-miss in the matches it used to cover would start being asked
    about again, which is slower and never wrong. Getting this backwards is
    what would be unsafe, so the direction is asserted rather than assumed.
    """
    from clipsvalorant import roster

    now = 100 * 86400
    with _fresh_db() as conn:
        # Two runs: one long past the horizon, one covering the last hour.
        _sweeping(conn, since=now - 90 * 86400, until=now - 90 * 86400 + 6000)
        _sweeping(conn, since=now - 3600, until=now)
        conn.commit()
        before = roster.covered_since(conn, now=now)

        roster.prune(conn, days=60, now=now)

        after = roster.covered_since(conn, now=now)
        assert before == after == now - 3600
        # And a match inside the surviving run is still answerable locally.
        assert roster.live_during_if_covered(
            conn, now - 1800, now - 1700, now=now) == set()


def test_the_roster_loop_prunes_on_a_timer_not_every_sweep():
    """`prune` filters `twitch_live` on `last_seen_epoch`, and that table is
    indexed on `(started_epoch, last_seen_epoch)`, `started_epoch` and
    `channel_id` - none of which that predicate can use. So the delete is a
    table scan: fine twice a day, absurd every two minutes."""
    from clipsvalorant import roster

    assert roster.PRUNE_EVERY_S >= 3600
    assert roster.PRUNE_EVERY_S < roster.KEEP_LIVE_DAYS * 86400
    assert roster.PRUNE_EVERY_S > roster.SWEEP_EVERY_S
