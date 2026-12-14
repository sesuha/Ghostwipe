"""Phase 5: the deletion runner.

  python run.py [--dry-run] [--limit N] [--kinds dm,group_dm,thread,guild]
                [--before YYYY-MM-DD] [--after YYYY-MM-DD]
                [--retry-errors] [--retry-channel ID ...] [--yes] [--verbose]

Only conversations selected with selection.py are touched; the selection check
is part of every SQL query that fetches work. Resume = run it again.
Stop cleanly with Ctrl+C or by creating a file named STOP in the project folder.

Exit codes: 0 finished / nothing to do, 1 refused, 2 fatal stop (401, captcha,
verification...), 3 stopped by STOP file, 130 Ctrl+C.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time

import common
import config
import db
import selection
from client import DiscordClient, FatalStop, StopRequested

CLOSED = db.CLOSED_CHANNEL_STATES
CLOSED_SQL = "(" + ",".join(f"'{s}'" for s in CLOSED) + ")"


class JsonlLog:
    def __init__(self, log_dir, prefix="run"):
        os.makedirs(log_dir, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = os.path.join(log_dir, f"{prefix}-{stamp}.jsonl")
        self._f = open(self.path, "a", encoding="utf-8")

    def __call__(self, entry):
        entry = {"t": common.now_iso(), **entry}
        self._f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._f.flush()

    def close(self):
        self._f.close()


def stop_requested():
    return os.path.exists(config.STOP_FILE)


def _scope(args):
    clauses, params = common.date_filter_sql(args.before, args.after)
    kinds = common.parse_kinds(args.kinds)
    if kinds:
        clauses.append("c.kind IN (" + ",".join("?" * len(kinds)) + ")")
        params += kinds
    return clauses, params


def queue_channels(conn, args):
    clauses, params = _scope(args)
    where = " AND ".join([f"m.status = 'pending'", "c.selected = 1", f"c.status NOT IN {CLOSED_SQL}"] + clauses)
    return conn.execute(
        f"""SELECT c.channel_id, c.kind, c.name, c.guild_name, c.num, COUNT(*) AS n
            FROM messages m JOIN channels c ON c.channel_id = m.channel_id
            WHERE {where}
            GROUP BY c.channel_id ORDER BY {common.KIND_ORDER_SQL}, c.num""", params).fetchall()


def queue_batch(conn, args, channel_id, size=500):
    clauses, params = _scope(args)
    where = " AND ".join(["m.status = 'pending'", "c.selected = 1", f"c.status NOT IN {CLOSED_SQL}",
                          "c.channel_id = ?"] + clauses)
    return [r["message_id"] for r in conn.execute(
        f"""SELECT m.message_id FROM messages m JOIN channels c ON c.channel_id = m.channel_id
            WHERE {where} ORDER BY CAST(m.message_id AS INTEGER) LIMIT ?""",
        [channel_id] + params + [size])]


def still_eligible(conn, channel_id):
    r = conn.execute("SELECT selected, status FROM channels WHERE channel_id=?", (channel_id,)).fetchone()
    return bool(r and r["selected"] == 1 and r["status"] not in CLOSED)


def record(conn, message_id, status, out):
    conn.execute("UPDATE messages SET status=?, attempts=attempts+1, last_http=?, last_code=?, updated_at=? "
                 "WHERE message_id=?", (status, out.status, out.code, common.now_iso(), message_id))


def close_channel(conn, channel_id, state, out):
    conn.execute("UPDATE channels SET status=?, note=? WHERE channel_id=?",
                 (state, f"HTTP {out.status} code {out.code} at {common.now_iso()}", channel_id))
    conn.execute("UPDATE messages SET status='blocked', updated_at=? WHERE channel_id=? AND status='pending'",
                 (common.now_iso(), channel_id))


def mark_done_if_empty(conn, channel_id):
    left = conn.execute("SELECT COUNT(*) FROM messages WHERE channel_id=? AND status='pending'",
                        (channel_id,)).fetchone()[0]
    if left == 0:
        conn.execute("UPDATE channels SET status='done' WHERE channel_id=? AND status='pending'", (channel_id,))


class Status:
    def __init__(self, total, emit):
        self.total, self.emit = total, emit
        self.counts = {"deleted": 0, "gone": 0, "skipped_system": 0, "error": 0, "blocked_channels": 0}
        self.start = time.monotonic()
        self.processed = 0
        self.tty = sys.stdout.isatty()

    def line(self, delay):
        el = time.monotonic() - self.start
        left = max(0, self.total - self.processed)
        eta = (el / self.processed * left) if self.processed else 0
        c = self.counts
        return (f"deleted {c['deleted']:,} / {self.total:,} · gone {c['gone']:,} · system {c['skipped_system']:,}"
                f" · errors {c['error']:,} · blocked ch {c['blocked_channels']} · delay {delay:.1f}s"
                f" · ETA {_fmt_dur(eta)}")

    def show(self, delay, force=False):
        if self.tty:
            sys.stdout.write("\r" + self.line(delay)[:150].ljust(150))
            sys.stdout.flush()
        elif force or self.processed % 50 == 0:
            self.emit(self.line(delay))


def _fmt_dur(s):
    s = int(s)
    return f"{s // 3600}h{(s % 3600) // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def dry_run(conn, args, log, out):
    total = 0
    for ch in queue_channels(conn, args):
        ids = queue_batch(conn, args, ch["channel_id"], size=10**9)
        if args.limit is not None:
            ids = ids[: max(0, args.limit - total)]
        if not ids:
            break
        out(f"would delete {len(ids):>7,} in {ch['kind']:8} {(ch['guild_name'] or '-')[:18]:18} "
            f"{common.label(ch)}  ({common.snowflake_date(ids[0])} .. {common.snowflake_date(ids[-1])})")
        for mid in ids:
            log({"event": "dry_run", "channel": ch["channel_id"], "message": mid})
            if args.verbose:
                out(f"    {ch['channel_id']}/{mid}  {common.snowflake_date(mid)}")
        total += len(ids)
        if args.limit is not None and total >= args.limit:
            break
    out(f"DRY RUN: {total:,} messages would be deleted. No requests were sent.")
    return 0


def apply_resets(conn, args, out):
    if args.retry_errors:
        n = conn.execute("UPDATE messages SET status='pending' WHERE status='error'").rowcount
        out(f"re-queued {n} messages that were in 'error'")
    for cid in args.retry_channel or []:
        cid = common.norm_id(cid)
        r = conn.execute("UPDATE channels SET status='pending', note=NULL WHERE channel_id=?", (cid,)).rowcount
        if not r:
            raise SystemExit(f"channel {cid} not in database")
        n = conn.execute("UPDATE messages SET status='pending' WHERE channel_id=? AND status='blocked'",
                         (cid,)).rowcount
        out(f"channel {cid}: reset to pending ({n} messages re-queued)")
    conn.commit()


def main(argv=None, *, client_factory=None, input_fn=input, out=print):
    common.fix_console()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int)
    p.add_argument("--kinds", help="comma list of dm,group_dm,thread,guild,unknown")
    p.add_argument("--before")
    p.add_argument("--after")
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--retry-channel", action="append", metavar="ID")
    p.add_argument("--yes", action="store_true", help="skip confirmations on a resumed run (same account)")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--db")
    args = p.parse_args(argv)
    if args.before:
        common.parse_date(args.before)
    if args.after:
        common.parse_date(args.after)

    conn = db.connect(args.db)
    log = JsonlLog(config.LOG_DIR, "dryrun" if args.dry_run else "run")
    try:
        apply_resets(conn, args, out)
        n_sel = conn.execute("SELECT COUNT(*) FROM channels WHERE selected=1").fetchone()[0]
        if n_sel == 0:
            out("REFUSING TO RUN: no conversations are selected. Use: python selection.py add ...")
            return 1
        if stop_requested():
            out(f"REFUSING TO RUN: STOP file exists ({config.STOP_FILE}). Delete it to continue.")
            return 1

        _, in_scope = selection.summary(conn, args.before, args.after, common.parse_kinds(args.kinds), out)
        if in_scope == 0:
            out("0 pending in the selected conversations. Nothing to do.")
            return 0
        if args.dry_run:
            return dry_run(conn, args, log, out)
        return live_run(conn, args, log, out, input_fn, client_factory, in_scope)
    finally:
        log.close()
        conn.close()


def live_run(conn, args, log, out, input_fn, client_factory, in_scope):
    token = common.get_token()
    notify = lambda msg: (out(""), out(msg))
    factory = client_factory or (lambda tok, **kw: DiscordClient(tok, **kw))
    client = factory(token, log=log, notify=notify, should_stop=stop_requested)

    # ---- pre-flight: right account?
    try:
        me = client.get_me()
    except FatalStop as e:
        out(f"STOPPED: {e}")
        return 2
    uid, uname = str(me.get("id")), me.get("global_name") or me.get("username")
    out(f"Logged in as: {uname} (@{me.get('username')}, id {uid})")
    known = db.get_meta(conn, "user_id")
    if known and known != uid:
        out(f"REFUSING TO RUN: this database belongs to user id {known}, but the token is for {uid}.")
        return 1
    if not (args.yes and known == uid):
        if not common.confirm("Is this the account whose messages you want to delete? Type yes: ", "yes", input_fn):
            out("cancelled")
            return 1
        if not common.confirm(f"About to delete up to {in_scope:,} messages. Type DELETE to continue: ",
                              "DELETE", input_fn):
            out("cancelled")
            return 1
    db.set_meta(conn, "user_id", uid)
    db.set_meta(conn, "username", me.get("username"))
    conn.commit()

    total = in_scope if args.limit is None else min(in_scope, args.limit)
    st = Status(total, out)
    log({"event": "start", "scope": in_scope, "limit": args.limit, "user_id": uid})
    code = 0
    try:
        for ch in queue_channels(conn, args):
            if st.processed >= total:
                break
            cid = ch["channel_id"]
            seen = set()
            channel_closed = False
            while not channel_closed and st.processed < total:
                batch = queue_batch(conn, args, cid)
                if not batch:
                    break
                for mid in batch:
                    if st.processed >= total:
                        break
                    if mid in seen:
                        raise RuntimeError(f"message {mid} still pending after processing (bug)")
                    seen.add(mid)
                    if stop_requested():
                        raise StopRequested()
                    if not still_eligible(conn, cid):
                        channel_closed = True
                        break
                    res = client.delete_message(cid, mid)
                    if res.decision == "ok":
                        record(conn, mid, "deleted", res); st.counts["deleted"] += 1
                    elif res.decision == "gone":
                        record(conn, mid, "gone", res); st.counts["gone"] += 1
                    elif res.decision == "skipped_system":
                        record(conn, mid, "skipped_system", res); st.counts["skipped_system"] += 1
                    elif res.decision == "channel":
                        record(conn, mid, "blocked", res)
                        close_channel(conn, cid, res.info, res)
                        st.counts["blocked_channels"] += 1
                        channel_closed = True
                    else:
                        record(conn, mid, "error", res); st.counts["error"] += 1
                    conn.commit()                       # after every single message
                    st.processed += 1
                    st.show(client.delay)
                    if channel_closed:
                        out("")
                        out(f"channel {common.label(ch)} ({cid}) marked {res.info} "
                            f"(HTTP {res.status}, code {res.code}); skipping its remaining messages")
                    client.pace()
                    if channel_closed:
                        break
            mark_done_if_empty(conn, cid)
            conn.commit()
    except StopRequested:
        out("")
        out(f"STOP file found: stopped cleanly. Delete {config.STOP_FILE} and run again to resume.")
        code = 3
    except FatalStop as e:
        out("")
        out(f"STOPPED: {e}")
        out("Fix the cause (new token / verify in the app / captcha), then run again to resume.")
        code = 2
    except KeyboardInterrupt:
        out("")
        out("Interrupted: progress saved. Run again to resume.")
        code = 130
    finally:
        conn.commit()
        st.show(client.delay, force=True)
        out("")
        log({"event": "end", "exit": code, **st.counts, "requests": client.stats.get("requests", 0)})
        out(f"run log: {log.path}")
    return code


if __name__ == "__main__":
    sys.exit(main())
