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
