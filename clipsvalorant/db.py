"""SQLite storage. One file, one machine - see PLAN.md section 2."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1
_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_epoch(stamp: str | None) -> int | None:
    """Parse a timestamp written by utcnow() back to unix seconds."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


# What this machine knows about Twitch rather than about one person's
# matches. See schema_shared.sql for why it is not per account.
SHARED_NAME = "twitch.db"
SHARED_TABLES = ("twitch_channel", "twitch_no_archive", "twitch_vod", "alias")
_SHARED_SCHEMA_PATH = Path(__file__).resolve().parent / "schema_shared.sql"


def shared_path(db_path: Path) -> Path:
    """Where the Twitch cache lives for an account database at `db_path`.

    Beside it, so every account on one machine - and every account on the
    deployed box - shares one copy.
    """
    return db_path.parent / SHARED_NAME


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Several accounts share the Twitch cache, and on the deployed box a scan
    # and the page it is being watched on are different connections. A writer
    # waits its turn rather than failing.
    conn.execute("PRAGMA busy_timeout = 10000")
    attach_shared(conn, db_path)
    return conn


def attach_shared(conn: sqlite3.Connection, db_path: Path, *,
                  read_only: bool = False) -> None:
    """Make the shared Twitch cache available to this connection as `shared`.

    Everything about a channel, a broadcast or a Riot ID is one fact about
    Twitch, not a fact about whose match it turned up in, so it is held once
    for the machine. Attaching rather than copying is what makes a scan of a
    new Riot ID start with everything the others have already learned.
    """
    shared = shared_path(db_path)
    if read_only:
        if not shared.exists():
            # Nothing to attach yet and a read-only attach would fail. An
            # empty in-memory stand-in keeps every query valid; it simply
            # answers nothing, which is also the truth.
            conn.execute("ATTACH DATABASE ':memory:' AS shared")
            conn.executescript(_shared_schema())
            return
        conn.execute("ATTACH DATABASE ? AS shared",
                     (f"file:{shared.as_posix()}?mode=ro",))
        return
    conn.execute("ATTACH DATABASE ? AS shared", (str(shared),))


def _shared_schema() -> str:
    return _SHARED_SCHEMA_PATH.read_text(encoding="utf-8")


# Columns added after a table first shipped. CREATE TABLE IF NOT EXISTS will not
# add them to an existing database, so they are applied separately.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("highlight", "ceremony", "TEXT"),
    ("highlight", "distinct_victims", "INTEGER"),
    ("encounter", "verdict", "TEXT"),
    ("encounter", "evidence", "TEXT"),
    ("match", "last_resolved_at", "TEXT"),
    ("match", "resolve_attempts", "INTEGER NOT NULL DEFAULT 0"),
    # Everything below arrived with the map view. The v4 endpoint was always
    # sending it; the model was quietly dropping it on the way in, so these
    # are empty for anything ingested before and `backfill` exists to fill
    # them in from the API rather than pretend they are zero.
    ("match", "map_id", "TEXT"),
    ("match_player", "agent_id", "TEXT"),
    ("match_player", "tier", "TEXT"),
    ("match_player", "headshots", "INTEGER"),
    ("match_player", "bodyshots", "INTEGER"),
    ("match_player", "legshots", "INTEGER"),
    ("match_player", "damage_dealt", "INTEGER"),
    ("match_player", "damage_received", "INTEGER"),
    ("kill", "x", "REAL"),
    ("kill", "y", "REAL"),
    ("twitch_channel", "profile_image_url", "TEXT"),
    ("encounter", "checked_at", "TEXT"),
    ("twitch_channel", "description_fetched_at", "TEXT"),
    # How many attempts got all the way to the end. `resolve_attempts` counts
    # starts, deliberately, so that a match which kills the scanner every time
    # eventually stops being chosen; but the five-attempt ceiling was reading
    # starts as if they were looks. A host that stops the app on a timer, or a
    # deploy, therefore spent a match's whole budget without ever examining it,
    # and the match was then marked settled forever. `_backfill_finished`
    # below is what stops that reading applying to everything already stored.
    ("match", "resolve_finished", "INTEGER NOT NULL DEFAULT 0"),
)


def init_schema(conn: sqlite3.Connection) -> None:
    """Apply schema.sql, then any later column additions. Idempotent."""
    conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.executescript(
        "\n".join(
            line.replace("CREATE TABLE IF NOT EXISTS ",
                         "CREATE TABLE IF NOT EXISTS shared.")
                .replace("CREATE INDEX IF NOT EXISTS ",
                         "CREATE INDEX IF NOT EXISTS shared.")
            for line in _shared_schema().splitlines()
        )
    )
    _adopt_local_twitch_rows(conn)
    _apply_column_additions(conn)
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    conn.commit()


def _apply_column_additions(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        if not existing:
            # The table has moved to the shared cache, which is created whole
            # and needs no additions. A database written before the move
            # still carries its own copy, and that one is only read from.
            continue
        if column not in existing:
            conn.execute(f"ALTER TABLE main.{table} ADD COLUMN {column} {decl}")
            if (table, column) == ("match", "resolve_finished"):
                _backfill_finished(conn)


def _adopt_local_twitch_rows(conn: sqlite3.Connection) -> None:
    """Hand what this account learned about Twitch to the shared cache.

    Done once per account database. Every one of these rows is a fact about
    a channel rather than about whose match it turned up in, and keeping
    them apart meant 53,449 rows across fourteen databases for 29,655
    distinct channels - and a new Riot ID starting from nothing while 87% of
    the channels it was about to look at were already written down next door.

    The local tables are left where they are rather than dropped. They are
    not read again, and a migration that deletes the only copy of something
    is a migration that has to be right first time.
    """
    done = conn.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' "
        "AND name='twitch_adopted'"
    ).fetchone()
    if done:
        return
    for table in SHARED_TABLES:
        exists = conn.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not exists:
            continue
        columns = [r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})")]
        shared_columns = {
            r["name"] for r in conn.execute(f"PRAGMA shared.table_info({table})")
        }
        keep = [c for c in columns if c in shared_columns]
        if not keep:
            continue
        names = ", ".join(keep)
        conn.execute(
            f"INSERT OR IGNORE INTO shared.{table} ({names}) "
            f"SELECT {names} FROM main.{table}"
        )
    conn.execute("CREATE TABLE IF NOT EXISTS twitch_adopted (done INTEGER)")
    conn.commit()


def _backfill_finished(conn: sqlite3.Connection) -> None:
    """Decide, once, what the attempts already on disk were worth.

    A new column defaults to zero, and zero here means "never looked at",
    which would offer every match in every database up for re-scanning - the
    exact opposite of the rule it exists to serve. So the question is asked
    of each row instead, and `last_resolved_at` answers it: it is stamped
    only when a resolve got to the end, so a row carrying one finished at
    least as often as it was interrupted, and a row carrying none never
    finished at all.

    The second kind is the bug being fixed rather than a casualty of fixing
    it. `yrn#wkmts` had 44 of its 45 in-window matches ingested, started and
    never finished, and the ceiling had quietly settled them; they are due
    again now, which is correct, because nobody ever looked.
    """
    conn.execute(
        "UPDATE match SET resolve_finished = resolve_attempts "
        "WHERE last_resolved_at IS NOT NULL"
    )


@contextmanager
def session(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        init_schema(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def known_match_ids(conn: sqlite3.Connection) -> set[str]:
    return {r["id"] for r in conn.execute("SELECT id FROM match")}


def upsert_account(
    conn: sqlite3.Connection,
    *,
    puuid: str,
    name: str,
    tag: str,
    region: str | None,
    is_me: bool,
) -> None:
    now = utcnow()
    conn.execute(
        """
        INSERT INTO riot_account (puuid, name, tag, region, is_me, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(puuid) DO UPDATE SET
            name      = excluded.name,
            tag       = excluded.tag,
            region    = COALESCE(excluded.region, riot_account.region),
            is_me     = MAX(riot_account.is_me, excluded.is_me),
            last_seen = excluded.last_seen
        """,
        (puuid, name, tag, region, int(is_me), now, now),
    )
