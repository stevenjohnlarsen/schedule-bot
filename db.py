import json
import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)


def init_db(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS events (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id                 TEXT NOT NULL,
            name                     TEXT NOT NULL,
            description              TEXT,
            location                 TEXT,
            event_datetime           TEXT NOT NULL,
            rsvp_options             TEXT NOT NULL,
            creator_id               TEXT NOT NULL,
            channel_id               TEXT NOT NULL,
            message_id               TEXT,
            guild_scheduled_event_id TEXT,
            status                   TEXT NOT NULL DEFAULT 'active',
            created_at               TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS rsvps (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id   INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            user_id    TEXT NOT NULL,
            username   TEXT NOT NULL,
            option     TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(event_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS upcoming_messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            UNIQUE(guild_id, channel_id)
        );

        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id TEXT PRIMARY KEY,
            timezone TEXT NOT NULL DEFAULT 'UTC'
        );
    """)
    _migrate(con)
    con.commit()
    con.close()


def _add_column(con: sqlite3.Connection, table: str, column_def: str) -> None:
    column_name = column_def.split()[0]
    log.info("Migrating schema: adding column %s.%s", table, column_name)
    con.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")


def _migrate(con: sqlite3.Connection) -> None:
    existing = {row[1] for row in con.execute("PRAGMA table_info(events)")}
    if "duration_minutes" not in existing:
        _add_column(con, "events", "duration_minutes INTEGER NOT NULL DEFAULT 120")
    if "recurrence" not in existing:
        _add_column(con, "events", "recurrence TEXT")
    if "recurrence_group_id" not in existing:
        _add_column(con, "events", "recurrence_group_id TEXT")
    if "recurrence_instances" not in existing:
        _add_column(con, "events", "recurrence_instances INTEGER NOT NULL DEFAULT 1")
    if "image_url" not in existing:
        _add_column(con, "events", "image_url TEXT")

    upcoming_existing = {row[1] for row in con.execute("PRAGMA table_info(upcoming_messages)")}
    if "filter_channel_id" not in upcoming_existing:
        _add_column(con, "upcoming_messages", "filter_channel_id TEXT")


def get_connection(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


def create_event(
    con: sqlite3.Connection,
    guild_id: str,
    name: str,
    description: str,
    location: str,
    event_datetime: str,
    rsvp_options: list[str],
    creator_id: str,
    channel_id: str,
    duration_minutes: int = 120,
    recurrence: str | None = None,
    recurrence_group_id: str | None = None,
    recurrence_instances: int = 1,
    image_url: str | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO events (guild_id, name, description, location, event_datetime,
                            rsvp_options, creator_id, channel_id, duration_minutes,
                            recurrence, recurrence_group_id, recurrence_instances, image_url)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (guild_id, name, description, location, event_datetime,
         json.dumps(rsvp_options), creator_id, channel_id, duration_minutes,
         recurrence, recurrence_group_id, recurrence_instances, image_url),
    )
    con.commit()
    return cur.lastrowid


def set_recurrence_group_id(con: sqlite3.Connection, event_id: int, group_id: str) -> None:
    con.execute("UPDATE events SET recurrence_group_id = ? WHERE id = ?", (group_id, event_id))
    con.commit()


def count_active_in_group(con: sqlite3.Connection, group_id: str) -> int:
    row = con.execute(
        "SELECT COUNT(*) FROM events WHERE recurrence_group_id = ? AND status = 'active'",
        (group_id,),
    ).fetchone()
    return row[0] if row else 0


def get_active_events_in_group(con: sqlite3.Connection, group_id: str) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM events WHERE recurrence_group_id = ? AND status = 'active'",
        (group_id,),
    ).fetchall()


def set_event_message_id(con: sqlite3.Connection, event_id: int, message_id: str) -> None:
    con.execute("UPDATE events SET message_id = ? WHERE id = ?", (message_id, event_id))
    con.commit()


def set_event_scheduled_id(con: sqlite3.Connection, event_id: int, scheduled_event_id: str) -> None:
    con.execute(
        "UPDATE events SET guild_scheduled_event_id = ? WHERE id = ?",
        (scheduled_event_id, event_id),
    )
    con.commit()


def get_event(con: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()


def get_active_events(con: sqlite3.Connection, guild_id: str | None) -> list[sqlite3.Row]:
    if guild_id is None:
        return con.execute(
            "SELECT * FROM events WHERE status = 'active' ORDER BY event_datetime ASC"
        ).fetchall()
    return con.execute(
        "SELECT * FROM events WHERE guild_id = ? AND status = 'active' ORDER BY event_datetime ASC",
        (guild_id,),
    ).fetchall()


def get_creator_active_events(con: sqlite3.Connection, guild_id: str, creator_id: str) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM events WHERE guild_id = ? AND creator_id = ? AND status = 'active' ORDER BY event_datetime ASC",
        (guild_id, creator_id),
    ).fetchall()


def get_events_to_expire(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute(
        """
        SELECT * FROM events
        WHERE status = 'active'
          AND datetime(event_datetime, '+' || duration_minutes || ' minutes') <= datetime('now')
        """
    ).fetchall()


def update_event(
    con: sqlite3.Connection,
    event_id: int,
    name: str,
    description: str,
    location: str,
    event_datetime: str,
    duration_minutes: int,
    image_url: str | None = None,
) -> None:
    con.execute(
        """
        UPDATE events SET name = ?, description = ?, location = ?, event_datetime = ?,
                          duration_minutes = ?, image_url = ?
        WHERE id = ?
        """,
        (name, description, location, event_datetime, duration_minutes, image_url, event_id),
    )
    con.commit()


def cancel_event(con: sqlite3.Connection, event_id: int) -> None:
    con.execute("UPDATE events SET status = 'cancelled' WHERE id = ?", (event_id,))
    con.commit()


def expire_event(con: sqlite3.Connection, event_id: int) -> None:
    con.execute("UPDATE events SET status = 'expired' WHERE id = ?", (event_id,))
    con.commit()


def upsert_rsvp(
    con: sqlite3.Connection,
    event_id: int,
    user_id: str,
    username: str,
    option: str,
) -> None:
    con.execute(
        """
        INSERT INTO rsvps (event_id, user_id, username, option, updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(event_id, user_id) DO UPDATE SET
            option = excluded.option,
            username = excluded.username,
            updated_at = excluded.updated_at
        """,
        (event_id, user_id, username, option),
    )
    con.commit()


def get_rsvps_for_event(con: sqlite3.Connection, event_id: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM rsvps WHERE event_id = ? ORDER BY updated_at ASC",
        (event_id,),
    ).fetchall()


def set_upcoming_message(
    con: sqlite3.Connection,
    guild_id: str,
    channel_id: str,
    message_id: str,
    filter_channel_id: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO upcoming_messages (guild_id, channel_id, message_id, filter_channel_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id, channel_id) DO UPDATE SET
            message_id = excluded.message_id,
            filter_channel_id = excluded.filter_channel_id
        """,
        (guild_id, channel_id, message_id, filter_channel_id),
    )
    con.commit()


def get_upcoming_messages(con: sqlite3.Connection, guild_id: str) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM upcoming_messages WHERE guild_id = ?", (guild_id,)
    ).fetchall()


def get_guild_timezone(con: sqlite3.Connection, guild_id: str) -> str:
    row = con.execute(
        "SELECT timezone FROM guild_settings WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    return row["timezone"] if row else "UTC"


def set_guild_timezone(con: sqlite3.Connection, guild_id: str, timezone: str) -> None:
    con.execute(
        """
        INSERT INTO guild_settings (guild_id, timezone) VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET timezone = excluded.timezone
        """,
        (guild_id, timezone),
    )
    con.commit()
