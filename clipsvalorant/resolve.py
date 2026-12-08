"""Phase 2 - work out which players in a match were streaming, and where to look.

The funnel, cheapest first (PLAN.md section 0):

  Layer 2  alias table         one local query, free
  Layer 1  name match          ~1 Twitch call per player
  Layer 3  Riot ID harvest     bio + VOD titles, regex for NAME#TAG
  Layer 4  clip window         every Valorant clip made during the match

and then, over every candidate any layer produced, the part that actually decides:

  evidence  a VOD that covers the match, AND proof that the VOD contained
            Valorant during the match's own minutes.

That second clause is load-bearing. A VOD that merely spans the match proves only
that the channel was broadcasting something - which is true of any channel that
streams daily, and is how a lobby-mate called Curry got matched to twitch.tv/curry,
a radiant Valorant streamer who was, during that window, broadcasting Deadlock.
A name can collide; a broadcast clock cannot tell you what was on screen.

So the only thing allowed to say "confirmed" is a tie to *this* match: a clip cut
from the covering VOD, filed under Valorant, at an offset inside the match. Clips
carry video_id, vod_offset and game_id, which makes a past broadcast's game
timeline reconstructable after the fact - the one thing GET /helix/videos cannot
tell you. Everything weaker is reported as a candidate and never written to the
alias table, because a wrong alias is permanent: Layer 2 would hand it back first,
forever, and the mistake would look like history repeating as corroboration.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from clipsvalorant import calibrate, cpu, db, roster
from clipsvalorant.cancel import Cancelled, CancelToken, NullToken
from clipsvalorant.config import Config
from clipsvalorant.models import Match, Player
from clipsvalorant.twitch import TwitchClient, Vod
from clipsvalorant.vision import Reader, wanted_names
from clipsvalorant.vod import PLAYLIST_WORKERS, FrameReader, missing_tools
from clipsvalorant.watch import CERTAIN_NAMES, MAX_FRAMES, watch

log = logging.getLogger(__name__)

# A stream may be picked up moments into agent select, so allow a little slack at
# the edges when asking whether a broadcast spans a match outright.
VOD_SLACK_S = 45

# A broadcast that holds most of the match is worth looking at even if it missed
# the start - the later rounds are still in it, and the link maths already refuses
# to point at a moment before the stream began. Curry's VOD began 129s after the
# match did; what ruled it out was having no Valorant in it, not the late start.
MIN_OVERLAP = 0.6

# Candidate generation is deliberately loose, because confirmation is strict.
# Requiring an exact name match was how CocaPup#slay -> twitch.tv/cocapuppy was
# missed entirely: the VOD was titled "short valo stream!!" and covered the whole
# match, but no candidate was ever created, so no evidence was ever weighed.
# The floor is only about cost - a 4-character Riot ID like "Nuke" resembles
# hundreds of channels, and each one costs a /videos call. Those calls are
# 3,243 of a hundred-match scan's 4,336 Twitch requests, so this constant
# and MAX_PREFIX_CANDIDATES between them set both the wall clock and the
# recall ceiling.
#
# They had only ever been moved one at a time and judged on one of those two
# axes. Measured 2026-11-22 over the whole surface - every distinct lobby
# name in aliii#2008's fortnight for the cost, every name/channel tie this
# project has ever made for the recall - 6 is the one move that is free:
# 2,423 listings against 2,949 at 5, a fifth fewer, with the same 11 of 14
# confirmed ties and the same 7 of 7 likely. Nothing shown on the page
# changes; the single difference is one unconfirmed tie, and unconfirmed is
# never shown.
#
# 6 is exactly the edge and has no slack. HENKYY -> henkyyyval turns on
# a six-character name, so 7 would cost a confirmation. Going the other way
# is worse than it looks: 3 recovers vae, yay and Liv, the three-character
# ties that nothing can reach now, but only alongside a cap high enough to
# cost 238% more listings, because a short name resembles a great many
# channels. Lowering the cap instead costs reduxx -> reduxxval at four,
# which is two of the thirty-one matches this project has ever shown a
# streamer in.
MIN_PREFIX_LEN = 6

# The floor when the roster can say who was broadcasting Valorant during the
# match. Three, which is where it started, because the only reason it was
# raised was cost: `NeoN#Rage` -> `twitch.tv/NeonQuin` was the failure, and
# what fixed that was not the floor but `CERTAIN_NAMES = 4` names off a
# post-game scoreboard and `other_valorant` withdrawing an alias when the
# frames show somebody else's match. Loose generation, strict confirmation -
# and the three ties a floor of six cannot reach (`vae#100` -> `vaerie`,
# `yay` -> `yayster`, `Liv` -> `Livvcote`) are three of the fourteen
# confirmations this project has ever made.
#
# It is affordable here only because a candidate below the floor now costs
# a local interval query rather than a Twitch request. Measured
# 2026-12-01, lowering the floor alone takes `yay` from a handful of prefix
# candidates to 100 - which is why this is tied to the roster being able to
# answer and is not simply a smaller number.
MIN_PREFIX_LEN_LIVE = 3

# Twitch lookups run this many at a time. They are round trips, not work:
# the process is idle waiting for each one, and a lobby needs one name
# search per player and one broadcast listing per candidate.
#
# This used to say the 800 points a minute Helix allows made the width
# politeness rather than quota. Measured on 2026-11-22 over a hundred
# matches, that is wrong and it is the binding constraint on the whole
# program: 4,336 requests, 3,243 of them broadcast listings, which is 5.4
# minutes of Twitch budget before any of it is read. Eight threads reach
# that ceiling in bursts and every one of them then sleeps out the same
# window - the scan stalled 89 seconds between match 33 and match 34.
# Widening this does not buy throughput, it only makes the bursts sharper.
LOOKUP_WORKERS = 8
# Enough of a match inside a broadcast to be worth opening it. Below this there
# is no room for a sampling point to land on anything.
MIN_WATCH_WINDOW_S = 90
# How soon after a match a broadcast might still be running. Inside this window
# /helix/streams can say what a channel is playing, which is the only
# authoritative game check that exists -- and the only one a title cannot lie
# to. Outside it the question is meaningless: everyone has gone to bed.
LIVE_CHECK_H = 6
MAX_PREFIX_CANDIDATES = 6

# Layer 4's clip pool: how far past the final round to keep looking, and how
# many clips to walk. Both belong to `Lookups.clips` and to nothing else,
# because the thread warming a match ahead and the match itself have to ask
# for the same pool - a limit in two places hands back a different answer
# depending on which thread arrived first. The tail is there because a clip is
# cut after the thing it shows: a viewer watching the last round publishes it
# once the round is over.
CLIP_WINDOW_LIMIT = 500
CLIP_WINDOW_TAIL_S = 60
# How many clip pools to keep. Only the next match's is ever bought ahead, so
# two would do; four is slack for the warmer running while a match is still
# being judged. It is a cap rather than no cap because the pool is the one
# answer here that is large rather than numerous - five hundred clips is
# about 160 KB, which held for a whole scan is 16 MB at a hundred matches and
# 40 MB at the 250 the page allows, on a box with 952 MB and onnxruntime
# already in it. Everything else `Lookups` remembers is a handful of rows.
CLIP_WINDOWS_KEPT = 4

# How long a match will wait for the lookups that were started for it a
# match ago. Normally zero - they were issued while the previous match's
# frames were being read, which takes far longer. The cap is here so that
# one slow Twitch call cannot turn a head start into a delay: past this,
# the match fetches what it needs itself and the prefetch's answer is
# simply used by whoever wants it next.
PREFETCH_WAIT_S = 20.0

# How long one match waits for another to finish buying a listing or a name
# search they both want. Bounded rather than indefinite only as a belt and
# braces: the fetch releases its claim from a `finally`, so the wait always
# ends. Waking early costs one more turn of the loop and nothing else.
LISTING_WAIT_S = 30.0

# How many of the next match's broadcasts to resolve playlists for while this
# match's frames are being read. `ytdlp playlist` was 49.5s of a 418s scan -
# 17 calls, one per broadcast opened, each about 2.4s of a subprocess starting
# and then waiting on Twitch - and it sat on the critical path immediately
# before the frames that need it. There is nothing to batch it with inside one
# lobby, because a lobby almost never has two broadcasts worth opening, so the
# only way to stop paying for it is to pay for it earlier.
#
# The ceiling is for the lobby that is nothing like the measured ones. 17
# broadcasts were opened across 90 matches, so eight in one match is already
# far past anything seen; past that, resolving more is speculation bought with
# a subprocess each.
MAX_WARM_VODS = 8
# Six at a time is what `prefetch_playlists` defaults to and what measured
# best on this laptop: 3.5s for six against 13.5s one after another. Two on a
# small host, and for memory rather than for CPU - they are separate Python
# interpreters at roughly 50MB each, and the deployed Machine has 1GB with a
# scan already holding 600MB of it. The wall clock barely notices, because
# this is hidden behind OCR either way.
WARM_VOD_WORKERS = 2 if cpu.budget() <= 2 else PLAYLIST_WORKERS
# The playlist warmer waits for the lookups it depends on, and no longer:
# past this the match it was warming for is being read already and the
# broadcasts it wanted have been resolved by whoever needed them.
WARM_VOD_WAIT_S = 60.0

# Only the next match is warmed, and the temptation is to warm six, because
# the sequence says depth one rarely gets a window: of the fifteen matches in
# a cold scan that open a broadcast, eight follow a match that cost 0.8s,
# which cannot hide a 2.4s resolve.
#
# Depth six was built and measured and lost. What it pulls forward is not the
# resolve but the Twitch listing requests behind it, and those are 80% of a
# scan's requests already running at about 725 points a minute against a
# bucket of 800. Issuing them earlier does not make them cheaper, it makes
# them collide: four quota pauses, two of them 58s, the first 36s in, and
# 290.0s against 258.5-277.8s for depth one. There is no headroom to pull
# into. What it bought is not even clear - depth one paid inline for 7
# broadcasts on one run and 4 on another, against depth six's 3.
#
# Depth one stays because its cost is zero rather than because its saving was
# shown: of the 10 broadcasts the warmer speculated on, all 10 were asked for
# later, so no yt-dlp process is spent on a wrong guess. See OPEN.md
# section 9.

# How long after a broadcast people are still cutting clips out of its VOD.
CLIP_LOOKAHEAD_DAYS = 14

_NON_ALNUM = re.compile(r"[^a-z0-9]")

# A Riot ID is a 3-16 character name, then #, then a 3-5 character tag. The tag
# length rule is what keeps "FINDING #1 HUSH" and "clip #42" out of the results.
# Names may contain spaces, so the text before a # cannot be split from prose with
# any certainty - keep every plausible tail and let the comparison decide.
_RIOT_ID = re.compile(r"([A-Za-z0-9][A-Za-z0-9 _.\-]{1,30})#([A-Za-z0-9]{3,5})(?!\w)")


def normalise(name: str) -> str:
    return _NON_ALNUM.sub("", name.casefold())


# A broadcast title is free and says what a VOD contains more often than not.
# It is only ever one signal among several: titles lie by omission, and a stream
# can change game mid-broadcast.
VALORANT_WORDS = ("valorant", "valo", "vct", "radiant", "immortal", "ranked val")
OTHER_GAMES = (
    "deadlock", "fortnite", "minecraft", "apex", "league of legends", "lol ",
    "cs2", "csgo", "counter-strike", "overwatch", "rocket league", "gta",
    "rust", "dead by daylight", "dbd", "roblox", "call of duty", "warzone",
    "marvel rivals", "elden ring", "tarkov", "hearthstone", "chess", "poker",
    "just chatting", "watchparty", "watch party", "react",
)


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip() + " "


NOT_PLAYING = ("watchparty", "watch party", "react", "reacting", "just chatting")


def game_from_title(title: str) -> tuple[bool, str]:
    """(mentions Valorant, name of another activity). Watching VCT is not playing."""
    padded = _words(title)
    for phrase in NOT_PLAYING:
        if f" {phrase.strip().replace(' ', ' ')} " in padded or phrase.strip() in padded:
            return False, phrase.strip()
    if any(f" {w.strip()} " in padded for w in VALORANT_WORDS):
        return True, ""
    for other in OTHER_GAMES:
        if f" {other.strip()} " in padded:
            return False, other.strip()
    return False, ""


def bio_names(bio: str | None, player_name: str) -> bool:
    """Does the channel bio name this player in plain words?

    "WELCOME!!! I am CocaPup!!" counts. An address does not: "curry@proxy.gg"
    and "curry.gg" contain the string without anybody claiming the name, and
    that distinction is the whole difference between finding a small streamer
    and re-confirming the wrong one.
    """
    if not bio or len(normalise(player_name)) < 4:
        return False
    cleaned = re.sub(r"\S+@\S+", " ", bio)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    cleaned = re.sub(r"[\w-]+\.[A-Za-z]{2,4}", " ", cleaned)
    return re.search(
        rf"(?<![A-Za-z0-9]){re.escape(player_name)}(?![A-Za-z0-9])", cleaned, re.I
    ) is not None


def riot_ids_in(text: str | None) -> set[str]:
    """Pull NAME#TAG out of a bio or stream title. Layer 3."""
    out: set[str] = set()
    for hit in _RIOT_ID.finditer(text or ""):
        blob, tag = hit.group(1), hit.group(2)
        words = blob.split()
        tails = [" ".join(words[i:]) for i in range(len(words))]
        plausible = [t for t in tails if 3 <= len(t) <= 16]
        if not plausible and blob:
            plausible = [blob.strip()[-16:]]
        out.update(f"{t}#{tag}" for t in plausible)
    return out


def _same_id(advertised: str, player: Player) -> bool:
    """`advertised` only confirms the player if the tag AND the name agree."""
    adv_name, _, adv_tag = advertised.rpartition("#")
    return normalise(adv_tag) == normalise(player.tag) and normalise(adv_name) == normalise(
        player.name
    )


def _tags_in(advertised: tuple[str, ...]) -> set[str]:
    return {normalise(a.rpartition("#")[2]) for a in advertised}


@dataclass
class Evidence:
    """Everything we know about one (player, channel) pair, and nothing we assume."""

    name_exact: bool = False
    name_prefix: bool = False
    vod_covers: bool = False
    vod_overlap_s: int = 0
    match_len_s: int = 0
    vod_late_start_s: int = 0
    vod_early_end_s: int = 0
    vod_title: str = ""
    clips_on_vod: int = 0
    valorant_clips_on_vod: int = 0
    clips_inside_match: int = 0
    map_named_in_clip: bool = False
    advertised_ids: tuple[str, ...] = ()
    id_confirms: bool = False
    id_conflicts: bool = False
    bio_names_player: bool = False
    title_says_valorant: bool = False
    title_says_other_game: str = ""
    # Layer 5 - what the broadcast itself showed. Everything above this line is
    # circumstantial: a name, a title, a window of wall-clock. These come from
    # opening the video and reading the screen, which is the only evidence that
    # answers the actual question.
    frames_read: int = 0
    live_on_valorant: bool = False
    # The roster saw this channel broadcasting Valorant while the match was
    # being played. Recorded rather than inferred, and kept apart from
    # `live_on_valorant`, which is `/helix/streams` answering about *now* and
    # so only means anything for a match that has just finished. This one is
    # historical and is the reason the channel was worth a listing at all.
    live_on_valorant_then: bool = False
    lobby_names_seen: tuple[str, ...] = ()
    me_seen_in_vod: bool = False
    valorant_ui_frames: int = 0
    vod_not_this_match: bool = False
    # We read the broadcast, Valorant was plainly on screen, and not one of the
    # other nine players was. That is not "we could not tell": it is a different
    # game of Valorant, and it is the only thing that caught NeonQuin.
    vod_other_match: bool = False

    @property
    def wrong_game(self) -> bool:
        """Clips exist for this broadcast and none of them are Valorant."""
        return self.clips_on_vod > 0 and self.valorant_clips_on_vod == 0

    @property
    def vod_shows_this_match(self) -> bool:
        """Enough of the lobby was named on screen to rule out coincidence.

        Ten people were in that match and we know all ten names. Seeing five of
        them on a stranger's broadcast is not something a shared friend group or
        a popular name can explain.
        """
        return len(self.lobby_names_seen) >= CERTAIN_NAMES

    @property
    def ties_to_this_match(self) -> bool:
        """Something here names *this lobby*, not merely this half hour.

        A Valorant clip cut from the broadcast during the match used to count,
        and it is the reason twitch.tv/NeonQuin was reported as NeoN#Rage in
        yrn#wkmts's 18 November Lotus match. The clip proves what the title and
        the overlap could not - that Valorant was on screen - and stops there.
        For a channel that streams Valorant daily it is true of every match it
        overlaps, so it can only ever say "this is a Valorant streamer who was
        live", which is how the candidate came to our attention in the first
        place. Reading the frames settled it: at the offsets this match should
        have occupied, NeonQuin was four rounds into a different game, with a
        different ten people in it.
        """
        return self.vod_shows_this_match or self.id_confirms

    @property
    def vod_usable(self) -> bool:
        """Does a broadcast hold enough of the match to be worth a link?"""
        if self.vod_covers:
            return True
        return bool(self.match_len_s) and self.vod_overlap_s >= MIN_OVERLAP * self.match_len_s

    def confirmed_by(self) -> str | None:
        """Which signal, if any, ties this channel to this particular match."""
        if self.vod_shows_this_match:
            return (
                f"{len(self.lobby_names_seen)} of the other players in that lobby "
                "appear by name in the VOD itself"
            )
        if self.id_confirms:
            return "the Riot ID the channel advertises"
        return None

    @property
    def named_like_player(self) -> bool:
        return self.name_exact or self.name_prefix

    @property
    def looks_like_valorant(self) -> bool:
        return (
            self.valorant_clips_on_vod > 0
            or self.title_says_valorant
            or self.live_on_valorant
        )

    def verdict(self) -> str:
        """Confirmed means this lobby, not this half hour.

        Only two things earn it: the other players named on screen, and a Riot
        ID the channel publishes itself. Everything else in this class is a
        coincidence that has not happened yet - a name that resembles another
        name, a broadcast that was running, a clip proving Valorant was on.
        Those reach 'likely', which the page shows and the alias table refuses,
        and that asymmetry is deliberate: a wrong alias is permanent, and Layer
        2 would hand it back first forever.
        """
        # Layer 5: we opened the broadcast and read the lobby off the screen.
        # This sits above even the coverage test, because a stream that joined
        # late covers less of the match than the threshold wants and still
        # plainly *is* the match. Arithmetic about overlap is a guess about
        # what a broadcast contains; this is a measurement of it.
        if self.vod_shows_this_match:
            return "confirmed"
        if not self.vod_usable:
            return "rejected"
        if self.id_confirms:
            return "confirmed"
        # We looked at the broadcast and our match was not in it. This outranks
        # every circumstantial signal below, which is the whole point of
        # looking: a name that matches and a bio that agrees are still only a
        # guess, and this is not.
        if self.vod_not_this_match or self.vod_other_match:
            return "rejected"
        if self.wrong_game or self.title_says_other_game:
            return "rejected"
        if self.id_conflicts:
            # The channel advertises a Riot ID, and it is somebody else's.
            return "rejected"
        # Circumstance from here down. None of it distinguishes the player from
        # a stranger with a similar name who was also playing Valorant, so none
        # of it confirms.
        if self.clips_inside_match > 0 and self.named_like_player:
            return "likely"
        if self.named_like_player and self.bio_names_player and self.looks_like_valorant:
            return "likely"
        if self.named_like_player and self.looks_like_valorant:
            return "likely"
        return "unconfirmed"

    def reasons(self) -> list[str]:
        out: list[str] = []
        if self.name_exact:
            out.append("Twitch name matches the Riot ID exactly")
        elif self.name_prefix:
            out.append("Twitch name is a prefix-relative of the Riot ID")
        if self.vod_title:
            out.append(f'the broadcast is titled "{self.vod_title}"')
        if self.vod_covers:
            out.append("a VOD covers the whole match")
        elif self.vod_usable:
            out.append(
                f"a VOD holds {self.vod_overlap_s}s of the {self.match_len_s}s match"
            )
        else:
            out.append("no VOD holds enough of the match")
        if self.vod_late_start_s > 0:
            out.append(f"that stream began {self.vod_late_start_s}s after the match did")
        if self.vod_early_end_s > 0:
            out.append(f"that stream ended {self.vod_early_end_s}s before the match did")
        if self.clips_inside_match:
            out.append(
                f"{self.clips_inside_match} Valorant clip(s) cut from that VOD "
                "during this match's minutes, so Valorant was on screen - which "
                "is not the same as this match being on screen"
            )
        elif self.valorant_clips_on_vod:
            out.append(
                f"{self.valorant_clips_on_vod} Valorant clip(s) from that VOD, "
                "none during the match"
            )
        elif self.wrong_game:
            out.append(
                f"{self.clips_on_vod} clip(s) from that VOD and not one is Valorant - "
                "they were streaming something else"
            )
        else:
            out.append("nobody clipped that VOD, so its game is unknown")
        if self.live_on_valorant:
            out.append("that channel is live on Valorant right now")
        if self.title_says_valorant:
            out.append("that broadcast's title says Valorant")
        if self.title_says_other_game:
            out.append(f"that broadcast's title says {self.title_says_other_game}, not Valorant")
        if self.bio_names_player:
            out.append("the channel bio names this player in plain words")
        if self.map_named_in_clip:
            out.append("a clip title names this match's map")
        if self.lobby_names_seen:
            shown = ", ".join(sorted(self.lobby_names_seen)[:4])
            more = len(self.lobby_names_seen) - 4
            out.append(
                f"{len(self.lobby_names_seen)} of this lobby's players are named "
                f"on screen in that VOD ({shown}{f', +{more} more' if more > 0 else ''})"
            )
            if self.me_seen_in_vod:
                out.append("your own Riot name is on screen in that VOD")
        elif self.vod_other_match:
            out.append(
                f"we read {self.frames_read} frames of that VOD, {self.valorant_ui_frames} "
                "of them plainly Valorant, and not one player from this lobby was on "
                "screen - they were in a different game"
            )
        elif self.vod_not_this_match:
            out.append(
                f"we read {self.frames_read} frames of that VOD and found no sign "
                "of this match"
            )
        if self.id_confirms:
            out.append("the channel advertises this exact Riot ID")
        elif self.id_conflicts:
            out.append(f"the channel advertises a different Riot ID ({', '.join(self.advertised_ids)})")
        return out


@dataclass
class Candidate:
    match_id: str
    player: Player
    channel_id: str
    channel_login: str
    display_name: str
    source: str
    vod: Vod | None = None
    evidence: Evidence = field(default_factory=Evidence)

    @property
    def verdict(self) -> str:
        return self.evidence.verdict()

    @property
    def confidence(self) -> float:
        return {"confirmed": 0.95, "likely": 0.5, "unconfirmed": 0.25, "rejected": 0.0}[
            self.verdict
        ]


@dataclass
class ResolveReport:
    matches_checked: int = 0
    players_checked: int = 0
    name_candidates: int = 0
    clips_seen: int = 0
    clip_channels: int = 0
    # Layer 4's clip windows: how many were walked, and how many of those a
    # thread nobody waits on had already walked by the time the match wanted
    # them. Counted apart because the whole change is worth nothing if the
    # second number is not the first - a warmer that never lands costs the
    # same requests a match later and looks identical in the wall clock of a
    # single run. "Count requests, not items", applied to a head start.
    clip_windows_read: int = 0
    clip_windows_prefetched: int = 0
    bios_read: int = 0
    # Bios answered off disk instead. Reported rather than folded into
    # `bios_read`, because the two numbers say different things: one is what
    # this scan cost Twitch, the other is what it did not have to.
    bios_cached: int = 0
    # Broadcast listings asked for, and the ones answered off disk because the
    # channel had no archive by the time the match ended. Asking is the
    # most-made request in the program, so these two are worth seeing apart.
    listings_read: int = 0
    # Of `listings_read`, how many came back as an error instead of a list.
    # Counted because it was not, and a scan where thirty listings failed
    # read exactly like a scan where thirty channels had no archive. The
    # consequence is a silent false negative: a candidate whose listing
    # failed has no broadcast, so it cannot be confirmed or even called
    # likely, and it is ruled out alongside the people who simply were not
    # streaming. Measured once, on an interrupted scan of `d3mur#ari`: one
    # failed listing for `pard0nval`, whose VOD covered the whole match, and
    # a `likely` that the same scan found when nothing failed.
    listings_failed: int = 0
    listings_known: int = 0
    # Matches the roster was awake for, and so could answer locally. The rest
    # fell back to asking Twitch about every near-miss, which is what a scan
    # reaching back past the index always will.
    roster_matches: int = 0
    # Listings read back whole from `shared.twitch_vod` rather than fetched,
    # because the channel was listed after this match had already ended.
    # Apart from `listings_known`, which is only the empty answer: this one
    # is the channel that *has* broadcasts and whose listing we hold, which
    # is the request there was previously no way to avoid making twice.
    listings_stored: int = 0
    # Listings this scan already had in hand because an earlier match in the
    # same scan needed the same channel. Counted apart from `listings_known`,
    # which is the channel being known to have no archive at all: one is a
    # question answered off disk, the other is a question asked twice.
    listings_reused: int = 0
    # Of `listings_read`, how many were fetched a match ahead,
    # while the previous match's frames were being read. The scan
    # never waited for these.
    listings_prefetched: int = 0
    searches_read: int = 0
    searches_known: int = 0
    frames_read: int = 0
    # Frames a reader finished after a reader beside it had already settled
    # the candidate. The price of reading several at once, and reported
    # rather than buried: it is the one number that says whether the width of
    # the machine is costing more than it saves. Measured over the 114
    # watched candidates on disk it should come to about 3.5% of
    # `frames_read`, because 95 of them spend the whole budget anyway.
    frames_spare: int = 0
    calibrated: int = 0
    uncalibrated: int = 0
    # Ties that an earlier run wrote down as certain and this one read the
    # broadcast and withdrew. Counted and reported, never silent: a result
    # vanishing between two scans of the same account is exactly the thing
    # that looks like the page losing it.
    aliases_dropped: int = 0
    # Of `calibrated`, how many needed no frames of their own because
    # the confirmation pass had already read enough.
    calibrated_free: int = 0
    # What re-reading the stored verdicts changed before this run fetched
    # anything. None when nobody looked.
    restated: "Restatement | None" = None
    confirmed: list[Candidate] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    rejected: list[Candidate] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def file(self, cand: Candidate) -> None:
        {"confirmed": self.confirmed, "likely": self.candidates,
         "unconfirmed": self.candidates, "rejected": self.rejected}[cand.verdict].append(cand)

    @property
    def likely(self) -> list[Candidate]:
        """The candidates that reach the page. `candidates` also holds the rest."""
        return [c for c in self.candidates if c.verdict == "likely"]

    @property
    def unverified(self) -> list[Candidate]:
        return [c for c in self.candidates if c.verdict != "likely"]

    def summary(self) -> str:
        # Likely and unverified are counted apart on purpose. `candidates`
        # holds both, but only confirmed and likely are ever shown, so one
        # combined "unverified" number reads as a count of things to go and
        # look at - and then most of them are nowhere on the page, which
        # looks exactly like the page losing them.
        return (
            f"{self.matches_checked} match(es), {self.players_checked} player(s) checked, "
            f"{self.name_candidates} name candidate(s), "
            f"{self.clips_seen} clip(s) from {self.clip_channels} channel(s), "
            f"{self.bios_read} bio(s) read, "
            + (f"{self.bios_cached} already on disk, " if self.bios_cached else "")
            + (f"{self.listings_read} broadcast listing(s), " if self.listings_read else "")
            + (f"{self.listings_failed} listing(s) we could not fetch, "
               if self.listings_failed else "")
            + (f"{self.listings_known} channel(s) known to have none, "
               if self.listings_known else "")
            + (f"{self.listings_reused} listing(s) already in hand, "
               if self.listings_reused else "")
            + (f"{self.clip_windows_read} clip window(s), "
               f"{self.clip_windows_prefetched} of them bought a match ahead, "
               if self.clip_windows_read else "")
            + (f"{self.frames_read} VOD frame(s) read, " if self.frames_read else "")
            + (f"{self.frames_spare} read beside them and not needed, "
               if self.frames_spare else "")
            + (f"{self.aliases_dropped} earlier tie(s) withdrawn, "
               if self.aliases_dropped else "")
            + f"{len(self.confirmed)} confirmed, {len(self.likely)} likely, "
            f"{len(self.unverified)} unverified (not shown), "
            f"{len(self.rejected)} ruled out"
        )


@dataclass
class Watcher:
    """Layer 5's machinery, built once per run and reused across candidates."""

    frames: FrameReader
    reader: Reader
    limit: int = MAX_FRAMES
    # The readers that run beside `reader`, one engine each. Built with the
    # watcher rather than with each candidate because starting an engine is
    # a fifth of a second and there are a hundred-odd candidates in a scan.
    spares: tuple[Reader, ...] = ()

    @property
    def ready(self) -> bool:
        return self.reader.available


def build_watcher(cache_dir, *, limit: int = MAX_FRAMES) -> tuple["Watcher | None", str]:
    """A watcher, or None and the reason there isn't one.

    Layer 5 leans on two external programs and an optional OCR package. Any of
    them can be absent on a given machine, and that is not an error: every
    other layer still works, so we say what is missing and carry on.
    """
    missing = missing_tools()
    if missing:
        return None, f"{' and '.join(missing)} not on PATH"
    # How wide this machine can read, and how much of it each reader gets.
    # On a host that grants one core this is (1, 1) and no spare is built, so
    # the deployed box carries none of the cost of the laptop's concurrency.
    wide, threads = cpu.readers()
    watcher = Watcher(
        FrameReader(cache_dir), Reader(threads=threads), limit=limit,
        spares=tuple(Reader(threads=threads) for _ in range(wide - 1)),
    )
    if not watcher.ready:
        return None, "no OCR engine (pip install 'clipsvalorant[vision]')"
    return watcher, ""


def build_watchers(cache_dir, count: int,
                   *, limit: int = MAX_FRAMES) -> tuple[list["Watcher"], str]:
    """`count` watchers sharing this machine's reader width between them.

    One OCR engine must never be read from by two threads at once, so matches
    that run together cannot share a watcher. They divide one instead: the
    width `cpu.readers` chose is split between them and the threads given to
    each engine are left alone, so a scan asks onnxruntime for the same total
    whether it overlaps matches or not. That invariant is the whole safety of
    this - over-asking is the one mistake in this codebase with a measured
    price on it, 2.03s a frame against 19.39s.

    The `FrameReader` is deliberately *not* divided. It is the on-disk frame
    cache and the resolved-playlist memory, and both are worth more shared
    than owned: the vodder warms playlists into it a match ahead, and a
    second watcher with its own would re-resolve every one of them.
    """
    missing = missing_tools()
    if missing:
        return [], f"{' and '.join(missing)} not on PATH"
    wide, threads = cpu.readers()
    count = max(1, min(count, wide))
    frames = FrameReader(cache_dir)
    out: list[Watcher] = []
    for i in range(count):
        # The remainder goes to the earliest watchers rather than being
        # dropped, so three engines across two matches is 2 and 1.
        mine = wide // count + (1 if i < wide % count else 0)
        watcher = Watcher(
            frames, Reader(threads=threads), limit=limit,
            spares=tuple(Reader(threads=threads) for _ in range(mine - 1)),
        )
        if not watcher.ready:
            return [], "no OCR engine (pip install 'clipsvalorant[vision]')"
        out.append(watcher)
    return out, ""


def _merge_report(into: "ResolveReport", other: "ResolveReport") -> None:
    """Fold a match's own report into the scan's.

    Each overlapped match counts into a report of its own rather than into
    the shared one, because `report.x += 1` is a load and a store with a
    thread switch available between them, and this program's whole method of
    argument is counting. Merging under the caller's lock is what keeps the
    totals exact once matches run together.
    """
    for name in other.__dataclass_fields__:
        mine, theirs = getattr(into, name), getattr(other, name)
        if isinstance(mine, bool) or not isinstance(mine, (int, list)):
            continue
        if isinstance(mine, list):
            mine.extend(theirs)
        else:
            setattr(into, name, mine + theirs)


def vod_link(vod_id: str, offset_s: int) -> str:
    """A VOD deep link. Twitch wants h/m/s, and negative offsets are meaningless."""
    offset_s = max(offset_s, 0)
    hours, rest = divmod(offset_s, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"https://www.twitch.tv/videos/{vod_id}?t={hours:02d}h{minutes:02d}m{seconds:02d}s"


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _known_aliases(conn: sqlite3.Connection, name: str, tag: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT a.channel_id, a.source, a.confidence, c.login, c.display_name
        FROM shared.alias a LEFT JOIN shared.twitch_channel c ON c.id = a.channel_id
        WHERE a.riot_name = ? COLLATE NOCASE AND a.riot_tag = ? COLLATE NOCASE
        """,
        (name, tag),
    ).fetchall()


def _remember_channel(conn: sqlite3.Connection, row: dict) -> None:
    now = db.utcnow()
    # Only a row that actually brought a bio may stamp when the bio was read.
    # A sighting from a clip or a search carries none, and letting it move the
    # stamp would make a bio read a fortnight ago look freshly checked.
    read_at = now if row.get("description") is not None else None
    conn.execute(
        """
        INSERT INTO shared.twitch_channel (id, login, display_name, description,
                                    description_fetched_at,
                                    profile_image_url, first_seen, last_seen)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            login = excluded.login,
            display_name = excluded.display_name,
            description = COALESCE(excluded.description, twitch_channel.description),
            description_fetched_at = COALESCE(excluded.description_fetched_at,
                                              twitch_channel.description_fetched_at),
            profile_image_url = COALESCE(excluded.profile_image_url,
                                         twitch_channel.profile_image_url),
            last_seen = excluded.last_seen
        """,
        (
            row["id"],
            row.get("broadcaster_login") or row.get("login") or "",
            row.get("display_name"),
            row.get("description"),
            read_at,
            # Only /helix/users carries this; a search hit does not, which is
            # why it is coalesced rather than overwritten.
            row.get("profile_image_url") or row.get("thumbnail_url"),
            now,
            now,
        ),
    )


# How long a bio already on disk is trusted before it is read again. A stored
# bio can only cost us a link if the streamer added their Riot ID to it since we
# last looked, and fourteen days is Twitch's own VOD retention for a channel
# without a subscription - so a bio older than this could only ever have
# mattered to a match whose broadcast is already gone.
BIO_TTL_S = 14 * 24 * 3600


def _fresh_bios(conn: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    """The bios already on disk that are young enough to use.

    A row with no `description` has never been through /helix/users: every
    other way a channel gets remembered leaves the bio NULL, so such a row is
    absent here and will be fetched. Where `description_fetched_at` is NULL --
    every row written before that column existed -- `first_seen` stands in. It
    is the earliest the bio can possibly have been read, so an unknown age
    reads as the oldest plausible one and the bio is fetched again rather than
    trusted on the strength of a guess.
    """
    out: dict[str, str] = {}
    if not ids:
        return out
    cutoff = int(datetime.now(timezone.utc).timestamp()) - BIO_TTL_S
    # SQLite takes 999 bound parameters in a statement by default, and a clip
    # pool can carry more channels than that.
    for start_i in range(0, len(ids), 400):
        chunk = ids[start_i:start_i + 400]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT id, description, "
            "       COALESCE(description_fetched_at, first_seen) AS read_at "
            f"FROM shared.twitch_channel WHERE description IS NOT NULL AND id IN ({marks})",
            chunk,
        ):
            read_at = db.to_epoch(row["read_at"])
            if read_at is not None and read_at >= cutoff:
                out[row["id"]] = row["description"]
    return out


def _remember_vod(conn: sqlite3.Connection, vod: Vod) -> None:
    conn.execute(
        """
        INSERT INTO shared.twitch_vod (id, channel_id, stream_id, title, created_at,
                                created_epoch, duration_s, end_epoch, url, fetched_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            duration_s = excluded.duration_s, end_epoch = excluded.end_epoch,
            title = excluded.title, fetched_at = excluded.fetched_at
        """,
        (
            vod.id, vod.channel_id, vod.stream_id, vod.title, vod.created_at,
            vod.created_epoch, vod.duration_s, vod.end_epoch, vod.url, db.utcnow(),
        ),
    )


def _remember_alias(
    conn: sqlite3.Connection, player: Player, channel_id: str, source: str, confidence: float
) -> None:
    """Only ever called for a confirmed tie. An alias is permanent, so a wrong one
    is worse than none: Layer 2 returns it first and skips every later check."""
    conn.execute(
        """
        INSERT INTO shared.alias (riot_name, riot_tag, channel_id, source, confidence, confirmed_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(riot_name, riot_tag, channel_id) DO UPDATE SET
            source = excluded.source,
            confidence = MAX(alias.confidence, excluded.confidence),
            confirmed_at = excluded.confirmed_at
        """,
        (player.name, player.tag, channel_id, source, confidence, db.utcnow()),
    )


# Aliases that were never settled by looking at a broadcast. Each of these is a
# resemblance that something circumstantial agreed with, and the schema's own
# warning applies to them most: Layer 2 hands them back first and skips every
# later check, so a wrong one is quoted back as corroboration forever. There
# was exactly one way out of that, and it was to delete the row.
_UNWATCHED_SOURCES = frozenset(
    {"name_match", "name_prefix", "clip_window", "title_regex"}
)


def _forget_alias(
    conn: sqlite3.Connection, player: Player, channel_id: str
) -> bool:
    """Drop an alias that no longer has a confirmation holding it up.

    Called from two places, for the same reason. `settle` calls it when Layer
    5 read that channel's VOD, found Valorant on screen and found none of this
    lobby in it -- the measurement that caught NeoN#Rage -> twitch.tv/NeonQuin
    after the clip test had written it down as certain. `restate_verdicts`
    calls it when a stored confirmation does not survive being re-read under
    the current rules.

    An alias is an assertion that two names are the same person, and Layer 2
    returns it first and skips every later check, so it may only rest on
    something that proved it. A content-confirmed alias is left alone:
    `vod_ocr` and `manual` were settled by somebody looking, and one match
    whose frames went wrong is not enough to undo that.
    """
    row = conn.execute(
        "SELECT source FROM shared.alias WHERE riot_name = ? COLLATE NOCASE "
        "AND riot_tag = ? COLLATE NOCASE AND channel_id = ?",
        (player.name, player.tag, channel_id),
    ).fetchone()
    if row is None or row["source"] not in _UNWATCHED_SOURCES:
        return False
    conn.execute(
        "DELETE FROM shared.alias WHERE riot_name = ? COLLATE NOCASE "
        "AND riot_tag = ? COLLATE NOCASE AND channel_id = ?",
        (player.name, player.tag, channel_id),
    )
    return True


def _remember_encounter(
    conn: sqlite3.Connection, match_id: str, cand: Candidate, same_team: bool
) -> None:
    """Write the verdict down, unless doing so would destroy a better one.

    A confirmation is a thing that was seen. The broadcast it was seen in is
    not: Twitch deletes past broadcasts after 7 to 14 days, and from then on
    every re-examination of that match reaches "no VOD holds enough of it" and
    calls the channel rejected. That is not a finding about the streamer, it
    is a finding about Twitch's retention, and letting it overwrite the row
    silently deletes work that can never be redone - the VOD is gone, so no
    later run can confirm it again.

    Reported on the author's account: twitch.tv/cocapuppy, confirmed off ten of
    ten lobby names on the first frame, was gone from the page after a later
    scan. Only
    the row had changed; the find itself was still true.
    """
    if _confirmation_would_be_lost(conn, match_id, cand):
        log.info(
            "keeping the stored confirmation of %s#%s -> twitch.tv/%s: this run "
            "found no surviving broadcast, which is Twitch's retention and not "
            "evidence about the match",
            cand.player.name, cand.player.tag, cand.channel_login,
        )
        return
    # The same stamp in both columns on a first find, and only `checked_at`
    # moves afterwards: "when we settled this" and "when we first saw it" are
    # different questions and a card wants to answer both.
    now = db.utcnow()
    conn.execute(
        """
        INSERT INTO encounter (match_id, puuid, riot_id, channel_id, channel_login,
                               vod_id, their_team, same_team, confidence, verified_how,
                               verdict, evidence, found_at, checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(match_id, puuid, channel_id) DO UPDATE SET
            vod_id = excluded.vod_id, confidence = excluded.confidence,
            verified_how = excluded.verified_how, verdict = excluded.verdict,
            evidence = excluded.evidence, checked_at = excluded.checked_at
        """,
        (
            match_id, cand.player.puuid, f"{cand.player.name}#{cand.player.tag}",
            cand.channel_id, cand.channel_login, cand.vod.id if cand.vod else None,
            cand.player.team, int(same_team), cand.confidence, cand.source,
            cand.verdict, json.dumps(cand.evidence.__dict__), now, now,
        ),
    )


def _confirmation_would_be_lost(
    conn: sqlite3.Connection, match_id: str, cand: Candidate
) -> bool:
    """Is this row about to trade a confirmation for "the VOD has expired"?

    Narrow on purpose. A rejection that rests on anything we actually learned
    - a different game in the frames, somebody else's Riot ID in the bio - is
    a real change of mind and must be written down. This covers only the one
    case that is guaranteed to happen to every match eventually and says
    nothing at all: no broadcast of it survives to be looked at.
    """
    if cand.verdict != "rejected" or cand.evidence.vod_overlap_s > 0:
        return False
    row = conn.execute(
        "SELECT verdict FROM encounter WHERE match_id = ? AND puuid = ? "
        "AND channel_id = ?",
        (match_id, cand.player.puuid, cand.channel_id),
    ).fetchone()
    return row is not None and row["verdict"] in ("confirmed", "likely")


def match_window(match: Match) -> tuple[int, int]:
    """When the match started and ended, as epoch seconds.

    One copy, because three threads work this out: the loop, the lookup
    warmer and the playlist warmer, and the last two decide which broadcast
    to resolve from it. A version of this that disagreed by a minute would
    pick a different VOD and nothing would report it.

    `started_at` is the queue pop rather than the first round - see
    `calibrate.py` for the 76 to 210 seconds between them - which does not
    matter here, because every caller is asking which broadcasts overlap the
    match at all.
    """
    started = match.metadata.started_at
    start = int((started.replace(tzinfo=timezone.utc)
                 if started.tzinfo is None else started).timestamp())
    return start, start + (match.metadata.game_length_in_ms or 0) // 1000


def _warm_next(lookups: "Lookups", row, my_name: str,
               my_tag: str) -> "set[str] | None":
    """Run one match's Twitch lookups early, on a thread of its own.

    Everything here is a hint and nothing waits on it. It searches for every
    lobby-mate rather than only the ones with no alias, because reading the
    alias table would mean a database connection and the saving is nil -
    nine aliases exist across all fourteen databases on this machine.
    """
    try:
        match = Match.model_validate(json.loads(row["raw_json"]))
        me = match.find_me(my_name, my_tag)
        if me is None:
            return
        start, end = match_window(match)
        names = [p.name for p in match.players if p.puuid != me.puuid]
        if names:
            return lookups.warm(names, start, end)
    except Exception as exc:  # a hint must never fail a scan
        log.debug("Could not warm the next match: %s", exc)
    return None


def _warm_clips(lookups: "Lookups", row, game_id: str | None) -> None:
    """Buy the next match's clip pool while this match's frames are read.

    Deliberately not part of `_warm_next`, which is the future the main
    thread waits on. A light match - one where nobody had a broadcast - is
    already paced by that wait rather than by any work of its own: 84 of them
    cost 0.74s each on `artifact#natty`, against 38 broadcast listings the
    warmer had bought eight wide. Putting another second of `/helix/clips` in
    front of that would have made the cheap case slower to make the expensive
    case faster, which is not a trade this budget allows.

    So it goes on an executor nothing ever waits on, and it depends on
    nothing: a clip window is `game_id` and two timestamps, all of which the
    row already carries. If it lands, the match finds the pool in hand; if it
    does not, the match buys it exactly as it did before.
    """
    if not game_id:
        return
    try:
        match = Match.model_validate(json.loads(row["raw_json"]))
        start, end = match_window(match)
        lookups.clips(game_id, start, end, ahead=True)
    except Exception as exc:  # a hint must never fail a scan
        log.debug("Could not warm the next match's clips: %s", exc)


def covering_vod(vods: list[Vod], start: int, end: int) -> Vod | None:
    """The broadcast holding most of the match, or None if none holds any.

    Factored out for the same reason `channels_worth_listing` below was: the
    thread that resolves playlists a match ahead has to choose the same
    broadcast this does, and two copies of a rule like this drift in silence.
    A drifted copy would resolve the playlist for a VOD nobody opens while
    the one that is opened pays the full 2.4s, and the scan would simply be
    slower with nothing anywhere to say why.
    """
    best = max(vods, key=lambda v: v.overlap_s(start, end), default=None)
    if best is None or best.overlap_s(start, end) == 0:
        return None
    return best


def _warm_vods(lookups: "Lookups", watcher, row, my_name: str, my_tag: str,
               after: "Future | None") -> None:
    """Resolve the next match's playlists while this match's frames are read.

    The two costs a scan alternates between share nothing: opening a
    broadcast is a subprocess waiting on Twitch, reading a frame is OCR on
    the CPU. `_warm_next` already moved the Twitch lookups into the frames;
    this moves the one call that sat between them, which was the last thing
    on the critical path that was pure waiting.

    It runs on an executor nothing ever waits on, so every outcome here is
    allowed to be slow, wrong or absent: `playlist` is what the match itself
    calls, and it answers from this cache only if the answer happens to be
    there. The in-flight guard in `FrameReader.playlist` is what stops the
    two threads resolving the same VOD twice when the same streamer turns up
    in consecutive matches, which is the usual shape of a confirmed one.

    Aliases are not covered, deliberately: `_warm_next` does not read the
    alias table because that would need a database connection on this
    thread. An alias is almost always an exact name match, which the search
    returns anyway, and nine of them exist across every database here.
    """
    if watcher is None:
        return
    try:
        if after is not None:
            try:
                channels = after.result(timeout=WARM_VOD_WAIT_S)
            except (Exception, CancelledError):
                # CancelledError derives from BaseException, not Exception,
                # so `except Exception` lets it past - and a scan shutting
                # down cancels exactly these futures while this thread is
                # sitting on one, which makes it the common path rather than
                # the exotic one.
                return
        else:
            channels = None
        if not channels:
            return
        match = Match.model_validate(json.loads(row["raw_json"]))
        me = match.find_me(my_name, my_tag)
        if me is None:
            return
        start, end = match_window(match)
        wanted: list[str] = []
        for vods in lookups.listings_for(channels).values():
            best = covering_vod(vods, start, end)
            if best is not None and best.id not in wanted:
                wanted.append(best.id)
                if len(wanted) >= MAX_WARM_VODS:
                    break
        if wanted:
            watcher.frames.prefetch_playlists(wanted, workers=WARM_VOD_WORKERS)
    except Exception as exc:  # a hint must never fail a scan
        log.debug("Could not warm the next match's broadcasts: %s", exc)


def candidate_hits(
    name: str, hits: list[dict], *, live: "set[str] | None" = None,
) -> list[tuple[dict, bool, bool]]:
    """Which search hits become candidates, each with (exact, prefix).

    One copy of the rule, in one place, because three things apply it: the
    match, the prefetcher a match ahead, and the playlist warmer behind that.
    A drifting copy is invisible - the prefetcher would warm the wrong
    listings and the scan would simply be slower with nothing to say why -
    and `resolve_match` used to carry its own inline duplicate of exactly
    this loop.

    `live` is the set of channels the roster saw broadcasting Valorant while
    this match was being played, and it changes the whole shape of the
    question. Without it the only thing separating a near-miss worth a
    broadcast listing from one that is not is the name itself, so the floor
    has to be high and the count has to be capped - and OPEN.md section 5
    measures what that costs: three of fourteen confirmations unreachable at
    a floor of six, three more sitting outside a cap of six. With it, a
    prefix candidate is worth listing exactly when the channel was in fact
    streaming Valorant at the time, which is a better question than either
    constant was approximating, and cheaper: every other near-miss costs
    nothing because it is never asked about.
    """
    target = normalise(name)
    floor = MIN_PREFIX_LEN_LIVE if live is not None else MIN_PREFIX_LEN
    out: list[tuple[dict, bool, bool]] = []
    near = 0
    for hit in hits:
        login = hit.get("broadcaster_login", "")
        display = hit.get("display_name", "")
        exact = normalise(login) == target or normalise(display) == target
        prefix = not exact and len(target) >= floor and (
            _prefix_related(name, login, min_len=floor)
            or _prefix_related(name, display, min_len=floor)
        )
        if not (exact or prefix):
            continue
        if prefix:
            if live is not None:
                # The roster answers it, so the cap has nothing left to do.
                if hit.get("id") not in live:
                    continue
            elif near >= MAX_PREFIX_CANDIDATES:
                continue
            near += 1
        if hit.get("id"):
            out.append((hit, exact, prefix))
    return out


def channels_worth_listing(name: str, hits: list[dict], *,
                           live: "set[str] | None" = None) -> list[str]:
    """Which channels a name search makes candidates of, as ids."""
    return [hit["id"] for hit, _exact, _prefix in
            candidate_hits(name, hits, live=live)]


def _prefix_related(a: str, b: str, *, min_len: int = 3) -> bool:
    """Is one normalised name a prefix of the other? 'vae' <-> 'vaerie'.

    Far weaker than an exact match, so it only ever *associates* a channel that
    independently proved it was live and being clipped on Valorant in the window.
    """
    a, b = normalise(a), normalise(b)
    if len(a) < min_len or len(b) < min_len:
        return False
    return a.startswith(b) or b.startswith(a)


# Clock skew between this machine and Twitch's, and nothing to do with
# streaming. It costs a handful of channels being asked about again and removes
# the one way the comparison in `_no_archive_before` could be wrong.
LISTING_SKEW_S = 60

# How many broadcasts one listing asks for, and therefore the count at which
# a listing has to be read as truncated rather than as complete. `videos` is
# called with it everywhere; it is named here because `_remember_listing`
# cannot tell "this channel has no older broadcasts" from "the page ran out"
# without it.
LISTING_CEILING = 100


def _no_archive_before(conn: sqlite3.Connection, ids: list[str],
                       match_end: int) -> set[str]:
    """Channels already known to have had no archive by the time this match ended.

    A VOD comes into being with the broadcast it records and is never added
    retroactively, so an empty listing is not a snapshot that goes stale - it
    is a permanent answer about every match that had already finished when we
    asked. If a channel had no archive at that moment, nothing covering an
    earlier match can appear afterwards, and a broadcast beginning later cannot
    reach back over a match that is already over. Deletion runs the same way,
    so a no never becomes a yes.

    That is why this is keyed on when we asked rather than on an expiry, and
    why it is sound in a way a timed cache would not be: the comparison is
    against the match, not against the clock. A channel asked about before the
    match ended is simply absent here and gets asked again.
    """
    if not ids or match_end <= 0:
        return set()
    cutoff = match_end + LISTING_SKEW_S
    out: set[str] = set()
    # SQLite binds 999 parameters by default and a lobby can exceed that.
    for start_i in range(0, len(ids), 400):
        chunk = ids[start_i:start_i + 400]
        marks = ",".join("?" * len(chunk))
        out.update(r["channel_id"] for r in conn.execute(
            f"SELECT channel_id FROM shared.twitch_no_archive "
            f"WHERE asked_at_epoch >= ? AND channel_id IN ({marks})",
            (cutoff, *chunk),
        ))
    return out


def _remember_listing(conn: sqlite3.Connection, channel_id: str,
                      vods: list[Vod], *, ceiling: int = LISTING_CEILING) -> None:
    """Write down a whole broadcast listing, and when it was read.

    `twitch_no_archive` applies the retroactivity argument to the absence of
    an archive and stops there, so the listings themselves were written to
    `twitch_vod` and never read back: nothing recorded *when* they were taken,
    and without that a stored listing cannot be told from a stale one.

    The argument is the same one and it covers the whole answer. A VOD is
    never added to a broadcast that is already over, so a listing read at T
    is complete about every match that had ended before T - not merely
    complete about whether there were any.

    Rows for broadcasts this listing no longer mentions are dropped, because
    otherwise a deleted VOD would live in the index forever and be chosen as
    covering a match it can no longer be read from - Twitch removes
    broadcasts at fourteen days for an unsubscribed channel, so that is the
    common case and not the odd one.

    How far back the deletion reaches is the part to get right. A listing
    that came back short of `ceiling` reached the end of the channel's
    archive, so anything it does not mention is genuinely gone. A listing
    that filled the ceiling stopped because the page ran out, and the
    broadcasts below its oldest entry are absent for that reason rather than
    because they were deleted - reading that as an absence would quietly
    throw away exactly the rows a long window needs.
    """
    now = int(time.time())
    conn.execute(
        "INSERT INTO shared.twitch_listing (channel_id, listed_at_epoch, vod_count) "
        "VALUES (?,?,?) ON CONFLICT(channel_id) DO UPDATE SET "
        "listed_at_epoch = excluded.listed_at_epoch, vod_count = excluded.vod_count",
        (channel_id, now, len(vods)),
    )
    if vods:
        keep = {v.id for v in vods}
        marks = ",".join("?" * len(keep))
        sql = (f"DELETE FROM shared.twitch_vod WHERE channel_id = ? "
               f"AND id NOT IN ({marks})")
        args: list[object] = [channel_id, *keep]
        if len(vods) >= ceiling:
            sql += " AND created_epoch >= ?"
            args.append(min(v.created_epoch for v in vods))
        conn.execute(sql, args)
        for vod in vods:
            _remember_vod(conn, vod)
    else:
        conn.execute("DELETE FROM shared.twitch_vod WHERE channel_id = ?",
                     (channel_id,))


def _stored_listings(conn: sqlite3.Connection, ids: list[str],
                     match_end: int) -> dict[str, list[Vod]]:
    """The listings already on disk that are complete answers about this match.

    Same comparison as `_no_archive_before` and for the same reason: a
    listing read after the match ended cannot be missing a broadcast that
    covered it, because a VOD comes into being with its broadcast. A listing
    read *before* the match ended is simply absent from this and gets asked
    for again.

    This is the lever the whole five-minute budget turns on. Broadcast
    listings were 3,243 of a hundred-match scan's 4,336 Twitch requests
    (OPEN.md section 4) and there is no batch form of the question, so the
    only way to stop paying for them is to have already paid once.
    """
    if not ids or match_end <= 0:
        return {}
    cutoff = match_end + LISTING_SKEW_S
    answered: dict[str, list[Vod]] = {}
    for start_i in range(0, len(ids), 400):
        chunk = ids[start_i:start_i + 400]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT channel_id FROM shared.twitch_listing "
            f"WHERE listed_at_epoch >= ? AND channel_id IN ({marks})",
            (cutoff, *chunk),
        ):
            answered[row["channel_id"]] = []
    if not answered:
        return {}
    known = sorted(answered)
    for start_i in range(0, len(known), 400):
        chunk = known[start_i:start_i + 400]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT id, channel_id, stream_id, title, created_at, created_epoch, "
            f"duration_s, url FROM shared.twitch_vod WHERE channel_id IN ({marks})",
            chunk,
        ):
            answered[row["channel_id"]].append(Vod(
                id=row["id"], channel_id=row["channel_id"],
                stream_id=row["stream_id"], title=row["title"] or "",
                created_at=row["created_at"], created_epoch=row["created_epoch"],
                duration_s=row["duration_s"],
                url=row["url"] or f"https://www.twitch.tv/videos/{row['id']}",
            ))
    return answered


def _remember_archive_state(conn: sqlite3.Connection, channel_id: str,
                            had_any: bool) -> None:
    """Write down that a channel had no archive, or that it has one after all.

    The row is removed the moment a listing comes back with anything in it, so
    a negative can never outlive the broadcast that disproves it.
    """
    if had_any:
        conn.execute("DELETE FROM shared.twitch_no_archive WHERE channel_id = ?",
                     (channel_id,))
        return
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO shared.twitch_no_archive (channel_id, asked_at_epoch, asked_at) "
        "VALUES (?,?,?) ON CONFLICT(channel_id) DO UPDATE SET "
        "asked_at_epoch = excluded.asked_at_epoch, asked_at = excluded.asked_at",
        (channel_id, int(now.timestamp()), now.isoformat(timespec="seconds")),
    )


def _prefetch_videos(
    client: TwitchClient, channel_ids: set[str], report: ResolveReport,
    conn: sqlite3.Connection | None = None, match_end: int = 0,
) -> dict[str, list[Vod] | str]:
    """Each channel's broadcast listing, fetched all at once.

    Maps channel id to its VODs, or to the reason it could not be fetched -
    which is kept rather than dropped, because "we could not look" and "there
    was nothing there" are the two answers this program most needs to tell
    apart.

    `conn` and `match_end` let the channels we already know have no archive be
    answered without a request. Without them every channel is fetched, which is
    what this did before and what the audit path still wants.
    """
    out: dict[str, list[Vod] | str] = {}
    ids = sorted(channel_ids)
    if not ids:
        return out
    if conn is not None:
        # The whole listing first, then the older note that only recorded
        # emptiness. Both rest on the same argument and the first subsumes
        # the second; the second stays because every database on disk was
        # written before the first existed.
        stored = _stored_listings(conn, ids, match_end)
        out.update(stored)
        report.listings_stored += len(stored)
        rest = [cid for cid in ids if cid not in stored]
        known = _no_archive_before(conn, rest, match_end)
    else:
        known = set()
    for cid in known:
        out[cid] = []
    report.listings_known += len(known)
    ask = [cid for cid in ids if cid not in out]
    if not ask:
        return out
    with ThreadPoolExecutor(max_workers=min(LOOKUP_WORKERS, len(ask))) as pool:
        jobs = {pool.submit(client.videos, cid, limit=100): cid for cid in ask}
        for job, cid in jobs.items():
            try:
                out[cid] = job.result()
            except Exception as exc:
                out[cid] = str(exc)
                report.listings_failed += 1
                log.warning("could not list broadcasts for channel %s: %s",
                            cid, exc)
    report.listings_read += len(ask)
    if conn is not None:
        for cid in ask:
            got = out.get(cid)
            # A failed fetch is not an answer about the channel, so it writes
            # nothing: "we could not look" must never be stored as "there was
            # nothing there".
            if isinstance(got, list):
                _remember_archive_state(conn, cid, bool(got))
                # Written here, once per channel, rather than once per
                # candidate holding it. The same listing used to be walked
                # again for every player it was a candidate for.
                _remember_listing(conn, cid, got)
    return out


class Lookups:
    """One scan's memory of what Twitch has already been asked.

    A scan asks the same questions over and over. The same lobby-mate turns
    up in several matches, and a name search returns the same established
    streamer in most of them, so the same channel is asked for its broadcast
    listing again and again. Measured on a cold fourteen-day scan of
    the author's account on 2026-11-22: 1,191 listing calls covering 920
    distinct channels, one channel listed 29 separate times, and 333 name
    searches
    covering 225 distinct names.

    None of those answers can change during one scan, and two of them cannot
    change in a way that matters at all. A broadcast listing taken now is a
    complete answer about every match that had already finished when it was
    taken, because a VOD comes into being with the broadcast it records and
    is never added retroactively - the same argument `_no_archive_before`
    rests on, applied to the whole listing rather than only to its absence.

    So each question is asked once and the answer is held for the scan. The
    verdicts are unchanged by construction: this hands back exactly what the
    call would have returned.
    """

    __slots__ = ("client", "_searches", "_listings", "_bios", "_lock",
                 "report", "_unwritten", "db_path", "game_id",
                 "_listing_now", "_searching",
                 "_clips", "_clipping")

    def __init__(self, client: TwitchClient, report: ResolveReport,
                 db_path=None, game_id: str | None = None) -> None:
        self.client = client
        self.report = report
        # So that the thread warming the next match asks the roster the same
        # question the match will. `channels_worth_listing`'s docstring says
        # why a drifting copy of this rule is invisible rather than loud.
        self.game_id = game_id
        # Where the prefetch thread opens its own read-only connection. A
        # SQLite connection belongs to the thread that made it, and every
        # write here stays on the main one, so this is only ever read from.
        self.db_path = db_path
        self._searches: dict[str, list[dict] | str] = {}
        self._listings: dict[str, list[Vod] | str] = {}
        self._bios: dict[str, str] = {}
        # Listings fetched but not yet written down. The prefetch thread may
        # not touch the database, so what it learns is persisted by the main
        # thread the moment it asks for the same channels.
        self._unwritten: set[str] = set()
        # Clip pools by match window, and the windows a thread is fetching
        # right now. A condition rather than a plain lock because the warmer
        # and the main thread want the same window whenever the warmer has
        # not finished in time, and two `/helix/clips` walks for one answer
        # is five requests spent to learn what is already on its way.
        self._clips: dict[tuple[str, int, int], list[dict]] = {}
        self._clipping: set[tuple[str, int, int]] = set()
        # Channels whose listing is in flight right now, and names whose
        # search is, so a second match waits for that answer instead of
        # buying it again.
        self._listing_now: set[str] = set()
        self._searching: set[str] = set()
        self._lock = threading.Condition()

    # ---- Layer 1 -------------------------------------------------------

    def search(self, names: list[str]) -> dict[str, list[dict] | str]:
        """Twitch's channel search for each of these names, asked once each.

        Keyed on the name as Twitch sees it, so two players whose names
        differ only in case or punctuation are one question.

        Claimed while in flight, exactly as `listings` is and for the same
        reason. With two matches running there are four threads asking -
        two main paths and two warmers - and a name that is neither
        answered nor claimed between the look and the answer is a search
        bought twice. This waits for the other thread rather than skipping,
        because a name with no search reads as a player with no candidates
        and is ruled out without a word.
        """
        keys: dict[str, str] = {}
        for name in names:
            key = normalise(name)
            if key:
                keys.setdefault(key, name)
        tried: set[str] = set()
        while True:
            with self._lock:
                need = {k for k in keys if k not in self._searches}
                fresh = {k for k in need
                         if k not in self._searching and k not in tried}
                if fresh:
                    self._searching |= fresh
                    tried |= fresh
                # Only what is still missing, for the reason `listings`
                # gives at the same line.
                waiting = not fresh and any(
                    k in self._searching for k in need)
            if fresh:
                ask = [keys[k] for k in sorted(fresh)]
                got: dict[str, list[dict] | str] = {}
                try:
                    with ThreadPoolExecutor(
                        max_workers=min(LOOKUP_WORKERS, len(ask))
                    ) as pool:
                        jobs = {pool.submit(self.client.search_channels, n,
                                            limit=40): n for n in ask}
                        for job, name in jobs.items():
                            try:
                                got[normalise(name)] = job.result()
                            except Exception as exc:
                                got[normalise(name)] = str(exc)
                finally:
                    with self._lock:
                        self._searches.update(got)
                        self._searching -= fresh
                        self._lock.notify_all()
                self.report.searches_read += len(ask)
                continue
            if not waiting:
                break
            with self._lock:
                if any(k in self._searching for k in keys
                       if k not in self._searches):
                    self._lock.wait(timeout=LISTING_WAIT_S)
        out: dict[str, list[dict] | str] = {}
        with self._lock:
            for name in names:
                got_one = self._searches.get(normalise(name))
                if got_one is not None:
                    out[name] = got_one
        self.report.searches_known += len(names) - len(tried)
        return out

    # ---- the broadcast listing ------------------------------------------

    def listings(
        self, channel_ids: set[str], conn: sqlite3.Connection, match_end: int
    ) -> dict[str, list[Vod] | str]:
        """Each channel's broadcasts, asked once per scan rather than per match.

        "Once per scan" has to survive two matches running at once. Asked by
        one thread, this could only ever find a listing already in hand or
        not; asked by two, both can look before either stores, and the same
        channel is then bought twice - a straight addition to the request
        count, which is the budget this program is actually up against. So a
        channel being fetched is remembered while it is in flight and the
        second thread waits for the first, the same way `clips` does.
        """
        want = set(channel_ids)
        # Channels this call has already been to Twitch for. Without it, a
        # fetch that raises outright would release its claim, find the same
        # channels unclaimed on the next turn of the loop, and try them
        # again forever.
        tried: set[str] = set()
        while True:
            with self._lock:
                need = {cid for cid in want if cid not in self._listings}
                fresh = {cid for cid in need
                         if cid not in self._listing_now
                         and cid not in tried}
                if fresh:
                    self._listing_now |= fresh
                    tried |= fresh
                # Only what is still missing. A channel both answered and
                # claimed is a state the claim holder never leaves - it
                # stores and releases in the same breath - but one leaked
                # claim makes it, and waiting then waits for a notify that
                # has already been sent. Leaked on purpose, the caller sat
                # in `wait` with the answer in the dict beside it.
                waiting = not fresh and any(
                    cid in self._listing_now for cid in need)
            if fresh:
                got: dict = {}
                try:
                    got = _prefetch_videos(self.client, fresh, self.report,
                                           conn, match_end)
                finally:
                    with self._lock:
                        # Stored and released in the same breath. Released
                        # first, a waiter could wake to find the channel
                        # neither in hand nor in flight and buy it again,
                        # which is the whole point of the set.
                        self._listings.update(got)
                        self._listing_now -= fresh
                        self._lock.notify_all()
                continue
            if not waiting:
                break
            # Somebody else is still buying the rest of what we need, and
            # we have to have it: a channel missing from this answer reads
            # to the caller as a channel with no broadcast, and a candidate
            # with no broadcast is ruled out without a word.
            #
            # Let go of the database first. The fetch above left an
            # uncommitted write on this connection, SQLite allows one
            # writer, and the thread we are about to wait for has to be
            # able to write before it can answer. Waiting on a lock while
            # holding one is how two workers stop each other dead - this
            # deadlocked for the full ten-second busy timeout before the
            # commit was moved here.
            conn.commit()
            with self._lock:
                if any(cid in self._listing_now for cid in want
                       if cid not in self._listings):
                    self._lock.wait(timeout=LISTING_WAIT_S)
        # Counted at the end and from what was bought, not at the start
        # and from what was in hand. A channel this call waited for another
        # thread to buy was in neither, and reporting it as a listing
        # bought here would say the overlap cost requests it did not spend.
        self.report.listings_reused += len(want - tried)
        self.write_down(conn)
        with self._lock:
            return {cid: self._listings[cid] for cid in channel_ids
                    if cid in self._listings}

    def write_down(self, conn: sqlite3.Connection) -> None:
        """Persist whatever the prefetch thread learned but could not store."""
        with self._lock:
            owed = list(self._unwritten)
            self._unwritten.clear()
            got = {cid: self._listings.get(cid) for cid in owed}
        for cid, vods in got.items():
            # A failed fetch is not an answer about the channel, so it writes
            # nothing - the same rule `_prefetch_videos` keeps.
            if not isinstance(vods, list):
                continue
            _remember_archive_state(conn, cid, bool(vods))
            _remember_listing(conn, cid, vods)

    def warm(self, names: list[str], match_start: int,
             match_end: int) -> set[str]:
        """Fetch the next match's searches and listings, off the main thread.

        Returns the channels this match makes candidates of, whether or not
        their listings had to be fetched. The playlist warmer needs exactly
        that set: picking covering VODs out of every listing the scan happens
        to hold would speculate on channels that are not candidates here at
        all - 920 of them by the end of a fortnight - and spend a subprocess
        on each.

        A scan alternates between waiting on Twitch and reading frames, and
        the two use nothing in common: one is a socket, the other is OCR on
        the CPU. Run one match ahead, the waiting disappears into the
        reading.

        Touches no database connection. It reads the no-archive notes through
        a connection of its own and leaves every write to `write_down`,
        because a SQLite connection belongs to one thread and the main one is
        in the middle of a transaction.

        Anything here is a hint. If it fetches too much, too little, or
        nothing at all, the main path still asks for exactly what it needs -
        this only decides whether the answer is already in hand.
        """
        candidates: set[str] = set()
        try:
            answers = self.search(names)
            known: set[str] = set()
            stored: dict[str, list[Vod]] = {}
            live: set[str] | None = None
            ro = None
            if self.db_path is not None:
                try:
                    ro = sqlite3.connect(
                        f"file:{Path(self.db_path).as_posix()}?mode=ro", uri=True)
                    ro.row_factory = sqlite3.Row
                    db.attach_shared(ro, Path(self.db_path), read_only=True)
                    live = roster.live_during_if_covered(
                        ro, match_start, match_end, game_id=self.game_id)
                except sqlite3.Error:
                    if ro is not None:
                        ro.close()
                    ro = None
            try:
                for name, hits in answers.items():
                    if isinstance(hits, list):
                        candidates.update(
                            channels_worth_listing(name, hits, live=live))
                with self._lock:
                    wanted = candidates - set(self._listings)
                if not wanted:
                    return candidates
                if ro is not None:
                    try:
                        stored = _stored_listings(ro, sorted(wanted), match_end)
                        known = _no_archive_before(
                            ro, sorted(wanted - set(stored)), match_end)
                    except sqlite3.Error:
                        known, stored = set(), {}
            finally:
                if ro is not None:
                    ro.close()
            if stored:
                # Already on disk and already written down, so these go into
                # the scan's memory without joining `_unwritten`: writing them
                # back would be the main thread re-saving what it read.
                with self._lock:
                    for cid, vods in stored.items():
                        self._listings.setdefault(cid, vods)
                self.report.listings_stored += len(stored)
            # Claimed before the fetch, like the main path's. `wanted` was
            # read a disk lookup ago and this is the only other place a
            # listing is bought, so without the claim the warmer and the
            # main path buy the same channel whenever they overlap - two
            # threads' worth of overlap at one match in flight, four at
            # two. Measured on `NJ SUPERSOLDIER#5193` over 40 matches: 747
            # listings bought against 658, which is the whole of the
            # request count overlapping added.
            #
            # Skipping rather than waiting, because everything here is a
            # hint: a channel somebody else is already buying will be in
            # hand by the time the match that needs it asks.
            with self._lock:
                ask = [cid for cid in sorted(wanted - known - set(stored))
                       if cid not in self._listings
                       and cid not in self._listing_now]
                self._listing_now |= set(ask)
            if not ask:
                return candidates
            got: dict[str, list[Vod] | str] = {}
            try:
                with ThreadPoolExecutor(
                    max_workers=min(LOOKUP_WORKERS, len(ask))
                ) as pool:
                    jobs = {pool.submit(self.client.videos, cid, limit=100): cid
                            for cid in ask}
                    for job, cid in jobs.items():
                        try:
                            got[cid] = job.result()
                        except Exception as exc:
                            got[cid] = str(exc)
                            self.report.listings_failed += 1
                            log.warning(
                                "could not list broadcasts for channel %s: %s",
                                cid, exc)
            finally:
                with self._lock:
                    for cid, vods in got.items():
                        if cid not in self._listings:
                            self._listings[cid] = vods
                            self._unwritten.add(cid)
                    self._listing_now -= set(ask)
                    self._lock.notify_all()
            self.report.listings_read += len(ask)
            self.report.listings_prefetched += len(ask)
        except Exception as exc:  # a hint must never fail a scan
            log.debug("Prefetch for the next match gave up: %s", exc)
        return candidates

    def listings_for(self, channel_ids: "Iterable[str]") -> dict[str, list[Vod]]:
        """The broadcast listings already in hand for these channels.

        A snapshot under the lock, and only the ones that came back as
        listings: a channel whose fetch failed is held as the error string,
        which is an answer about the fetch rather than about the channel.
        """
        with self._lock:
            return {cid: self._listings[cid] for cid in channel_ids
                    if isinstance(self._listings.get(cid), list)}

    # ---- Layer 3 --------------------------------------------------------

    def bios(self, channel_ids: list[str], conn: sqlite3.Connection) -> dict[str, str]:
        """Channel bios, a hundred at a time and never twice.

        /helix/users takes a hundred ids per request, and this used to be
        called with one. A lobby of forty candidates was forty round trips
        where it is now one, and across a scan the same channels are already
        in hand.
        """
        want = [cid for cid in dict.fromkeys(channel_ids)
                if cid and cid not in self._bios]
        if want:
            stored = _fresh_bios(conn, want)
            self._bios.update(stored)
            self.report.bios_cached += len(stored)
            fetch = [cid for cid in want if cid not in stored]
            for start in range(0, len(fetch), 100):
                chunk = fetch[start:start + 100]
                try:
                    for user in self.client.users(ids=chunk):
                        _remember_channel(conn, user)
                        self._bios[user["id"]] = user.get("description") or ""
                except Exception as exc:
                    self.report.errors.append(f"bios failed: {exc}")
                    break
                # A channel the answer left out has no bio to read, and
                # asking again later in the same scan would cost the same
                # call for the same silence.
                for cid in chunk:
                    self._bios.setdefault(cid, "")
            self.report.bios_read += len(fetch)
        return {cid: self._bios[cid] for cid in channel_ids if cid in self._bios}

    # ---- Layer 4 --------------------------------------------------------

    def clips(self, game_id: str, start: int, end: int,
              *, ahead: bool = False) -> list[dict]:
        """Every Valorant clip created during one match, asked once.

        This is the whole of Layer 4's generation step and it was the largest
        thing on the critical path. Measured on `razL#bibi`, 2026-12-02: 30.6s
        of a 69.0s resolve, five `/helix/clips` requests a match at about a
        second, on the main thread, for every match in the scan - against 1.0s
        for sixty broadcast listings, which `warm` had already bought a match
        ahead. The listings were the ones the plan called 75% of the bill.

        Nothing about fetching a clip pool needs the database, so there was no
        reason for it to sit in front of the frames rather than inside them.

        `CLIP_WINDOW_LIMIT` lives here rather than at the call site because
        the warmer and the match have to ask for the same pool: a limit in two
        places would hand back a differently-sized answer depending on which
        thread got there first, and `channels_worth_listing`'s docstring says
        why a drifting copy of a rule like that is invisible rather than loud.

        A failure is not remembered. Everywhere else here a failed fetch is
        kept, because "we could not look" and "there was nothing there" must
        never collapse into each other - but those are answers about a
        channel, and this is one question the match itself will ask again a
        moment later. Remembering the warmer's bad luck would turn a
        transient error on a thread nobody waits on into a whole match with
        no Layer 4, which is a silent false negative bought for nothing.

        `ahead` says only who is asking, so that the report can count the
        walks a warmer did against the walks there were. A warmer that never
        lands spends the same requests one match earlier and is invisible in
        the wall clock of any single run.
        """
        key = (game_id, int(start), int(end))
        with self._lock:
            while True:
                if key in self._clips:
                    return self._clips[key]
                if key not in self._clipping:
                    self._clipping.add(key)
                    break
                self._lock.wait()
        try:
            got = self.client.clips_in_window(
                game_id, _iso(start), _iso(end + CLIP_WINDOW_TAIL_S),
                limit=CLIP_WINDOW_LIMIT,
            )
        except BaseException:
            with self._lock:
                self._clipping.discard(key)
                self._lock.notify_all()
            raise
        with self._lock:
            self._clips[key] = got
            # Scaled by how many matches are in the air, because the
            # cap is there to bound memory and the warmer buys a window
            # per match ahead. Held at four with two matches running,
            # a window warmed for one worker was evicted before the
            # other asked for it, and it was bought a second time:
            # measured, 52 windows over 40 matches against 40.
            keep = CLIP_WINDOWS_KEPT * max(1, cpu.matches())
            while len(self._clips) > keep:
                self._clips.pop(next(iter(self._clips)))
            self._clipping.discard(key)
            self._lock.notify_all()
        self.report.clip_windows_read += 1
        if ahead:
            self.report.clip_windows_prefetched += 1
        return got


def gather_evidence(
    client: TwitchClient,
    conn: sqlite3.Connection,
    cand: Candidate,
    match: Match,
    start: int,
    end: int,
    game_id: str | None,
    report: ResolveReport,
    listings: dict[str, list[Vod] | str] | None = None,
    lookups: "Lookups | None" = None,
) -> None:
    """Fill in cand.evidence: find a covering VOD, then ask what was on screen.

    `listings` is this channel's broadcasts if somebody already fetched them.
    The call is made here when they did not, so this function still works on
    its own - the audit path calls it that way.
    """
    ev = cand.evidence
    ready = (listings or {}).get(cand.channel_id)
    if isinstance(ready, str):  # the fetch failed, and we know why
        report.errors.append(f"{cand.channel_login}: videos failed: {ready}")
        return
    if ready is not None:
        vods = ready
    else:
        try:
            vods = client.videos(cand.channel_id, limit=100)
        except Exception as exc:
            report.errors.append(f"{cand.channel_login}: videos failed: {exc}")
            return
        for vod in vods:
            _remember_vod(conn, vod)

    # The best broadcast is simply the one holding the most of the match.
    ev.match_len_s = max(end - start, 0)
    covering = covering_vod(vods, start, end)
    if covering is None:
        return
    cand.vod = covering
    ev.vod_covers = covering.covers(start, end, slack_s=VOD_SLACK_S)
    ev.vod_overlap_s = covering.overlap_s(start, end)
    ev.vod_late_start_s = max(covering.created_epoch - start, 0)
    ev.vod_early_end_s = max(end - covering.end_epoch, 0)
    ev.vod_title = covering.title
    if not ev.vod_usable:
        return

    says_valorant, other_game = game_from_title(covering.title)
    ev.title_says_valorant = says_valorant
    ev.title_says_other_game = other_game

    # Layer 3 - does the channel publish a Riot ID anywhere we can read?
    # The bio arrives in a batch of a hundred rather than a call of its own:
    # it used to be one request per candidate, in a row, which on a lobby of
    # forty candidates was forty round trips spent waiting.
    texts = [v.title for v in vods[:20]]
    bio: str | None = None
    if lookups is not None:
        bio = lookups.bios([cand.channel_id], conn).get(cand.channel_id)
    if bio is None:
        try:
            for user in client.users(ids=[cand.channel_id]):
                _remember_channel(conn, user)
                bio = user.get("description") or ""
        except Exception as exc:
            report.errors.append(f"{cand.channel_login}: users failed: {exc}")
    if bio is not None:
        texts.append(bio)
        # A bio naming the player in plain words - "I am CocaPup!!" - is the
        # signal that reaches small streamers, who are never clipped and so
        # can never satisfy the clip test however long we wait.
        if bio_names(bio, cand.player.name):
            ev.bio_names_player = True
    found: set[str] = set()
    for text in texts:
        found |= riot_ids_in(text)
    if found:
        ev.advertised_ids = tuple(sorted(found))
        if any(_same_id(rid, cand.player) for rid in found):
            ev.id_confirms = True
        elif normalise(cand.player.tag) not in _tags_in(ev.advertised_ids):
            # Every Riot ID this channel publishes belongs to a different tagline.
            ev.id_conflicts = True

    # What game was this broadcast? GET /helix/videos will not say, but clips cut
    # from it will: each names its source video, its offset and its category.
    if game_id:
        try:
            clips = client.channel_clips(
                cand.channel_id,
                _iso(covering.created_epoch),
                _iso(covering.end_epoch + CLIP_LOOKAHEAD_DAYS * 86400),
            )
        except Exception as exc:
            report.errors.append(f"{cand.channel_login}: clips failed: {exc}")
            return
        tied = [c for c in clips if str(c.get("video_id") or "") == covering.id]
        ev.clips_on_vod = len(tied)
        valorant = [c for c in tied if str(c.get("game_id") or "") == str(game_id)]
        ev.valorant_clips_on_vod = len(valorant)
        lo, hi = start - covering.created_epoch, end - covering.created_epoch
        inside = [
            c for c in valorant
            if c.get("vod_offset") is not None and lo <= int(c["vod_offset"]) <= hi
        ]
        ev.clips_inside_match = len(inside)
        map_name = (match.metadata.map_name or "").casefold()
        if map_name:
            ev.map_named_in_clip = any(
                map_name in (c.get("title") or "").casefold() for c in inside
            )


def clip_derived_candidates(
    conn: sqlite3.Connection,
    client: TwitchClient,
    match: Match,
    unresolved: list[Player],
    start: int,
    end: int,
    game_id: str,
    report: ResolveReport,
    lookups: "Lookups | None" = None,
) -> list[Candidate]:
    """Layer 4 - candidates from clips made during the match window.

    GET /helix/clips takes game_id plus started_at/ended_at, so a couple of calls
    return every Valorant clip created worldwide in those minutes, each carrying a
    broadcaster. That is a candidate pool biased toward streamers with an audience,
    and it needs no name database at all.
    """
    if not unresolved:
        return []
    lookups = lookups if lookups is not None else Lookups(client, report)
    try:
        # Through the scan's memory rather than straight at the client, so
        # that the thread running a match ahead can have bought this already.
        clips = lookups.clips(game_id, start, end)
    except Exception as exc:
        report.errors.append(f"clip window lookup failed: {exc}")
        return []

    report.clips_seen += len(clips)
    casters: dict[str, str] = {}
    display: dict[str, str] = {}
    for clip in clips:
        bid = clip.get("broadcaster_id")
        if bid:
            casters[bid] = clip.get("broadcaster_login") or clip.get("broadcaster_name") or ""
            display[bid] = clip.get("broadcaster_name") or ""
    report.clip_channels += len(casters)

    # Layer 3 over the clip pool. Prefix matching alone would hand the name problem
    # straight back: it only reaches channels that already look like the Riot ID. A
    # bio does not. /helix/users takes 100 ids at a time, so reading every candidate
    # channel's bio costs about two calls for a whole lobby, and a channel that was
    # being clipped on Valorant across the match AND publishes a lobby member's Riot
    # ID is tied to that player by something stronger than a resemblance.
    bios: dict[str, set[str]] = {}
    ids = list(casters)
    # The pool is every Valorant clip made in those minutes, so the same few
    # hundred channels with an audience come back match after match and scan
    # after scan, and their bios are already on disk from the first time.
    # Measured on data/ui-d3mur-ari.db: 2,509 of its 3,225 channels had a bio
    # stored while the sixteen-match scan that built it read 2,805 from the API.
    for bid, text in lookups.bios(ids, conn).items():
        found = riot_ids_in(text)
        if found:
            bios[bid] = found

    out: list[Candidate] = []
    for bid, login in casters.items():
        player = next(
            (p for p in unresolved
             if any(_same_id(rid, p) for rid in bios.get(bid, ()))),
            None,
        )
        source = "clip_window+bio"
        if player is None:
            # Weaker: the channel name resembles the Riot ID. Only ever acted on
            # because the channel independently proved it was live on Valorant here.
            # The same bar Layer 1 uses. Left at the three-character default,
            # this tied NeoN#Rage to twitch.tv/NeonQuin - a channel that merely
            # begins with those four letters and happened to be streaming
            # Valorant - and the clip test then called it confirmed and wrote
            # the alias down forever. Four letters of a prefix is a resemblance
            # between strangers, not a lead.
            player = next(
                (p for p in unresolved
                 if _prefix_related(p.name, login, min_len=MIN_PREFIX_LEN)
                 or _prefix_related(p.name, display.get(bid, ""), min_len=MIN_PREFIX_LEN)),
                None,
            )
            source = "clip_window"
        if player is None:
            continue
        cand = Candidate(match.id, player, bid, login, display.get(bid) or login, source)
        cand.evidence.name_prefix = source == "clip_window"
        _remember_channel(conn, {"id": bid, "broadcaster_login": login,
                                 "display_name": display.get(bid) or login})
        out.append(cand)
    return out


def resolve_match(
    conn: sqlite3.Connection,
    client: TwitchClient,
    match: Match,
    *,
    my_puuid: str,
    report: ResolveReport,
    game_id: str | None = None,
    watcher: "Watcher | None" = None,
    cancel: CancelToken | None = None,
    lookups: "Lookups | None" = None,
) -> None:
    # A scan builds one of these and hands it to every match, so the same
    # channel is never listed twice and the same name never searched twice.
    # Built here when nobody passed one, so a single match still resolves on
    # its own - which is what the audit path and the CLI do.
    lookups = lookups if lookups is not None else Lookups(client, report)
    started = match.metadata.started_at
    start = int(
        (started.replace(tzinfo=timezone.utc) if started.tzinfo is None else started).timestamp()
    )
    end = start + (match.metadata.game_length_in_ms or 0) // 1000

    me = match.player_by_puuid(my_puuid)
    my_team = me.team if me else None
    unresolved: list[Player] = []

    # Layer 5 needs to know who to look for and when to look. Both are free:
    # the lobby is the match history, and the kill times tell us the moments
    # when Valorant was painting names on the screen.
    lobby = wanted_names([(p.name, p.puuid == my_puuid) for p in match.players])
    my_name = me.name if me else ""
    # Calibration dates a frame by reading the countdown on it, which only
    # means anything against the times the rounds actually began.
    round_starts = calibrate.round_starts(match.kills)
    kills = [
        (row["round"], row["time_in_match_ms"] / 1000)
        for row in conn.execute(
            "SELECT round, time_in_match_ms FROM kill WHERE match_id = ? "
            "ORDER BY time_in_match_ms",
            (match.id,),
        )
    ]

    # Frames `inspect` parsed, per channel, for `calibrate_vod` to reuse.
    watched: dict[str, list[tuple[float, object]]] = {}

    def inspect(cand: Candidate) -> None:
        """Open the broadcast and see whether this match is in it.

        Worth doing for any broadcast holding enough of the match to contain a
        sampling point, not merely those that clear the coverage threshold. A
        stream that joined late fails that threshold and can still show the
        lobby on screen, and what is on screen beats what the arithmetic
        guessed.
        """
        if watcher is None or cand.vod is None:
            return
        # Where the match really sits in this broadcast, not where its own
        # timestamp says. `metadata.started_at` is the queue pop; the map
        # finishes loading about a hundred seconds later, and sampling without
        # that correction aimed every frame a buy phase and most of a round
        # early -- past the round-end scoreboard, which is the one frame that
        # returns all ten names at once. It cost nothing to fix and nothing to
        # keep: the same ten frames, pointed at the right seconds.
        cal = calibrate.load(conn, match.id, cand.vod.id)
        base = start - cand.vod.created_epoch + cal.shift_s
        lo = max(0.0, cand.vod.created_epoch - start - cal.shift_s)
        hi = min(float(end - start), cand.vod.end_epoch - start - cal.shift_s)
        if hi - lo < MIN_WATCH_WINDOW_S:
            return
        length = float(end - start)
        # Let go of the write lock before reading frames. Everything above
        # has been written but not committed, SQLite allows one writer, and
        # the read below takes seconds - so without this a second match in
        # flight waits out the whole busy timeout and then raises. It cost
        # four of forty matches before it was here.
        #
        # Free where nothing is overlapping. Measured on `tonza#yxa`, 61
        # matches: a scan's 5,994 writes cost 0.44s of a 289.1s wall, so
        # committing them in more pieces is not a cost worth naming.
        conn.commit()
        seen = watch(
            watcher.reader, watcher.frames, cand.vod.id,
            base, kills, lobby, my_name,
            limit=watcher.limit, window=(lo, hi),
            exclude_name=cand.player.name,
            # How much broadcast is left once the match ends, which is where
            # the post-game scoreboard lives. A stream that stopped on the
            # final round has none of it and is sampled as before.
            match_end_s=length,
            tail_s=max(0.0, (cand.vod.end_epoch - start - cal.shift_s) - length),
            spares=watcher.spares,
        )
        ev = cand.evidence
        ev.frames_read = seen.frames_read
        ev.lobby_names_seen = tuple(sorted(seen.names))
        ev.me_seen_in_vod = seen.me_seen
        ev.valorant_ui_frames = seen.valorant_frames
        ev.vod_not_this_match = seen.saw_nothing
        ev.vod_other_match = seen.other_valorant
        report.frames_read += seen.frames_read
        report.frames_spare += seen.frames_spare
        # Hand the parsed frames on. Calibration wants a round countdown off
        # frames exactly like these, and paying twice to read one broadcast
        # was most of what made a scan slow.
        watched[cand.channel_id] = seen.reads

    def calibrate_vod(cand: Candidate) -> None:
        """Measure where this match really starts in this broadcast.

        Only for candidates that survived, and only once per broadcast. It
        costs around a dozen frames, which is the same order as the check
        that confirmed them - worth paying for a link that lands on the
        play, and pure waste on the ninety-odd channels ruled out.
        """
        if watcher is None or cand.vod is None or cand.verdict == "rejected":
            return
        if calibrate.load(conn, match.id, cand.vod.id).measured:
            return
        base = start - cand.vod.created_epoch
        lo = max(0.0, cand.vod.created_epoch - start) + base
        hi = min(end, cand.vod.end_epoch) - start + base
        # The cheap way first: frames `inspect` already read, OCR and all.
        # On a streamer whose broadcast was confirmed from the screen, those
        # frames carry a countdown often enough to settle this for nothing.
        cal = calibrate.from_reads(
            watched.get(cand.channel_id, ()),
            base=base, starts=round_starts, vod_id=cand.vod.id,
        )
        if cal.measured:
            report.calibrated_free += 1
        else:
            # The same reason as before `watch`: this reads frames too,
            # and a write transaction must not be open across it.
            conn.commit()
            cal = calibrate.measure(
                watcher.reader, watcher.frames, cand.vod.id,
                base=base, starts=round_starts, window=(lo, hi),
            )
        if cal.measured:
            calibrate.store(conn, match.id, cand.vod.id, cal)
            report.calibrated += 1
            log.info("%s starts %.0fs into VOD %s beyond its own timestamp "
                     "(%d frames agreed)", match.id[:8], cal.shift_s,
                     cand.vod.id, cal.votes)
        else:
            report.uncalibrated += 1

    def settle(cand: Candidate) -> None:
        """Everything after the evidence is in: look, judge, write it down."""
        # The costly half: one broadcast opened and read per candidate.
        cancel.check()
        inspect(cand)
        _remember_encounter(conn, match.id, cand, cand.player.team == my_team)
        if cand.verdict == "confirmed":
            _remember_alias(conn, cand.player, cand.channel_id,
                            cand.source.split(":")[-1], cand.confidence)
        elif cand.evidence.vod_other_match and _forget_alias(
            conn, cand.player, cand.channel_id
        ):
            report.aliases_dropped += 1
            log.info(
                "dropped the alias %s#%s -> twitch.tv/%s: read %d frames of VOD %s "
                "and none of that lobby was on screen",
                cand.player.name, cand.player.tag, cand.channel_login,
                cand.evidence.frames_read, cand.vod.id if cand.vod else "?",
            )
        calibrate_vod(cand)
        report.file(cand)

    def open_broadcasts(cands: list[Candidate]) -> None:
        """Resolve every playlist we are about to need, together.

        `inspect` opens a VOD by asking yt-dlp for its HLS URL, which takes
        about two and a half seconds and is almost all waiting - half of it
        is yt-dlp's own interpreter starting. Left inside the loop below,
        one lobby pays that once per candidate, in a row. The VODs are all
        known by this point, so they are resolved at once instead and every
        `inspect` after this finds its playlist already in hand.
        """
        if watcher is None:
            return
        watcher.frames.prefetch_playlists(
            c.vod.id for c in cands if c.vod is not None
        )

    cancel = cancel or NullToken()
    cancel.check()

    others = [p for p in match.players if p.puuid != my_puuid]

    # What the roster saw while this match was being played, if it was awake
    # for it. `None` rather than an empty set when it was not: "nobody was
    # streaming" and "we were not watching" are the same distinction
    # `_prefetch_videos` keeps between an empty listing and a failed one, and
    # collapsing them here would quietly rule out every near-miss in every
    # match older than the index.
    live_then = roster.live_during_if_covered(conn, start, end, game_id=game_id)
    if live_then is not None:
        report.roster_matches += 1

    # Layer 1's name search is one HTTP round trip per player and nine of them
    # in a row is nine round trips of waiting. They do not depend on each
    # other, so they go out together; everything that touches the database
    # still happens below, on this thread, in lobby order.
    aliases = {p.puuid: _known_aliases(conn, p.name, p.tag) for p in others}
    searches: dict[str, list[dict]] = {}
    unsearchable: dict[str, str] = {}
    to_search = [p for p in others if not aliases[p.puuid]]
    if to_search:
        answers = lookups.search([p.name for p in to_search])
        for player in to_search:
            got = answers.get(player.name)
            if isinstance(got, str):
                unsearchable[player.puuid] = got
            elif got is not None:
                searches[player.puuid] = got

    # Built for the whole lobby first, so the broadcast listings they all need
    # can be fetched together rather than one at a time inside the loop.
    per_player: list[tuple[Player, list[Candidate]]] = []

    for player in others:
        report.players_checked += 1

        candidates: list[Candidate] = []

        # Layer 2 - anything already confirmed about this Riot ID.
        for row in aliases[player.puuid]:
            cand = Candidate(match.id, player, row["channel_id"], row["login"] or "",
                             row["display_name"] or "", f"alias:{row['source']}")
            cand.evidence.name_exact = normalise(row["login"] or "") == normalise(player.name)
            candidates.append(cand)

        # Layer 1 - Twitch name search. Zero database, catches the easy cases -
        # and collides with every established streamer who shares a short name.
        if not candidates:
            if player.puuid in unsearchable:
                report.errors.append(
                    f"{player.name}#{player.tag}: search failed: "
                    f"{unsearchable[player.puuid]}"
                )
                continue
            hits = searches.get(player.puuid, [])
            for hit, exact, prefix in candidate_hits(player.name, hits,
                                                     live=live_then):
                _remember_channel(conn, hit)
                cand = Candidate(match.id, player, hit["id"],
                                 hit.get("broadcaster_login", ""),
                                 hit.get("display_name", ""),
                                 "name_match" if exact else "name_prefix")
                cand.evidence.name_exact = exact
                cand.evidence.name_prefix = prefix
                cand.evidence.live_on_valorant_then = bool(
                    live_then and hit["id"] in live_then)
                candidates.append(cand)
            report.name_candidates += len(candidates)

        # One call per player, and only while a broadcast could still be
        # running. Asked of a match from last week it would answer about
        # whatever the channel is playing today, which says nothing at all.
        if candidates and game_id and (time.time() - end) < LIVE_CHECK_H * 3600:
            try:
                live = client.live_now([c.channel_id for c in candidates])
            except Exception:
                live = {}
            for cand in candidates:
                cand.evidence.live_on_valorant = live.get(cand.channel_id) == game_id

        per_player.append((player, candidates))

    # Every candidate needs its channel's broadcast listing, and that is the
    # single most-made call in the program: one per candidate, and most
    # lobbies produce dozens. Serially that is dozens of round trips spent
    # waiting; fetched together it is one. Distinct channels only, because a
    # name search routinely returns the same big streamer for several
    # players, and the result is handed to gather_evidence rather than
    # fetched again there.
    everyone = [c for _, cs in per_player for c in cs]
    listings = lookups.listings({c.channel_id for c in everyone}, conn, end)

    # Every candidate's bio in one request rather than one request each.
    # /helix/users takes a hundred ids, and this was being called with one:
    # a lobby of forty candidates was forty round trips in a row, and the
    # same channels again in the next match.
    #
    # Asked only of the candidates a bio can change anything for, which is
    # the half of this that was wrong. `gather_evidence` returns before it
    # reads a bio unless the channel has a broadcast holding enough of the
    # match, and batching had made each bio cheap while quietly multiplying
    # how many were bought: 211 requests over a hundred matches, covering
    # 8,786 channels, to answer a question about the 208 of them that had a
    # broadcast at all. "Count requests, not items" with the sign flipped -
    # a hundred ids a request is only cheap if the ids are ones you need.
    lookups.bios(
        [c.channel_id for c in everyone
         if isinstance(listings.get(c.channel_id), list)
         and covering_vod(listings[c.channel_id], start, end) is not None],
        conn,
    )

    # Evidence first for the whole lobby, because it is what decides which
    # broadcasts are worth opening - and only then are those opened, all at
    # once. Judging still happens below, candidate by candidate in lobby
    # order, so nothing about the verdicts or what is written down changes.
    for _player, candidates in per_player:
        for cand in candidates:
            gather_evidence(client, conn, cand, match, start, end, game_id,
                            report, listings, lookups)
    open_broadcasts(everyone)

    for player, candidates in per_player:
        for cand in candidates:
            settle(cand)

        if not any(c.player.puuid == player.puuid for c in report.confirmed):
            unresolved.append(player)

    # Layer 4 - anyone name matching could not reach.
    if unresolved and game_id:
        late = list(clip_derived_candidates(
            conn, client, match, unresolved, start, end, game_id, report,
            lookups,
        ))
        late_listings = lookups.listings(
            {c.channel_id for c in late}, conn, end
        )
        for cand in late:
            gather_evidence(client, conn, cand, match, start, end, game_id,
                            report, late_listings, lookups)
        open_broadcasts(late)
        for cand in late:
            settle(cand)


def evidence_from_row(blob: str | None) -> Evidence | None:
    """The stored evidence of an encounter, read back as an Evidence.

    Tolerant in both directions, because the dataclass gains fields: a row
    written before one existed simply does not set it, and a row naming a
    field that has since gone is not worth discarding over.
    """
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    known = {f.name for f in fields(Evidence)}
    kept = {k: (tuple(v) if isinstance(v, list) else v)
            for k, v in data.items() if k in known}
    try:
        return Evidence(**kept)
    except (TypeError, ValueError):
        return None


@dataclass
class Restatement:
    """What re-reading the old verdicts under the current rules changed."""

    rows: int = 0
    changed: int = 0
    withdrawn: int = 0
    aliases_dropped: int = 0

    def __bool__(self) -> bool:
        return bool(self.changed or self.aliases_dropped)

    def summary(self) -> str:
        return (
            f"{self.changed} stored verdict(s) restated under the current rules, "
            f"{self.withdrawn} no longer confirmed, "
            f"{self.aliases_dropped} alias(es) withdrawn"
        )


def restate_verdicts(conn: sqlite3.Connection) -> Restatement:
    """Re-judge every encounter we have already stored, without asking anybody.

    The evidence is kept on the row, so a change to what the evidence *means*
    can be applied to the whole database for nothing: no Twitch call, no
    HenrikDev call, no frame. That matters because the alternative is the
    worst of both - a rule we know to be wrong, left standing on every match
    old enough that its broadcasts have expired and can never be re-read.

    Two things are recomputed rather than trusted. The verdict, because
    "a Valorant clip during the match" no longer confirms anything on its own.
    And `name_prefix`, because the clip pool used to accept four letters of a
    shared prefix - which is how NeoN#Rage became twitch.tv/NeonQuin and
    next#xnte became twitch.tv/NextLuna, in matches neither of them played.
    Both are decided from the row itself, so this is a re-reading and not a
    re-investigation.
    """
    out = Restatement()
    rows = conn.execute(
        "SELECT id, riot_id, channel_id, channel_login, puuid, verdict, evidence "
        "FROM encounter WHERE evidence IS NOT NULL"
    ).fetchall()
    for row in rows:
        ev = evidence_from_row(row["evidence"])
        if ev is None:
            continue
        out.rows += 1
        name = (row["riot_id"] or "").partition("#")[0]
        login = row["channel_login"] or ""
        exact = bool(name) and normalise(login) == normalise(name)
        ev.name_exact = ev.name_exact and exact
        if ev.name_prefix and not _prefix_related(name, login, min_len=MIN_PREFIX_LEN):
            ev.name_prefix = False
        verdict = ev.verdict()
        if verdict == row["verdict"]:
            continue
        out.changed += 1
        if row["verdict"] == "confirmed":
            out.withdrawn += 1
        # `checked_at` is deliberately untouched. This re-judges evidence that
        # is already on the row; nothing was looked at, and a card saying
        # "checked just now" would be claiming a frame nobody read.
        conn.execute(
            "UPDATE encounter SET verdict = ?, confidence = ?, evidence = ? WHERE id = ?",
            (verdict,
             {"confirmed": 0.95, "likely": 0.5, "unconfirmed": 0.25, "rejected": 0.0}[verdict],
             json.dumps(ev.__dict__), row["id"]),
        )
        if verdict != "confirmed":
            name, _, tag = (row["riot_id"] or "").partition("#")
            if name and tag and _forget_alias(
                conn, Player(puuid=row["puuid"], name=name, tag=tag, team=None),
                row["channel_id"],
            ):
                out.aliases_dropped += 1
    return out


def audit_verdicts(
    cfg: Config, *, limit: int = 100, frames: int = MAX_FRAMES * 2
) -> tuple[list[str], list[str]]:
    """Re-open broadcasts nobody looked at properly, and settle them.

    Rejections are not all equal, and the difference matters. Nearly all of
    them say only "no broadcast of this match survived", which no amount of
    looking can overturn - there is no video. The interesting ones are the
    handful we actually judged: a title that named another game, clips that
    were all something else, a screen we read too few frames of. Those were
    decided on circumstance, and a missed streamer could only be hiding there.

    Unconfirmed rows need the same treatment for the opposite reason. They
    are not a judgement either - they are the absence of one, left behind
    when a broadcast was never read, and they are the more dangerous kind.
    A rejection that was wrong hides a streamer; an unconfirmed row that is
    wrong *shows* one, with timestamps beside it that look exactly like the
    confirmed sort. twitch.tv/solly17x sat in this state for a fortnight on
    nothing but a name that begins the same way and a stream that happened to
    be running - it was Elden Ring throughout.

    So this walks both sets, re-reads each broadcast with twice the usual
    frame budget, confirms the ones that turn out to be the match, and rules
    out the unconfirmed ones that plainly are not. Returns (flips, notes).
    """
    flips: list[str] = []
    notes: list[str] = []
    watcher, why = build_watcher(cfg.db_path.parent / "frames", limit=frames)
    if watcher is None:
        return flips, [f"cannot audit: {why}"]

    with db.session(cfg.db_path) as conn:
        rows = conn.execute(
            "SELECT e.id, e.match_id, e.riot_id, e.channel_login, e.vod_id, "
            "       e.evidence, e.verdict, m.started_at_epoch AS start, m.game_length_ms, "
            "       v.created_epoch, v.end_epoch, v.title "
            "FROM encounter e "
            "JOIN match m ON m.id = e.match_id "
            "JOIN shared.twitch_vod v ON v.id = e.vod_id "
            "WHERE e.verdict IN ('rejected', 'unconfirmed') "
            "  AND e.vod_id IS NOT NULL "
            "ORDER BY m.started_at_epoch DESC LIMIT ?",
            (limit,),
        ).fetchall()

        checked = 0
        for row in rows:
            start = row["start"]
            end = start + (row["game_length_ms"] or 0) // 1000
            lo = max(0.0, row["created_epoch"] - start)
            hi = min(end, row["end_epoch"]) - start
            if hi - lo < MIN_WATCH_WINDOW_S:
                continue  # no video of this match to look at: not a judgement call
            players = [
                (r["name"], bool(r["is_me"]))
                for r in conn.execute(
                    "SELECT name, is_me FROM match_player WHERE match_id = ?",
                    (row["match_id"],),
                )
            ]
            lobby = wanted_names(players)
            my_name = next((n for n, mine in players if mine), "")
            kills = [
                (k["round"], k["time_in_match_ms"] / 1000)
                for k in conn.execute(
                    "SELECT round, time_in_match_ms FROM kill WHERE match_id = ? "
                    "ORDER BY time_in_match_ms",
                    (row["match_id"],),
                )
            ]
            checked += 1
            seen = watch(
                watcher.reader, watcher.frames, row["vod_id"],
                start - row["created_epoch"], kills, lobby, my_name,
                limit=frames, window=(lo, hi),
                # The same exclusion the live path makes, and for the same
                # reason: this channel is a candidate because it is named
                # like the player, so its own overlay agreeing with itself
                # is not evidence of anything.
                exclude_name=row["riot_id"].partition("#")[0],
                match_end_s=float(end - start),
                tail_s=max(0.0, float(row["end_epoch"] - end)),
            )
            if len(seen.names) >= CERTAIN_NAMES:
                flips.append(
                    f"{row['riot_id']} -> twitch.tv/{row['channel_login']}: "
                    f"ruled out, but {len(seen.names)} of the lobby are on screen "
                    f"({', '.join(sorted(seen.names)[:4])})"
                )
                conn.execute(
                    "UPDATE encounter SET verdict = 'confirmed', "
                    "verified_how = 'audit:vod_names', checked_at = ? WHERE id = ?",
                    (db.utcnow(), row["id"]),
                )
                conn.commit()
            elif row["verdict"] == "unconfirmed" and seen.saw_nothing:
                notes.append(
                    f"{row['riot_id']} -> twitch.tv/{row['channel_login']}: "
                    f"read {seen.frames_read} frames and found no Valorant at all "
                    "- ruled out"
                )
                conn.execute(
                    "UPDATE encounter SET verdict = 'rejected', "
                    "verified_how = 'audit:not_this_match', checked_at = ? WHERE id = ?",
                    (db.utcnow(), row["id"]),
                )
                conn.commit()
            elif seen.names:
                notes.append(
                    f"{row['riot_id']} -> twitch.tv/{row['channel_login']}: "
                    f"{len(seen.names)} name(s) seen, short of the {CERTAIN_NAMES} "
                    "needed - worth a human look"
                )
        notes.insert(
            0,
            f"{len(rows)} undecided encounter(s) had a broadcast on file; {checked} "
            "held enough of the match to be worth re-reading",
        )
    return flips, notes


def resolve_recent(
    cfg: Config,
    *,
    limit: int = 5,
    match_id: str | None = None,
    match_ids: list[str] | None = None,
    watch_vods: bool = True,
    on_match: Callable[[str, "ResolveReport"], None] | None = None,
    cancel: CancelToken | None = None,
    more: Callable[[sqlite3.Connection], list[str]] | None = None,
) -> ResolveReport:
    """Resolve recent matches, optionally reporting after each one.

    `on_match` exists for callers that have somebody waiting: reading a single
    broadcast can take a minute, so a UI that only hears the final total looks
    hung for as long as the work takes. It is handed the match id and the
    running report, and anything it raises is swallowed - a progress bar is
    never a reason to lose a resolve that already happened.

    `more` is asked, once this loop runs dry, for any further match ids
    worth reading, and may block until it knows. It exists so that the
    matches ingest deferred - the ones no bulk slice could reach - are
    judged inside the same scan and against the same Lookups: calling
    resolve_recent a second time would start from an empty memory and
    search every lobby name again.

    It is handed this loop's own connection because SQLite permits one
    writer and the thread feeding it is running beside a resolve that
    holds its transaction for as long as a match takes to read. A hook
    that opened a connection of its own waited out busy_timeout and
    raised, and 23 of 91 matches went unchecked.
    """
    report = ResolveReport()
    cancel = cancel or NullToken()
    with db.session(cfg.db_path) as conn:
        # Before anything is fetched: re-read what is already stored under the
        # rules in force now. It costs one local pass and it is the only way a
        # match whose broadcasts have expired ever gets its verdict corrected,
        # because nothing can be re-read from a VOD that Twitch has deleted.
        report.restated = restate_verdicts(conn)
        conn.commit()
        if match_ids is not None:
            if not match_ids:
                return report
            holes = ",".join("?" * len(match_ids))
            rows = conn.execute(
                f"SELECT id, raw_json FROM match WHERE id IN ({holes}) "
                "ORDER BY started_at_epoch DESC",
                match_ids,
            ).fetchall()
        elif match_id:
            rows = conn.execute(
                "SELECT id, raw_json FROM match WHERE id LIKE ?", (f"{match_id}%",)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, raw_json FROM match ORDER BY started_at_epoch DESC LIMIT ?",
                (limit,),
            ).fetchall()

        if not rows:
            report.errors.append("No matching match in the database.")
            return report

        # One watcher per match we are willing to have in the air at once.
        # `cpu.matches` returns 1 on a host that grants one core, and one
        # watcher is the serial loop unchanged, so nothing here reaches the
        # deployed box.
        watchers: list[Watcher] = []
        if watch_vods:
            watchers, why = build_watchers(cfg.db_path.parent / "frames",
                                           cpu.matches())
            if not watchers:
                report.errors.append(f"not reading VODs: {why}")

        with TwitchClient(cfg.twitch_client_id, cfg.twitch_client_secret,
                          cancel=cancel) as client:
            try:
                game_id = client.game_id("VALORANT")
            except Exception as exc:
                report.errors.append(f"game id lookup failed: {exc}")
                game_id = None
            # One memory for the whole scan. The same channel was being
            # asked for its broadcast listing once per match it was a
            # candidate in - 1,191 calls covering 920 channels on a cold
            # fourteen-day scan, one channel asked about 29 times.
            lookups = Lookups(client, report, db_path=cfg.db_path,
                              game_id=game_id)
            done = {r["id"] for r in rows}
            # And one thread running a match ahead. A scan alternates
            # between waiting on Twitch and reading frames, and the two
            # share nothing - one is a socket, the other is OCR - so the
            # waiting can happen inside the reading instead of beside it.
            warmer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="warm")
            # And a second one for the broadcasts those lookups turn out to
            # point at. Separate from the warmer above because the main
            # thread waits on that one and must never wait on this: opening
            # a broadcast is 2.4s of subprocess, and the whole point is that
            # it happens inside the frame reading rather than in front of it.
            vodder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vods")
            # And a third, for Layer 4's clip pool. Its own rather than
            # shared with the vodder because that one spends most of its
            # life blocked on the warmer's future, and a queue behind a
            # sixty-second wait is not a head start. Nothing waits on this
            # one either.
            clipper = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clips")
            try:
                # A second wave exists because ingest no longer buys every
                # match before the first broadcast is opened: the ones a
                # bulk slice could not reach are bought on a thread while
                # this loop runs, and `more` is how they get judged in the
                # same scan - with the same Lookups, which is the point. A
                # second resolve_recent would re-search every name.
                while True:
                    _resolve_rows(
                        conn, client, cfg, rows, report=report,
                        game_id=game_id, watchers=watchers, cancel=cancel,
                        lookups=lookups, warmer=warmer, vodder=vodder,
                        clipper=clipper, on_match=on_match,
                    )
                    if more is None or cancel.cancelled:
                        break
                    try:
                        extra = [m for m in (more(conn) or [])
                                 if m not in done]
                    except Exception as exc:
                        report.errors.append(f"later matches not read: {exc}")
                        break
                    if not extra:
                        break
                    done.update(extra)
                    holes = ",".join("?" * len(extra))
                    rows = conn.execute(
                        f"SELECT id, raw_json FROM match WHERE id IN ({holes}) "
                        "ORDER BY started_at_epoch DESC",
                        extra,
                    ).fetchall()
                    if not rows:
                        break
            finally:
                # Never waited on, so a stopped scan is not held up by a
                # lookup for a match it will not reach. Anything already
                # fetched is written down on the way out.
                warmer.shutdown(wait=False, cancel_futures=True)
                vodder.shutdown(wait=False, cancel_futures=True)
                clipper.shutdown(wait=False, cancel_futures=True)
                lookups.write_down(conn)
                conn.commit()
    return report


def _resolve_rows(conn, client, cfg, rows, *, report, game_id, watchers,
                  cancel, lookups, warmer, vodder, clipper, on_match):
    """Resolve these matches, one at a time or several at once.

    The split is deliberate rather than tidy. A host granted one core builds
    one watcher and runs `_resolve_serially`, which is the loop this program
    has always had, unchanged and not merely equivalent - so the deployed
    box carries none of the risk of the laptop's concurrency. That is the
    same bargain `cpu.readers` already strikes, for the same reason.
    """
    if len(watchers) > 1 and len(rows) > 1:
        _resolve_overlapped(
            client, cfg, rows, report=report, game_id=game_id,
            watchers=watchers, cancel=cancel, lookups=lookups,
            warmer=warmer, vodder=vodder, clipper=clipper, on_match=on_match)
        return
    _resolve_serially(
        conn, client, cfg, rows, report=report, game_id=game_id,
        watcher=watchers[0] if watchers else None, cancel=cancel,
        lookups=lookups, warmer=warmer, vodder=vodder, clipper=clipper,
        on_match=on_match)


def _resolve_serially(conn, client, cfg, rows, *, report, game_id, watcher,
                      cancel, lookups, warmer, vodder, clipper, on_match):
    """The scan loop itself, so that the thread running a match ahead of it
    is shut down by one `finally` rather than by every path out of here."""
    ahead: "Future | None" = None
    for position, row in enumerate(rows):
        # Checked per match rather than per candidate here, so a
        # stopped scan leaves whole matches behind it rather than
        # one half-judged.
        if cancel.cancelled:
            report.errors.append(
                f"stopped after {report.matches_checked} of {len(rows)} matches"
            )
            break
        match = Match.model_validate(json.loads(row["raw_json"]))
        me = match.find_me(cfg.riot_name, cfg.riot_tag)
        if me is None:
            continue
        report.matches_checked += 1

        # The lookups for THIS match were started while the previous
        # one was being read, so they are normally already done.
        # Collected before anything else touches them, because two
        # threads asking Twitch for the same channel at the same
        # moment would be two calls for one answer. The wait is
        # capped: a slow prefetch must never become the thing a scan
        # is waiting for, and anything it has not finished is simply
        # fetched below, exactly as it was before.
        if ahead is not None:
            try:
                ahead.result(timeout=PREFETCH_WAIT_S)
            except (Exception, CancelledError):
                log.debug("prefetch for this match did not land",
                          exc_info=True)
            ahead = None

        # Start the next match's now, so they happen while this
        # match's broadcasts are being read rather than after.
        nxt = rows[position + 1] if position + 1 < len(rows) else None
        if nxt is not None and not cancel.cancelled:
            ahead = warmer.submit(_warm_next, lookups, nxt,
                                  cfg.riot_name, cfg.riot_tag)
            # Behind those lookups, on a thread nobody waits for: the
            # playlists for whatever broadcasts they turn out to point at.
            vodder.submit(_warm_vods, lookups, watcher, nxt,
                          cfg.riot_name, cfg.riot_tag, ahead)
            # Layer 4's pool for that match, which depends on neither of
            # the above and was the largest thing left on the critical
            # path: 44% of a resolve, measured on `razL#bibi`.
            clipper.submit(_warm_clips, lookups, nxt, game_id)
        # The attempt is written down before the work, not after it.
        # A match killed part-way - a deploy, a host that stops on a
        # timer - otherwise leaves no trace it was ever tried, so the
        # next run picks the same match, dies in the same place, and a
        # scan that resumes perfectly cleanly never advances past it.
        # Recording the attempt first makes MAX_ATTEMPTS a ceiling on
        # being interrupted as well as on failing.
        conn.execute(
            "UPDATE match SET resolve_attempts = resolve_attempts + 1 "
            "WHERE id = ?",
            (row["id"],),
        )
        conn.commit()
        try:
            resolve_match(conn, client, match, my_puuid=me.puuid,
                          report=report, game_id=game_id,
                          watcher=watcher, cancel=cancel,
                          lookups=lookups)
        except Cancelled:
            raise
        except Exception as exc:
            # One match must not cost the rest of the scan. Anything
            # this match wrote stays written, it is not stamped as
            # finished, and the next match carries on - where this
            # used to abort the whole run and leave every match after
            # it untouched and looking settled.
            report.errors.append(f"{row['id'][:8]}: {exc}")
            log.warning("Resolve failed on %s: %s", row["id"], exc,
                        exc_info=True)
            conn.commit()
            continue
        # Only a match that got all the way through is stamped as
        # resolved. `resolve_attempts` says how often we started;
        # `resolve_finished` says how often we got to the end, and
        # `matches_due` reads them as the different questions they
        # are. An interrupted start used to count as a look, which
        # let a host that stops on a timer settle a match nobody had
        # examined.
        conn.execute(
            "UPDATE match SET last_resolved_at = ?, "
            "resolve_finished = resolve_finished + 1 WHERE id = ?",
            (db.utcnow(), row["id"]),
        )
        conn.commit()
        if on_match is not None:
            try:
                on_match(row["id"], report)
            except Exception:
                log.debug("progress callback failed", exc_info=True)


def _resolve_overlapped(client, cfg, rows, *, report, game_id, watchers,
                        cancel, lookups, warmer, vodder, clipper, on_match):
    """The same loop, with several matches in the air at once.

    Why there is anything to gain. Measured on `tonza#yxa`, 61 matches on a
    twelve-core laptop: the median match costs 0.94s and the slowest twenty
    carry 90% of the scan, while ffmpeg and OCR together kept 1.93 cores
    busy over 289 seconds. The frame readers are idle for most of a scan and
    the cheap matches are what can be run beside a heavy one for free. The
    ceiling is not the CPU either way - it is Twitch, at 800 points of burst
    and 13.3 a second after that, which is why nothing here buys a request
    the serial loop would not have bought.

    Three things are owned rather than shared, and that is the whole of the
    thread safety.

    Each worker opens its own connection, in autocommit. A match's writes
    are spread over its whole length, so one transaction per match is a
    write lock held across every Twitch call and every frame read in it -
    and SQLite grants one. That is not theoretical: it cost four of forty
    matches to `database is locked` before the connections were switched.
    Committing as it goes is affordable because the writes are small and
    quick - measured on `tonza#yxa`, 61 matches, a scan's 5,994 writes cost
    0.44s of a 289.1s wall - and they need no atomicity, because a match
    half written is a state `resolve_finished` already exists to read.

    Each worker owns a watcher, because an OCR engine read by two threads at
    once is undefined behaviour and `build_watchers` has already divided the
    machine's reader width between them.

    Each match counts into a report of its own, merged under `lock`. A bare
    `report.x += 1` is a load and a store with a thread switch available in
    between, and counting is how this program argues; losing increments
    would corrupt the instrument before it corrupted anything else.

    `Lookups` *is* shared, deliberately - it is the memory that stops a
    channel being listed twice, and sharing it is what keeps the request
    count flat. It has always guarded itself for the warmer thread, and its
    listings now hold an in-flight set so that two matches wanting the same
    channel wait on one fetch rather than making two.
    """
    width = len(watchers)
    lock = threading.Lock()
    handing = iter(range(len(rows)))

    def take() -> "int | None":
        with lock:
            return next(handing, None)

    def finish(sub: "ResolveReport", row_id: str, *, tell: bool) -> None:
        with lock:
            _merge_report(report, sub)
            if tell and on_match is not None:
                try:
                    on_match(row_id, report)
                except Exception:
                    log.debug("progress callback failed", exc_info=True)

    def run(slot: int) -> None:
        watcher = watchers[slot]
        own = db.connect(cfg.db_path)
        # Every write commits as it is made. SQLite grants one write lock,
        # and a worker that opens a transaction early in a match holds it
        # until the match ends - across every Twitch call and every frame
        # read in between - so the other worker waits out the ten-second
        # busy timeout and loses its match. Committing before each slow
        # call fixes the slow calls you remember and not the one you
        # forget; committing always removes the class.
        #
        # It is affordable because the writes are small and there are not
        # many. Measured on this laptop against this schema, 3,000 upserts
        # into a WAL database cost 0.01s in one transaction and 0.32s in
        # three thousand, and a scan makes about six thousand of them -
        # two thirds of a second to never hold the lock at all. Nothing
        # here needs the atomicity either: a match half-written is a state
        # this program already expects, which `resolve_finished` reads.
        own.isolation_level = None
        try:
            while not cancel.cancelled:
                position = take()
                if position is None:
                    return
                row = rows[position]
                match = Match.model_validate(json.loads(row["raw_json"]))
                me = match.find_me(cfg.riot_name, cfg.riot_tag)
                if me is None:
                    continue
                # A match ahead means `width` ahead, not one: the next row in
                # the list is already somebody else's and they are warming it.
                # This is a hint and nothing waits on it, which is why it is
                # allowed to be approximate when the workers fall out of step.
                upcoming = position + width
                if upcoming < len(rows) and not cancel.cancelled:
                    later = rows[upcoming]
                    soon = warmer.submit(_warm_next, lookups, later,
                                         cfg.riot_name, cfg.riot_tag)
                    vodder.submit(_warm_vods, lookups, watcher, later,
                                  cfg.riot_name, cfg.riot_tag, soon)
                    clipper.submit(_warm_clips, lookups, later, game_id)
                sub = ResolveReport()
                sub.matches_checked += 1
                try:
                    # Before the work, for the reason the serial loop gives.
                    # Inside the guard with everything else, because the
                    # bookkeeping is a database write like any other and a
                    # database write can fail: left outside, a single busy
                    # timeout here raised out of the worker, out of the pool
                    # and ended the whole scan with 36 of 40 matches done.
                    own.execute(
                        "UPDATE match SET resolve_attempts = "
                        "resolve_attempts + 1 WHERE id = ?",
                        (row["id"],),
                    )
                    own.commit()
                    resolve_match(own, client, match, my_puuid=me.puuid,
                                  report=sub, game_id=game_id,
                                  watcher=watcher, cancel=cancel,
                                  lookups=lookups)
                    own.execute(
                        "UPDATE match SET last_resolved_at = ?, "
                        "resolve_finished = resolve_finished + 1 WHERE id = ?",
                        (db.utcnow(), row["id"]),
                    )
                    own.commit()
                except Cancelled:
                    finish(sub, row["id"], tell=False)
                    return
                except Exception as exc:
                    # One match must not cost the rest of the scan, and with
                    # several in flight it must not cost the other workers
                    # either: this goes back to the queue rather than raising
                    # out of the pool. A match that got this far without its
                    # closing stamp is simply not finished, which is the
                    # answer `matches_due` already knows how to read.
                    sub.errors.append(f"{row['id'][:8]}: {exc}")
                    log.warning("Resolve failed on %s: %s", row["id"], exc,
                                exc_info=True)
                    try:
                        own.rollback()
                    except Exception:
                        log.debug("rollback failed", exc_info=True)
                    finish(sub, row["id"], tell=False)
                    continue
                finish(sub, row["id"], tell=True)
        finally:
            # Whatever the prefetch threads learned and could not store, on
            # the way out, on a connection that is still open.
            try:
                lookups.write_down(own)
                own.commit()
            except Exception:
                log.debug("could not write down lookups on the way out",
                          exc_info=True)
            own.close()

    with ThreadPoolExecutor(max_workers=width,
                            thread_name_prefix="match") as pool:
        jobs = [pool.submit(run, slot) for slot in range(width)]
        for job in jobs:
            job.result()
    if cancel.cancelled:
        report.errors.append(
            f"stopped after {report.matches_checked} of {len(rows)} matches"
        )
