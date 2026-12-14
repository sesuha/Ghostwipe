"""Phase 8: find your messages that the data package doesn't contain.

  python gapfill.py crawl  [--channel-id ID ...]      # history after the newest known id
  python gapfill.py search --guild-id ID [--min-id ID] # server search (Undiscord method)

crawl defaults to the currently selected, reachable conversations. Found
messages are inserted as 'pending' (source='gapfill'); channels discovered by
search are added UNSELECTED, so nothing new is deleted until you select it.
Then run: python run.py
"""
import argparse
import sys

import common
import config
import db
import run as runner
from client import DiscordClient, FatalStop, StopRequested


def _me(client, conn, out):
    me = client.get_me()
    uid = str(me["id"])
    known = db.get_meta(conn, "user_id")
    if known and known != uid:
        raise SystemExit(f"database belongs to user {known}, token is for {uid}")
    out(f"account: {me.get('username')} ({uid})")
    return uid


def _insert(conn, msg_id, channel_id):
    return conn.execute("INSERT OR IGNORE INTO messages(message_id, channel_id, source) VALUES (?, ?, 'gapfill')",
                        (common.norm_id(msg_id), common.norm_id(channel_id))).rowcount


def register_channel(conn, client, cid, out=print):
    """Add a channel that is not in the package (e.g. testing before it arrives). Never selects it."""
    import ingest
    res, data = client.get_json(f"/channels/{cid}", ctx={"channel": cid})
    if res.decision != "ok":
        out(f"  cannot open channel {cid} (HTTP {res.status}, code {res.code}); skipped")
        return None
    kind = ingest.map_kind(data.get("type"), {"id": data["guild_id"]} if data.get("guild_id") else None)
    names = [r.get("global_name") or r.get("username") for r in data.get("recipients") or []]
    if kind == "dm":
        name = f"Direct Message with {', '.join(n for n in names if n) or cid}"
    elif kind == "group_dm":
        name = data.get("name") or f"Group DM with {', '.join(n for n in names if n)}"
    else:
        name = data.get("name") or f"channel {cid}"
    db.upsert_channel(conn, {"channel_id": cid, "kind": kind, "name": name, "guild_id": data.get("guild_id")})
    conn.commit()
    out(f"  registered {kind} '{name}' ({cid}), NOT selected")
    return conn.execute("SELECT * FROM channels WHERE channel_id=?", (cid,)).fetchone()


def crawl(conn, client, uid, channel_ids=None, out=print):
    if channel_ids:
        chans = []
        for c in channel_ids:
            cid = common.norm_id(c)
            row = conn.execute("SELECT * FROM channels WHERE channel_id=?", (cid,)).fetchone()
            if row is None:
                row = register_channel(conn, client, cid, out)
            if row is not None:
                chans.append(row)
    else:
        chans = conn.execute(f"""SELECT * FROM channels WHERE selected=1
                                 AND status NOT IN {runner.CLOSED_SQL} ORDER BY num""").fetchall()
    if not chans:
        out("no channels to crawl (select some first, or pass --channel-id)")
        return 0
    total_new = 0
    for ch in chans:
        cid = ch["channel_id"]
        mx = conn.execute("SELECT MAX(CAST(message_id AS INTEGER)) FROM messages WHERE channel_id=?",
                          (cid,)).fetchone()[0]
        after = str(mx or 0)
        new = pages = 0
        while True:
            res, data = client.get_json(f"/channels/{cid}/messages", {"after": after, "limit": 100},
                                        ctx={"channel": cid})
            pages += 1
            if res.decision != "ok":
                out(f"  {common.label(ch)}: cannot read history (HTTP {res.status}, code {res.code}); skipped")
                break
            if not data:
                break
            for m in data:
                if str((m.get("author") or {}).get("id")) == uid:
                    new += _insert(conn, m["id"], cid)
            conn.commit()
            after = str(max(int(m["id"]) for m in data))
            client.pace()
            if len(data) < 100:
                break
            if pages % 20 == 0:
                out(f"  {common.label(ch)}: {pages} pages scanned, {new} of yours so far ...")
        out(f"  {common.label(ch)}: {pages} page(s), {new} new message(s) of yours")
        total_new += new
    out(f"crawl finished: {total_new} new messages queued as pending")
    return 0


def search(conn, client, uid, guild_id, min_id=None, out=print):
    gid = common.norm_id(guild_id)
    if min_id is None:
        mx = conn.execute("""SELECT MAX(CAST(m.message_id AS INTEGER)) FROM messages m
                             JOIN channels c ON c.channel_id=m.channel_id WHERE c.guild_id=?""", (gid,)).fetchone()[0]
        min_id = str(mx) if mx else None
    offset, new, new_channels, total = 0, 0, set(), None
    while True:
        params = {"author_id": uid, "offset": offset, "include_nsfw": "true"}
        if min_id:
            params["min_id"] = common.norm_id(min_id)
        res, data = client.get_json(f"/guilds/{gid}/messages/search", params, ctx={"guild": gid})
        if res.decision != "ok":
            out(f"search failed: HTTP {res.status} code {res.code} {res.info or ''}")
            return 1
        total = data.get("total_results", 0)
        groups = data.get("messages") or []
        if not groups:
            break
        for group in groups:
            for m in (group if isinstance(group, list) else [group]):
                if str((m.get("author") or {}).get("id")) != uid:
                    continue
                cid = common.norm_id(m["channel_id"])
                if not conn.execute("SELECT 1 FROM channels WHERE channel_id=?", (cid,)).fetchone():
                    db.upsert_channel(conn, {"channel_id": cid, "kind": "unknown",
                                             "name": f"channel {cid} (found by search)", "guild_id": gid})
                    new_channels.add(cid)
                new += _insert(conn, m["id"], cid)
        conn.commit()
        offset += len(groups)
        client.pace()
        if offset >= total or offset >= 9975:
            break
    out(f"search: {total} results reported, {new} new messages queued as pending")
    if offset >= 9975 and total and total > offset:
        out("search results are capped near 10,000: delete these, then search again")
    if new_channels:
        out(f"{len(new_channels)} channels were new to the database and are NOT selected: "
            f"{sorted(new_channels)}. Select them with selection.py add --channel-id ... if wanted.")
    return 0


def main(argv=None, client_factory=None, out=print):
    common.fix_console()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("crawl")
    sp.add_argument("--channel-id", action="append")
    sp = sub.add_parser("search")
    sp.add_argument("--guild-id", required=True)
    sp.add_argument("--min-id")
    a = p.parse_args(argv)

    conn = db.connect(a.db)
    log = runner.JsonlLog(config.LOG_DIR, "gapfill")
    factory = client_factory or (lambda tok, **kw: DiscordClient(tok, **kw))
    client = factory(common.get_token(), log=log, notify=out, should_stop=runner.stop_requested)
    try:
        uid = _me(client, conn, out)
        if a.cmd == "crawl":
            return crawl(conn, client, uid, a.channel_id, out)
        return search(conn, client, uid, a.guild_id, a.min_id, out)
    except FatalStop as e:
        out(f"STOPPED: {e}")
        return 2
    except StopRequested:
        out("STOP file found: stopped")
        return 3
    except KeyboardInterrupt:
        out("interrupted")
        return 130
    finally:
        conn.commit()
        conn.close()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
