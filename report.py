"""Phase 7/9: progress and final summary. Safe to run while run.py is running.

  python report.py [--all-channels]
"""
import argparse
import sys

import common
import db

DONE_STATES = ("deleted", "gone", "skipped_system")


def counts(conn, where=""):
    rows = conn.execute(f"""SELECT m.status, COUNT(*) AS n FROM messages m
                            JOIN channels c ON c.channel_id = m.channel_id {where}
                            GROUP BY m.status ORDER BY n DESC""").fetchall()
    return {r["status"]: r["n"] for r in rows}


def report(conn, all_channels=False, out=print):
    every = counts(conn)
    sel = counts(conn, "WHERE c.selected = 1")
    n_sel = conn.execute("SELECT COUNT(*) FROM channels WHERE selected=1").fetchone()[0]
    n_ch = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
    user = db.get_meta(conn, "username")

    out(f"account: {user or '(no live run yet)'}   channels: {n_ch} ({n_sel} selected)")
    out(f"{'STATUS':16} {'SELECTED':>10} {'ALL':>10}")
    for s in ("pending", "deleted", "gone", "skipped_system", "blocked", "error", "excluded"):
        if every.get(s) or sel.get(s):
            out(f"{s:16} {sel.get(s, 0):>10,} {every.get(s, 0):>10,}")
    out(f"{'TOTAL':16} {sum(sel.values()):>10,} {sum(every.values()):>10,}")

    sel_total = sum(sel.values())
    done = sum(sel.get(s, 0) for s in DONE_STATES)
    if sel_total:
        out(f"selected conversations: {done:,}/{sel_total:,} resolved "
            f"({100 * done / sel_total:.1f}%), {sel.get('pending', 0):,} pending")

    closed = conn.execute("""SELECT c.*, COUNT(m.message_id) AS n FROM channels c
                             LEFT JOIN messages m ON m.channel_id=c.channel_id AND m.status='blocked'
                             WHERE c.status IN ('blocked','archived','gone')
                             GROUP BY c.channel_id ORDER BY c.status, c.guild_name, c.num""").fetchall()
    if closed:
        out("")
        out("Unreachable channels (Phase 8: rejoin / unarchive, then run.py --retry-channel ID):")
        for r in closed:
            out(f"  {r['status']:8} {r['channel_id']}  {r['kind']:8} server={r['guild_name'] or '-'} "
                f"(guild id {r['guild_id'] or '-'})  {common.label(r)}  {r['n']:,} msgs  [{r['note'] or ''}]")

    errs = conn.execute("""SELECT last_http, last_code, COUNT(*) AS n FROM messages WHERE status='error'
                           GROUP BY last_http, last_code ORDER BY n DESC""").fetchall()
    if errs:
        out("")
        out("Errors (re-queue with run.py --retry-errors):")
        for r in errs:
            out(f"  HTTP {r['last_http']} code {r['last_code']}: {r['n']:,}")

    left = conn.execute("""SELECT c.*, COUNT(*) AS n FROM messages m JOIN channels c ON c.channel_id=m.channel_id
                           WHERE c.selected=1 AND m.status='pending' GROUP BY c.channel_id
                           ORDER BY n DESC""").fetchall()
    if left:
        out("")
        out("Selected conversations with pending messages:")
        for r in left[:30]:
            out(f"  {r['num']:>4} {r['kind']:8} {common.label(r)}: {r['n']:,}")
        if len(left) > 30:
            out(f"  ... and {len(left) - 30} more")

    if all_channels:
        out("")
        out("Per channel:")
        for r in conn.execute("""SELECT c.*, SUM(m.status='deleted') d, SUM(m.status='gone') g,
                                        SUM(m.status='pending') p, COUNT(m.message_id) t
                                 FROM channels c LEFT JOIN messages m ON m.channel_id=c.channel_id
                                 GROUP BY c.channel_id ORDER BY c.num"""):
            out(f"  {r['num']:>4} {'[x]' if r['selected'] else '[ ]'} {r['status']:8} {common.label(r)[:40]:40} "
                f"deleted {r['d'] or 0:,} gone {r['g'] or 0:,} pending {r['p'] or 0:,} / {r['t']:,}")

    unexplained = sel.get("pending", 0) + sel.get("error", 0)
    out("")
    if sel_total and unexplained == 0:
        out("VERDICT: every selected message is deleted, gone, a system message, or in a listed unreachable channel.")
    elif sel_total:
        out(f"VERDICT: {unexplained:,} selected messages still pending/error.")
    return 0


def main(argv=None, out=print):
    common.fix_console()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--all-channels", action="store_true")
    p.add_argument("--db")
    a = p.parse_args(argv)
    conn = db.connect(a.db)
    try:
        return report(conn, a.all_channels, out)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
