"""Shared helpers: snowflakes, dates, token loading, console safety."""
import datetime as dt
import os
import re
import sys

DISCORD_EPOCH_MS = 1420070400000
_SNOWFLAKE_RE = re.compile(r"[0-9]{15,22}")
_ASCII_DIGITS = re.compile(r"[0-9]+")

KINDS = ("dm", "group_dm", "thread", "guild", "unknown")
KIND_ORDER_SQL = ("CASE c.kind WHEN 'dm' THEN 0 WHEN 'group_dm' THEN 1 "
                  "WHEN 'thread' THEN 2 WHEN 'guild' THEN 3 ELSE 4 END")


def fix_console():
    """Never crash on a channel name the console codepage can't encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def norm_id(raw):
    """Normalise a snowflake (JSON int or numeric string) to a digit string.

    Floats are rejected: they have already lost precision.
    """
    if isinstance(raw, (bool, float)) or raw is None:
        raise ValueError(f"bad snowflake: {raw!r}")
    s = str(raw).strip()
    if not _ASCII_DIGITS.fullmatch(s):
        raise ValueError(f"bad snowflake: {raw!r}")
    s = str(int(s))
    if not _SNOWFLAKE_RE.fullmatch(s):
        raise ValueError(f"bad snowflake: {raw!r}")
    return s


def snowflake_ms(sid):
    return (int(sid) >> 22) + DISCORD_EPOCH_MS


def snowflake_date(sid):
    if sid is None:
        return "-"
    return dt.datetime.fromtimestamp(snowflake_ms(sid) / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def parse_date(s):
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise SystemExit(f"bad date {s!r}: use YYYY-MM-DD")


def date_to_snowflake(s):
    """Smallest snowflake created at 00:00 UTC on date s."""
    ms = int(parse_date(s).timestamp() * 1000)
    return max(0, ms - DISCORD_EPOCH_MS) << 22


def date_filter_sql(before=None, after=None, col="m.message_id"):
    """--before D: created before 00:00 UTC on D. --after D: created on/after D.

    Uses the snowflake (the message's true creation time), so it works the
    same for package rows and gap-filled rows and has no timezone ambiguity.
    """
    clauses, params = [], []
    if before:
        clauses.append(f"CAST({col} AS INTEGER) < ?")
        params.append(date_to_snowflake(before))
    if after:
        clauses.append(f"CAST({col} AS INTEGER) >= ?")
        params.append(date_to_snowflake(after))
    return clauses, params


def parse_kinds(s):
    if not s:
        return None
    kinds = [k.strip() for k in s.split(",") if k.strip()]
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        raise SystemExit(f"unknown kind(s) {bad}; choose from {', '.join(KINDS)}")
    return kinds


def get_token():
    import config  # .env already loaded by config
    tok = os.environ.get("DISCORD_TOKEN", "").strip()
    if not tok:
        raise SystemExit(f"DISCORD_TOKEN is not set. Put DISCORD_TOKEN=... in {config.ENV_FILE}")
    if tok.lower().startswith("bot "):
        raise SystemExit("DISCORD_TOKEN starts with 'Bot ': this tool needs your user token, without a prefix")
    return tok


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def label(row):
    """Human label for a channel row (sqlite3.Row or dict)."""
    kind, name = row["kind"], row["name"] or f"channel {row['channel_id']}"
    if kind == "guild":
        return f"#{name}"
    if kind == "thread":
        return f"{name} (thread)"
    return name


def confirm(prompt, expected, input_fn=input):
    try:
        ans = input_fn(prompt)
    except EOFError:
        return False
    return ans.strip() == expected
