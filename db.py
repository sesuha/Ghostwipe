"""SQLite work queue: schema + small helpers."""
import sqlite3

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
  channel_id   TEXT PRIMARY KEY,
  num          INTEGER UNIQUE,        -- stable catalog number used by selection.py
  kind         TEXT,                  -- dm | group_dm | guild | thread | unknown
  name         TEXT,
  guild_id     TEXT,
  guild_name   TEXT,
  recipients   TEXT,                  -- JSON list of user IDs
  selected     INTEGER NOT NULL DEFAULT 0,
  status       TEXT NOT NULL DEFAULT 'pending',  -- pending | done | blocked | archived | gone
  note         TEXT
);

CREATE TABLE IF NOT EXISTS messages (
  message_id   TEXT PRIMARY KEY,
  channel_id   TEXT NOT NULL REFERENCES channels(channel_id),
  ts           TEXT,
  status       TEXT NOT NULL DEFAULT 'pending',
     -- pending | deleted | gone | skipped_system | blocked | error | excluded
  attempts     INTEGER NOT NULL DEFAULT 0,
  last_http    INTEGER,
  last_code    INTEGER,
  updated_at   TEXT,
  source       TEXT NOT NULL DEFAULT 'package'   -- package | manual | gapfill
);
CREATE INDEX IF NOT EXISTS idx_msg_status  ON messages(status, channel_id);
CREATE INDEX IF NOT EXISTS idx_msg_channel ON messages(channel_id, status);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# Channel states the runner will not send requests into.
CLOSED_CHANNEL_STATES = ("blocked", "archived", "gone")


def connect(path=None):
    conn = sqlite3.connect(path or config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")      # report.py can read during a run
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    return conn


def upsert_channel(conn, ch):
    """Insert a channel or refresh its metadata. Never touches selected/status."""
    conn.execute(
        """INSERT INTO channels(channel_id, num, kind, name, guild_id, guild_name, recipients)
           VALUES (?, (SELECT COALESCE(MAX(num), 0) + 1 FROM channels), ?, ?, ?, ?, ?)
           ON CONFLICT(channel_id) DO UPDATE SET
             kind       = CASE WHEN excluded.kind != 'unknown' THEN excluded.kind ELSE channels.kind END,
             name       = COALESCE(excluded.name, channels.name),
             guild_id   = COALESCE(excluded.guild_id, channels.guild_id),
             guild_name = COALESCE(excluded.guild_name, channels.guild_name),
             recipients = COALESCE(excluded.recipients, channels.recipients)""",
        (ch["channel_id"], ch.get("kind") or "unknown", ch.get("name"), ch.get("guild_id"),
         ch.get("guild_name"), ch.get("recipients")),
    )


def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
