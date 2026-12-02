-- What this machine knows about Twitch, independent of whose matches they
-- turned up in.
--
-- Everything here is a fact about a channel, a broadcast or a Riot ID, and
-- none of it belongs to an account. Keeping a copy per account meant every
-- new Riot ID re-learned the whole of Twitch from scratch. Measured
-- 2026-11-22 over the nineteen databases on this machine: 53,449 channel
-- rows for 29,655 distinct channels, and 64% of those rows were a channel
-- another database already held. Per account the share ranges from 45% to
-- 95%, and the smallest database on disk had 71% of its channels already
-- written down next door.
--
-- The listings are the prize rather than the channels, because asking
-- whether a channel has an archive is most of the Twitch traffic a scan
-- makes and 92% of the answers are "no". That answer is permanent (see
-- twitch_no_archive) and it is a fact about the channel, so under this
-- schema the next account gets it for nothing instead of buying it again.
--
-- The match tables stay per account, because `is_me` is a column there and
-- two accounts sharing one database would mean one of them owning the
-- other's highlights.

CREATE TABLE IF NOT EXISTS twitch_channel (
    id              TEXT PRIMARY KEY,       -- Twitch user id
    login           TEXT NOT NULL,
    display_name    TEXT,
    description     TEXT,                   -- channel bio; mined for NAME#TAG
    -- When that bio was read from /helix/users. `last_seen` cannot stand in for
    -- it: a channel is seen again every time it turns up in a clip pool, and
    -- only /helix/users carries the bio at all.
    description_fetched_at TEXT,
    profile_image_url TEXT,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_twitch_channel_login ON twitch_channel (login COLLATE NOCASE);

-- The channels that had no broadcast archive at all, which `twitch_vod` cannot
-- record because it only ever holds a row for a channel that *has* one. Asking
-- is 74% of the Twitch requests a scan makes and 92% of the answers are this,
-- so the absence is the thing worth writing down. `asked_at_epoch` is the whole
-- mechanism: see `_no_archive_before`.
--
-- Shared is where this belongs more than anything else here. The note is
-- sound for any match that had already ended when it was taken, whoever was
-- playing in it, because a VOD is never added retroactively.
CREATE TABLE IF NOT EXISTS twitch_no_archive (
    channel_id      TEXT PRIMARY KEY,
    asked_at_epoch  INTEGER NOT NULL,
    asked_at        TEXT NOT NULL
);

-- The interval index. A VOD is retroactive, so a nightly sweep loses nothing.
CREATE TABLE IF NOT EXISTS twitch_vod (
    id              TEXT PRIMARY KEY,
    channel_id      TEXT NOT NULL,
    stream_id       TEXT,                   -- joins back to a live-stream observation
    title           TEXT,
    created_at      TEXT NOT NULL,
    created_epoch   INTEGER NOT NULL,
    duration_s      INTEGER NOT NULL,
    end_epoch       INTEGER NOT NULL,
    url             TEXT,
    fetched_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_twitch_vod_window ON twitch_vod (created_epoch, end_epoch);
CREATE INDEX IF NOT EXISTS idx_twitch_vod_channel ON twitch_vod (channel_id);

-- THE asset. Never delete a confirmed row; every discovery is permanent.
--
-- "This Riot ID is this channel" is true of the person, not of the account
-- that happened to play with them, so a confirmation earned on one scan is
-- now Layer 2 for every other account on this machine. The bar is unchanged
-- and deliberately high - four of the lobby named on screen, or a Riot ID
-- the channel publishes - because a wrong alias is handed back first,
-- forever, and would look like history corroborating itself.
CREATE TABLE IF NOT EXISTS alias (
    riot_name       TEXT NOT NULL,
    riot_tag        TEXT NOT NULL,
    channel_id      TEXT NOT NULL,
    source          TEXT NOT NULL,    -- name_match|bio_regex|title_regex|clip_ocr|vod_ocr|manual
    confidence      REAL NOT NULL DEFAULT 0.5,
    confirmed_at    TEXT NOT NULL,
    PRIMARY KEY (riot_name COLLATE NOCASE, riot_tag COLLATE NOCASE, channel_id)
);

-- A scan that was running when the process went away.
--
-- The queue itself is in memory on purpose, and for a host that restarts by
-- accident that is the right call: handing somebody back a place in a line
-- whose running scan died with the process is worse than telling them to ask
-- again. The deployed Machine is not that host. Fly Proxy stops it exactly
-- 300 seconds after it starts, whatever it is in the middle of - measured
-- five times running on 8911330c421e68, to the second - so for any scan of
-- an account nobody has looked at before, being interrupted is not the
-- exception, it is the plan.
--
-- So one row, written when a scan starts and deleted when it ends. Anything
-- left behind is a scan whose process did not reach the end, and `options`
-- is what it takes to ask the same question again. A dead man's switch
-- rather than a heartbeat: there is nothing to keep up to date, and the row
-- being there at all is the whole signal.
--
-- Shared rather than per account because the question "was anything running
-- here" belongs to the machine, and the recovery happens before anybody has
-- said which account they are interested in.
CREATE TABLE IF NOT EXISTS scan_in_flight (
    ticket          TEXT PRIMARY KEY,       -- the same one the browser polls
    riot_id         TEXT NOT NULL,
    client          TEXT NOT NULL DEFAULT '',
    options         TEXT NOT NULL,          -- JSON, replayed verbatim
    started_at      TEXT NOT NULL,
    started_epoch   INTEGER NOT NULL,
    -- How many times this scan has already been picked up, so a scan that
    -- can never finish cannot be revived forever.
    resumes         INTEGER NOT NULL DEFAULT 0,
    -- Matches ingested plus matches resolved, as of the moment this window
    -- began. A window that leaves it unchanged accomplished nothing, and
    -- picking that scan up again would spend another window finding out.
    --
    -- Nullable, and the null means "we could not count". A hard kill can
    -- leave the account database with a hot journal that a read-only
    -- connection is not allowed to replay - it answers `disk I/O error` -
    -- and reading that as a count of zero would turn "we could not look"
    -- into "nothing happened", which is the one reading that refuses to
    -- resume a scan that was in fact getting somewhere.
    progress        INTEGER
);

-- Who was live on Valorant, and when.
--
-- Twitch sells no historical presence endpoint - PLAN.md section 1 records
-- that `/helix/streams` and `search/channels` answer only for right now, and
-- that Streams Charts sells the past. So the past is written down as it
-- happens instead. Measured 2026-12-01: the whole live VALORANT category
-- paginates in 29 requests, 3.3 seconds, 2,340 distinct channels - about 3.6%
-- of the 800-point bucket at one sweep a minute, which is affordable
-- continuously in a way that 34 broadcast listings a match is not.
--
-- A stream row carries its own `started_at`, which is the real start rather
-- than the moment we noticed, so one sweep records a complete interval back
-- to the beginning of every broadcast currently running. Only the end is
-- quantised by the sweep period, and the end is the side that matters least:
-- a match that ended before `last_seen_epoch` is inside the broadcast whether
-- or not we saw the last minute of it.
--
-- Keyed on the stream rather than the channel because a channel streams many
-- times, and `stream_id` is what `twitch_vod.stream_id` joins back to.
CREATE TABLE IF NOT EXISTS twitch_live (
    stream_id       TEXT PRIMARY KEY,
    channel_id      TEXT NOT NULL,
    login           TEXT NOT NULL,
    game_id         TEXT NOT NULL,
    title           TEXT,
    started_epoch   INTEGER NOT NULL,   -- the stream's own started_at
    last_seen_epoch INTEGER NOT NULL,   -- the last sweep that still saw it
    first_seen_epoch INTEGER NOT NULL   -- the first sweep that saw it
);

CREATE INDEX IF NOT EXISTS idx_twitch_live_window ON twitch_live (started_epoch, last_seen_epoch);
CREATE INDEX IF NOT EXISTS idx_twitch_live_channel ON twitch_live (channel_id);

-- When a channel's broadcast listing was last read in full.
--
-- `twitch_no_archive` applies the retroactivity argument to the *absence* of
-- an archive: a VOD is never added after the fact, so "none at that moment"
-- is permanent for every match that had already ended. The same argument
-- holds for the whole listing and not only for its emptiness - a listing taken
-- at T is a complete answer about every match that ended before T - but
-- nothing recorded when the listing was taken, so `twitch_vod` could be
-- written and never read. This is the missing column, kept as its own table so
-- that a channel with no VODs is recorded here too.
CREATE TABLE IF NOT EXISTS twitch_listing (
    channel_id      TEXT PRIMARY KEY,
    listed_at_epoch INTEGER NOT NULL,
    vod_count       INTEGER NOT NULL
);

-- Every sweep that finished, so that a gap in the recording can be seen.
--
-- `twitch_live` cannot show its own holes. A sweeper that was down for a day
-- leaves no row for the channels that began and ended inside that day, and a
-- missing channel reads exactly like a channel that was not streaming - the
-- silent false negative this index exists to avoid, manufactured by the index
-- itself. The rows either side of a hole say nothing about it, so the sweeps
-- are written down separately and `covered_since` walks them.
CREATE TABLE IF NOT EXISTS twitch_sweep (
    at_epoch        INTEGER PRIMARY KEY,
    channels        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_twitch_live_started ON twitch_live (started_epoch);
