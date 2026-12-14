"""Phase 1 + 3: inspect a Discord data package and load it into state.db.

  python ingest.py --inspect PACKAGE_DIR          # Phase 1: report the real schema + counts
  python ingest.py PACKAGE_DIR [--expect-channels N] [--expect-messages N]
  python ingest.py --manual ids.txt --channel ID [--kind dm|group_dm|thread|guild] [--name NAME]

PACKAGE_DIR may be the unzipped package root or its messages/ folder.
Ingest never selects anything. Parsing happens fully before any DB write and
the DB is only committed if the validator passes.
"""
import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

import common
import config
import db

CHANNEL_DIR_RE = re.compile(r"^c(\d+)$", re.IGNORECASE)

STR_KIND = {
    "DM": "dm", "GROUP_DM": "group_dm",
    "PUBLIC_THREAD": "thread", "PRIVATE_THREAD": "thread", "ANNOUNCEMENT_THREAD": "thread",
    "GUILD_PUBLIC_THREAD": "thread", "GUILD_PRIVATE_THREAD": "thread", "GUILD_NEWS_THREAD": "thread",
}
INT_KIND = {1: "dm", 3: "group_dm", 10: "thread", 11: "thread", 12: "thread"}

csv.field_size_limit(2**31 - 1)   # message contents can be long; C long is 32-bit on Windows


class IngestError(Exception):
    pass


def ci_get(d, key):
    if not isinstance(d, dict):
        return None
    for k, v in d.items():
        if isinstance(k, str) and k.lower() == key.lower():
            return v
    return None


def files_ci(directory):
    return {p.name.lower(): p for p in directory.iterdir() if p.is_file()}


def read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def is_channel_dir(p):
    return p.is_dir() and (CHANNEL_DIR_RE.match(p.name) or "channel.json" in files_ci(p))


def find_messages_dir(root):
    root = Path(root)
    if not root.is_dir():
        raise IngestError(f"not a directory: {root} (unzip the package first)")
    direct = [c for c in root.iterdir() if c.is_dir() and c.name.lower() == "messages"]
    if len(direct) > 1:
        raise IngestError(f"multiple messages folders: {[str(d) for d in direct]}")
    if direct:
        return direct[0]
    if any(is_channel_dir(c) for c in root.iterdir()):
        return root
    nested = [g for c in root.iterdir() if c.is_dir()
              for g in c.iterdir() if g.is_dir() and g.name.lower() == "messages"]
    if len(nested) == 1:
        return nested[0]
    if nested:
        raise IngestError(f"multiple messages folders: {[str(d) for d in nested]}")
    raise IngestError(f"no messages folder found under {root}")


def channel_dirs(mdir):
    return sorted((c for c in mdir.iterdir() if is_channel_dir(c)), key=lambda p: p.name.lower())


def map_kind(raw_type, guild):
    t = raw_type
    if isinstance(t, str) and t.strip().isdigit():
        t = int(t.strip())
    if isinstance(t, bool):
        t = None
    if isinstance(t, int) and t in INT_KIND:
        return INT_KIND[t]
    if isinstance(t, str) and t.strip().upper() in STR_KIND:
        return STR_KIND[t.strip().upper()]
    if isinstance(guild, dict) and guild:
        return "guild"
    return "unknown"


def load_index(mdir):
    f = files_ci(mdir).get("index.json")
    if not f:
        return {}
    raw = read_json(f)
    if not isinstance(raw, dict):
        raise IngestError("index.json is not an object")
    out = {}
    for k, v in raw.items():
        try:
            out[common.norm_id(k)] = v if isinstance(v, str) and v.strip() and v != "None" else None
        except ValueError:
            pass
    return out


def _recipient_ids(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for r in raw:
        rid = ci_get(r, "id") if isinstance(r, dict) else r
        try:
            out.append(common.norm_id(rid))
        except ValueError:
            pass
    return out


def parse_channel(cdir, index):
    files = files_ci(cdir)
    meta = read_json(files["channel.json"]) if "channel.json" in files else {}
    if not isinstance(meta, dict):
        raise IngestError(f"{cdir}/channel.json is not an object")

    m = CHANNEL_DIR_RE.match(cdir.name)
    try:
        folder_id = common.norm_id(m.group(1)) if m else None
        raw_json_id = ci_get(meta, "id")
        json_id = common.norm_id(raw_json_id) if raw_json_id is not None else None
    except ValueError as e:
        raise IngestError(f"{cdir}: {e}")
    if folder_id and json_id and folder_id != json_id:
        raise IngestError(f"{cdir}: folder id {folder_id} != channel.json id {json_id} "
                          "(package format changed; refusing to guess)")
    cid = json_id or folder_id
    if not cid:
        raise IngestError(f"{cdir}: cannot determine channel id")

    guild = ci_get(meta, "guild")
    guild = guild if isinstance(guild, dict) else {}
    kind = map_kind(ci_get(meta, "type"), guild)
    recipients = _recipient_ids(ci_get(meta, "recipients"))
    raw_name = ci_get(meta, "name")
    raw_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    idx_label = index.get(cid)

    if kind in ("dm", "group_dm") or (kind == "unknown" and not guild):
        name = idx_label or raw_name
        if not name:
            if recipients:
                prefix = "Direct Message with" if kind == "dm" else "Group DM with"
                name = f"{prefix} {', '.join(recipients)}"
            else:
                name = f"Unknown DM ({cid})"
    else:
        name = raw_name or idx_label or f"channel {cid}"

    gid = ci_get(guild, "id")
    try:
        gid = common.norm_id(gid) if gid is not None else None
    except ValueError:
        gid = None
    gname = ci_get(guild, "name")
    return {
        "channel_id": cid, "kind": kind, "name": name,
        "guild_id": gid, "guild_name": gname if isinstance(gname, str) else None,
        "recipients": json.dumps(recipients) if recipients else None,
    }


def read_message_rows(cdir):
    """Return (fmt, rows) where rows is a list of dicts as found in the file."""
    files = files_ci(cdir)
    if "messages.json" in files:
        rows = read_json(files["messages.json"])
        if not isinstance(rows, list):
            raise IngestError(f"{files['messages.json']}: expected a JSON list, got {type(rows).__name__}")
        return "json", rows
    if "messages.csv" in files:
        with open(files["messages.csv"], encoding="utf-8-sig", newline="") as f:
            return "csv", list(csv.DictReader(f))
    return None, []


def load_messages(cdir):
    """Return (messages [(id, ts)], rejects [(where, reason)])."""
    fmt, rows = read_message_rows(cdir)
    out, rejects = [], []
    for i, r in enumerate(rows):
        where = f"{cdir.name}/messages.{fmt} row {i + 1}"
        if not isinstance(r, dict):
            rejects.append((where, f"row is {type(r).__name__}, not an object"))
            continue
        mid = ci_get(r, "id")
        if mid is None:
            rejects.append((where, "row without ID"))
            continue
        try:
            out.append((common.norm_id(mid), ci_get(r, "timestamp")))
        except ValueError as e:
            rejects.append((where, str(e)))
    return out, rejects


# ---------------------------------------------------------------- Phase 1

def inspect(pkg, out=print):
    mdir = find_messages_dir(pkg)
    dirs = channel_dirs(mdir)
    c_folders = [d for d in dirs if CHANNEL_DIR_RE.match(d.name)]
    others = [p.name for p in mdir.iterdir() if not is_channel_dir(p) and p.name.lower() != "index.json"]
    fmts, key_sets, id_types, types, missing_meta = (collections.Counter() for _ in range(5))
    total = 0
    examples = {}
    for d in dirs:
        files = files_ci(d)
        if "channel.json" in files:
            meta = read_json(files["channel.json"])
            t = ci_get(meta, "type")
            types[repr(t)] += 1
            examples.setdefault(repr(t), sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__)
        else:
            missing_meta[d.name] += 1
        fmt, rows = read_message_rows(d)
        fmts[fmt or "none"] += 1
        total += len(rows)
        for r in rows[:50]:
            if isinstance(r, dict):
                key_sets[tuple(r.keys())] += 1
                mid = ci_get(r, "id")
                id_types[type(mid).__name__] += 1
    index = load_index(mdir)

    out(f"messages folder        : {mdir}")
    out(f"index.json entries     : {len(index)}")
    out(f"channel folders        : {len(dirs)}  (named c<id>: {len(c_folders)})")
    out(f"message file format    : {dict(fmts)}")
    out(f"total message rows     : {total}")
    out(f"row key names (sampled): " + "; ".join(f"{list(k)} x{n}" for k, n in key_sets.most_common()))
    out(f"ID value types (sampled): {dict(id_types)}")
    out("channel.json 'type' values:")
    for t, n in types.most_common():
        out(f"   {t:<24} x{n}   keys: {examples[t]}")
    if missing_meta:
        out(f"folders without channel.json: {len(missing_meta)}")
    if others:
        out(f"other entries in messages folder (ignored): {others[:20]}")
    out("")
    out(f"Phase 1 baseline -> --expect-channels {len(c_folders)} --expect-messages {total}")
    return {"channels": len(c_folders), "messages": total}


# ---------------------------------------------------------------- Phase 3

def ingest(pkg, db_path=None, expect_channels=None, expect_messages=None, out=print):
    mdir = find_messages_dir(pkg)
    index = load_index(mdir)
    dirs = channel_dirs(mdir)
    c_folder_count = sum(1 for d in dirs if CHANNEL_DIR_RE.match(d.name))

    # ---- parse everything first; nothing touches the DB yet
    channels, all_msgs, rejects = [], [], []
    for d in dirs:
        ch = parse_channel(d, index)
        msgs, rej = load_messages(d)
        channels.append(ch)
        all_msgs.extend((mid, ch["channel_id"], ts) for mid, ts in msgs)
        rejects.extend(rej)

    seen_ids = collections.Counter(c["channel_id"] for c in channels)
    dup_channels = [cid for cid, n in seen_ids.items() if n > 1]

    order = {k: i for i, k in enumerate(common.KINDS)}
    channels.sort(key=lambda c: (order.get(c["kind"], 9), (c["guild_name"] or "").lower(),
                                 (c["name"] or "").lower(), c["channel_id"]))

    conn = db.connect(db_path)
    inserted = present = 0
    conflicts = []
    in_pkg = set()
    dupes_in_package = 0
    try:
        for ch in channels:
            db.upsert_channel(conn, ch)
        for mid, cid, ts in all_msgs:
            if mid in in_pkg:
                dupes_in_package += 1
            in_pkg.add(mid)
            cur = conn.execute(
                "INSERT OR IGNORE INTO messages(message_id, channel_id, ts, source) VALUES (?, ?, ?, 'package')",
                (mid, cid, ts if isinstance(ts, str) else None))
            if cur.rowcount == 1:
                inserted += 1
            else:
                existing = conn.execute("SELECT channel_id FROM messages WHERE message_id=?", (mid,)).fetchone()
                if existing["channel_id"] != cid:
                    conflicts.append((mid, existing["channel_id"], cid))
                present += 1

        parsed = len(all_msgs)
        checks = [
            ("channel folders == channels parsed", c_folder_count == len(channels),
             f"{c_folder_count} c<id> folders vs {len(channels)} channel dirs"),
            ("no duplicate channel ids", not dup_channels, f"duplicates: {dup_channels[:10]}"),
            ("inserted + already present == parsed", inserted + present == parsed,
             f"{inserted} + {present} vs {parsed}"),
            ("zero rows rejected", not rejects, f"{len(rejects)} rejected"),
            ("no message id under two channels", not conflicts, f"{len(conflicts)} conflicts"),
        ]
        if expect_channels is not None:
            checks.append(("channels == Phase 1 count", len(channels) == expect_channels,
                           f"{len(channels)} vs expected {expect_channels}"))
        if expect_messages is not None:
            checks.append(("rows parsed == Phase 1 count", parsed == expect_messages,
                           f"{parsed} vs expected {expect_messages}"))

        out(f"package: {mdir}")
        out(f"channels: {len(channels)}   rows parsed: {parsed}   new: {inserted}   already present: {present}"
            + (f"   (duplicate rows inside package: {dupes_in_package})" if dupes_in_package else ""))
        kinds = collections.Counter(c["kind"] for c in channels)
        out("kinds: " + ", ".join(f"{k}={kinds[k]}" for k in common.KINDS if kinds[k]))
        ok = True
        for name, passed, detail in checks:
            out(f"  [{'PASS' if passed else 'FAIL'}] {name}" + ("" if passed else f"  -> {detail}"))
            ok &= passed
        for where, reason in rejects[:50]:
            out(f"  rejected: {where}: {reason}")
        for mid, a, b in conflicts[:20]:
            out(f"  conflict: message {mid} in {a} and {b}")

        if not ok:
            conn.rollback()
            out("VALIDATION FAILED: nothing was written to the database.")
            return 1
        conn.commit()
        out(f"VALIDATION PASSED. Database: {db_path or config.DB_PATH}")
        out("Nothing is selected yet. Next: python selection.py list")
        return 0
    finally:
        conn.close()


def ingest_manual(ids_file, channel, kind="unknown", name=None, guild_id=None, guild_name=None,
                  db_path=None, out=print):
    cid = common.norm_id(channel)
    ids, bad = [], []
    with open(ids_file, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            s = line.split("#", 1)[0].strip()
            if not s:
                continue
            try:
                ids.append(common.norm_id(s))
            except ValueError:
                bad.append((n, s))
    if bad:
        for n, s in bad:
            out(f"  rejected line {n}: {s!r}")
        out("VALIDATION FAILED: nothing written.")
        return 1
    conn = db.connect(db_path)
    try:
        db.upsert_channel(conn, {"channel_id": cid, "kind": kind, "name": name or f"manual channel {cid}",
                                 "guild_id": guild_id, "guild_name": guild_name})
        new = 0
        for mid in ids:
            new += conn.execute("INSERT OR IGNORE INTO messages(message_id, channel_id, source) "
                                "VALUES (?, ?, 'manual')", (mid, cid)).rowcount
        conn.commit()
    finally:
        conn.close()
    out(f"manual ingest: channel {cid}: {len(ids)} ids read, {new} new, {len(ids) - new} already present")
    return 0


def main(argv=None):
    common.fix_console()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("package", nargs="?", help="unzipped package root or its messages/ folder")
    p.add_argument("--inspect", action="store_true", help="Phase 1: report schema and counts, write nothing")
    p.add_argument("--expect-channels", type=int)
    p.add_argument("--expect-messages", type=int)
    p.add_argument("--manual", metavar="IDS_FILE", help="one message id per line")
    p.add_argument("--channel", help="channel id for --manual")
    p.add_argument("--kind", default="unknown", choices=common.KINDS)
    p.add_argument("--name")
    p.add_argument("--guild-id")
    p.add_argument("--guild-name")
    p.add_argument("--db", default=None)
    a = p.parse_args(argv)
    try:
        if a.manual:
            if not a.channel:
                p.error("--manual requires --channel")
            return ingest_manual(a.manual, a.channel, a.kind, a.name, a.guild_id, a.guild_name, a.db)
        if not a.package:
            p.error("package path required")
        if a.inspect:
            inspect(a.package)
            return 0
        return ingest(a.package, a.db, a.expect_channels, a.expect_messages)
    except IngestError as e:
        print(f"INGEST ABORTED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
