"""Phase 5.0: choose which conversations may be deleted.

(Named selection.py, not select.py: a select.py here would shadow Python's
built-in `select` module, which requests/urllib3 import.)

  python selection.py list   [--kind K] [--server S] [--search T] [--sort num|msgs|last|name] [--selected]
  python selection.py add    [NUMS/RANGES ...] [--search T] [--server S] [--server-id ID]
                             [--channel-id ID ...] [--kind K] [--all] [--yes]
  python selection.py remove (same arguments as add)
  python selection.py clear
  python selection.py show   [--before YYYY-MM-DD] [--after YYYY-MM-DD] [--kinds dm,guild]
  python selection.py export FILE
  python selection.py import FILE [--replace]
  python selection.py pick                     # interactive checklist (curses)

Selectors (numbers, --search, --server, --server-id, --channel-id, --all) are
combined as a union. --kind on its own selects that kind; together with other
selectors it narrows them.
"""
import argparse
import sys

import common
import db

CATALOG_SQL = """
SELECT c.*, COUNT(m.message_id) AS msgs,
       COALESCE(SUM(m.status = 'pending'), 0) AS pending,
       COALESCE(SUM(m.status IN ('deleted', 'gone')), 0) AS removed,
       MIN(CAST(m.message_id AS INTEGER)) AS first_id,
       MAX(CAST(m.message_id AS INTEGER)) AS last_id
FROM channels c LEFT JOIN messages m ON m.channel_id = c.channel_id
{where}
GROUP BY c.channel_id
ORDER BY c.num
"""


def catalog(conn, where="", params=()):
    return conn.execute(CATALOG_SQL.format(where=where), params).fetchall()


def _trunc(s, n):
    s = s or "-"
    return s if len(s) <= n else s[: n - 1] + "~"


def print_catalog(rows, out=print):
    out(f"{'#':>4} {'SEL':3} {'KIND':8} {'SERVER':18} {'CONVERSATION':34} {'MSGS':>7} "
        f"{'LEFT':>7} {'FIRST':10} {'LAST':10} {'STATUS'}")
    for r in rows:
        out(f"{r['num']:>4} {'[x]' if r['selected'] else '[ ]':3} {r['kind']:8} "
            f"{_trunc(r['guild_name'], 18):18} {_trunc(common.label(r), 34):34} "
            f"{r['msgs']:>7,} {r['pending']:>7,} {common.snowflake_date(r['first_id']):10} "
            f"{common.snowflake_date(r['last_id']):10} {r['status']}")
    out(f"{len(rows)} conversations, {sum(r['msgs'] for r in rows):,} messages "
        f"({sum(r['pending'] for r in rows):,} still pending). LEFT = pending.")


def cmd_list(conn, a, out=print):
    where, params = [], []
    if a.kind:
        where.append("c.kind = ?"); params.append(a.kind)
    if a.server:
        where.append("LOWER(c.guild_name) LIKE ?"); params.append(f"%{a.server.lower()}%")
    if a.search:
        where.append("(LOWER(c.name) LIKE ? OR LOWER(c.guild_name) LIKE ? OR c.recipients LIKE ? OR c.channel_id = ?)")
        t = f"%{a.search.lower()}%"
        params += [t, t, t, a.search]
    if a.selected:
        where.append("c.selected = 1")
    rows = catalog(conn, ("WHERE " + " AND ".join(where)) if where else "", params)
    key = {"num": lambda r: r["num"], "msgs": lambda r: -r["msgs"],
           "last": lambda r: -(r["last_id"] or 0), "name": lambda r: common.label(r).lower()}[a.sort]
    print_catalog(sorted(rows, key=key), out)
    return 0


# ------------------------------------------------------------------ targeting

def _parse_nums(tokens):
    nums = set()
    for tok in tokens:
        for part in tok.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                lo, hi = part.split("-", 1)
                if not (lo.isdigit() and hi.isdigit()) or int(lo) > int(hi):
                    raise SystemExit(f"bad range {part!r}")
                nums.update(range(int(lo), int(hi) + 1))
            elif part.isdigit():
                nums.add(int(part))
            else:
                raise SystemExit(f"bad number {part!r}")
    return nums


def resolve(conn, a, out=print):
    """Return (rows, needs_confirm, is_all)."""
    every = {r["channel_id"]: r for r in catalog(conn)}
    chosen, needs_confirm = {}, False
    has_selector = False

    if a.nums:
        has_selector = True
        nums = _parse_nums(a.nums)
        by_num = {r["num"]: r for r in every.values()}
        missing = sorted(n for n in nums if n not in by_num)
        if missing:
            raise SystemExit(f"no conversation numbered {missing} (see: python selection.py list)")
        chosen.update({by_num[n]["channel_id"]: by_num[n] for n in nums})
    for cid in a.channel_id or []:
        has_selector = True
        cid = common.norm_id(cid)
        if cid not in every:
            raise SystemExit(f"channel {cid} is not in the database")
        chosen[cid] = every[cid]
    if a.server_id:
        has_selector = True
        gid = common.norm_id(a.server_id)
        hits = [r for r in every.values() if r["guild_id"] == gid]
        if not hits:
            raise SystemExit(f"no channels for server id {gid}")
        chosen.update({r["channel_id"]: r for r in hits})
    if a.server:
        has_selector = True
        exact = [r for r in every.values() if (r["guild_name"] or "").lower() == a.server.lower()]
        if exact:
            hits = exact
        else:
            hits = [r for r in every.values() if a.server.lower() in (r["guild_name"] or "").lower()]
            names = sorted({r["guild_name"] for r in hits})
            if len(names) > 1:
                raise SystemExit(f"--server {a.server!r} matches several servers: {names}. "
                                 "Use the exact name or --server-id.")
            needs_confirm = True
        if not hits:
            raise SystemExit(f"no server matching {a.server!r}")
        chosen.update({r["channel_id"]: r for r in hits})
    if a.search:
        has_selector = True
        t = a.search.lower()
        hits = [r for r in every.values()
                if t in (r["name"] or "").lower() or t in (r["guild_name"] or "").lower()
                or t in (r["recipients"] or "") or r["channel_id"] == a.search]
        if not hits:
            raise SystemExit(f"nothing matches {a.search!r}")
        chosen.update({r["channel_id"]: r for r in hits})
        needs_confirm = True
    if a.all:
        has_selector = True
        chosen.update(every)
        needs_confirm = True
    if a.kind:
        if has_selector:
            chosen = {k: r for k, r in chosen.items() if r["kind"] == a.kind}
        else:
            chosen = {k: r for k, r in every.items() if r["kind"] == a.kind}
            needs_confirm = True
    elif not has_selector:
        raise SystemExit("nothing specified: give numbers, --search, --server, --server-id, "
                         "--channel-id, --kind or --all")
    rows = sorted(chosen.values(), key=lambda r: r["num"])
    return rows, needs_confirm, bool(a.all)


def _set_selected(conn, rows, value):
    conn.executemany("UPDATE channels SET selected=? WHERE channel_id=?",
                     [(value, r["channel_id"]) for r in rows])
    conn.commit()


def cmd_add(conn, a, out=print, input_fn=input):
    rows, needs_confirm, is_all = resolve(conn, a, out)
    if not rows:
        out("nothing matched; selection unchanged")
        return 1
    out(f"To ADD to the selection ({len(rows)} conversations, {sum(r['msgs'] for r in rows):,} messages):")
    for r in rows:
        out(f"  {r['num']:>4} {r['kind']:8} {_trunc(r['guild_name'], 18):18} {common.label(r)}  ({r['msgs']:,})")
    if is_all:
        if not common.confirm("This selects EVERY conversation. Type ALL to confirm: ", "ALL", input_fn):
            out("cancelled; selection unchanged")
            return 1
    elif needs_confirm and not a.yes:
        if not common.confirm("Add these? [y/N] ", "y", input_fn):
            out("cancelled; selection unchanged")
            return 1
    _set_selected(conn, rows, 1)
    out(f"added {len(rows)}. Review with: python selection.py show")
    return 0


def cmd_remove(conn, a, out=print, input_fn=input):
    rows, _, _ = resolve(conn, a, out)
    _set_selected(conn, rows, 0)
    for r in rows:
        out(f"  removed {r['num']:>4} {common.label(r)}")
    out(f"removed {len(rows)} from the selection")
    return 0


def cmd_clear(conn, a, out=print):
    n = conn.execute("UPDATE channels SET selected=0 WHERE selected=1").rowcount
    conn.commit()
    out(f"cleared selection ({n} conversations unselected)")
    return 0


# ------------------------------------------------------------------ show

def summary(conn, before=None, after=None, kinds=None, out=print):
    """Print what is selected; return (n_selected_channels, pending_in_scope)."""
    clauses, params = common.date_filter_sql(before, after)
    in_scope = " AND ".join(["m.status = 'pending'"] + clauses)
    rows = conn.execute(
        f"""SELECT c.*, COUNT(m.message_id) AS msgs,
                   COALESCE(SUM(m.status = 'pending'), 0) AS pending,
                   COALESCE(SUM({in_scope}), 0) AS scope
            FROM channels c LEFT JOIN messages m ON m.channel_id = c.channel_id
            GROUP BY c.channel_id ORDER BY {common.KIND_ORDER_SQL}, c.num""", params).fetchall()
    sel = [r for r in rows if r["selected"] and (not kinds or r["kind"] in kinds)]
    excluded_kind = [r for r in rows if r["selected"] and kinds and r["kind"] not in kinds]
    rest = [r for r in rows if not r["selected"]]
    scope_total = sum(r["scope"] for r in sel if r["status"] not in db.CLOSED_CHANNEL_STATES)
    flt = []
    if before:
        flt.append(f"before {before}")
    if after:
        flt.append(f"on/after {after}")
    out(f"SELECTED: {len(sel)} conversations, {sum(r['msgs'] for r in sel):,} messages, "
        f"{scope_total:,} to delete" + (f" (date filter: {', '.join(flt)} UTC)" if flt else ""))
    for r in sel:
        extra = ""
        if r["status"] in db.CLOSED_CHANNEL_STATES:
            extra = f"  [channel {r['status']}: skipped]"
        elif flt:
            extra = f"  (pending {r['pending']:,}, in date filter {r['scope']:,})"
        out(f"  {r['num']:>4} {r['kind']:8} {_trunc(r['guild_name'], 18):18} "
            f"{_trunc(common.label(r), 34):34} {r['msgs']:>7,} total {r['pending']:>7,} pending{extra}")
    if excluded_kind:
        out(f"  (+{len(excluded_kind)} selected conversations skipped by --kinds)")
    out(f"NOT selected: {len(rest)} conversations, {sum(r['msgs'] for r in rest):,} messages "
        "(will not be touched)")
    return len(sel), scope_total


def cmd_show(conn, a, out=print):
    summary(conn, a.before, a.after, common.parse_kinds(a.kinds), out)
    return 0


# ------------------------------------------------------------------ export / import

def cmd_export(conn, a, out=print):
    rows = conn.execute("SELECT * FROM channels WHERE selected=1 ORDER BY num").fetchall()
    with open(a.file, "w", encoding="utf-8", newline="\n") as f:
        f.write("# discord-cleaner selection: one channel id per line\n")
        for r in rows:
            f.write(f"{r['channel_id']}  # {r['kind']} | {r['guild_name'] or '-'} | {common.label(r)}\n")
    out(f"exported {len(rows)} channel ids to {a.file}")
    return 0


def cmd_import(conn, a, out=print):
    ids, bad = [], []
    with open(a.file, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            s = line.split("#", 1)[0].strip()
            if not s:
                continue
            try:
                ids.append(common.norm_id(s))
            except ValueError:
                bad.append((n, s))
    if bad:
        raise SystemExit(f"bad lines in {a.file}: {bad[:10]}")
    known = {r["channel_id"] for r in conn.execute("SELECT channel_id FROM channels")}
    missing = [i for i in ids if i not in known]
    if a.replace:
        conn.execute("UPDATE channels SET selected=0")
    conn.executemany("UPDATE channels SET selected=1 WHERE channel_id=?", [(i,) for i in ids if i in known])
    conn.commit()
    out(f"imported {len(ids) - len(missing)} channel ids" + (" (replaced previous selection)" if a.replace else ""))
    if missing:
        out(f"WARNING: {len(missing)} ids not in the database were ignored: {missing[:10]}")
    return 0


# ------------------------------------------------------------------ pick (curses)

def toggle_state(state, cid):
    state[cid] = not state[cid]
    return state


def filter_rows(rows, query):
    q = (query or "").lower()
    if not q:
        return list(rows)
    return [r for r in rows if q in common.label(r).lower() or q in (r["guild_name"] or "").lower()
            or q in r["kind"]]


def _pick_ui(stdscr, rows, state):
    import curses
    curses.curs_set(0)
    query, cur, top = "", 0, 0
    while True:
        view = filter_rows(rows, query)
        h, w = stdscr.getmaxyx()
        body = max(1, h - 3)
        cur = max(0, min(cur, len(view) - 1))
        top = min(max(top, cur - body + 1), cur) if view else 0
        stdscr.erase()
        n_sel = sum(state.values())
        head = f" space=toggle  /=search  a=toggle all shown  enter=save  q=cancel   selected: {n_sel}"
        stdscr.addnstr(0, 0, head, w - 1, curses.A_REVERSE)
        for i, r in enumerate(view[top: top + body]):
            idx = top + i
            mark = "[x]" if state[r["channel_id"]] else "[ ]"
            line = (f"{mark} {r['num']:>4} {r['kind']:8} {_trunc(r['guild_name'], 16):16} "
                    f"{common.label(r)}  ({r['msgs']:,})")
            stdscr.addnstr(1 + i, 0, line, w - 1, curses.A_STANDOUT if idx == cur else 0)
        stdscr.addnstr(h - 1, 0, f" filter: {query or '(none)'}   {len(view)} shown", w - 1)
        stdscr.refresh()
        k = stdscr.getch()
        if k in (ord("q"), 27):
            return None
        if k in (10, 13, curses.KEY_ENTER):
            return state
        if k in (curses.KEY_UP, ord("k")):
            cur -= 1
        elif k in (curses.KEY_DOWN, ord("j")):
            cur += 1
        elif k == curses.KEY_PPAGE:
            cur -= body
        elif k == curses.KEY_NPAGE:
            cur += body
        elif k == ord(" ") and view:
            toggle_state(state, view[cur]["channel_id"])
        elif k == ord("a") and view:
            target = not all(state[r["channel_id"]] for r in view)
            for r in view:
                state[r["channel_id"]] = target
        elif k == ord("/"):
            curses.echo(); curses.curs_set(1)
            stdscr.addnstr(h - 1, 0, " search: " + " " * (w - 12), w - 1)
            stdscr.move(h - 1, 9)
            query = stdscr.getstr(h - 1, 9, 60).decode("utf-8", "replace").strip()
            curses.noecho(); curses.curs_set(0)
            cur = top = 0


def cmd_pick(conn, a, out=print):
    try:
        import curses
    except ImportError:
        out("interactive mode needs curses. On Windows: pip install windows-curses, "
            "or use the numbered add/remove commands.")
        return 1
    rows = catalog(conn)
    state = {r["channel_id"]: bool(r["selected"]) for r in rows}
    result = curses.wrapper(_pick_ui, rows, dict(state))
    if result is None:
        out("cancelled; selection unchanged")
        return 0
    conn.executemany("UPDATE channels SET selected=? WHERE channel_id=?",
                     [(int(v), k) for k, v in result.items()])
    conn.commit()
    out(f"saved: {sum(result.values())} conversations selected")
    summary(conn, out=out)
    return 0


# ------------------------------------------------------------------ CLI

def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("list")
    sp.add_argument("--kind", choices=common.KINDS)
    sp.add_argument("--server")
    sp.add_argument("--search")
    sp.add_argument("--sort", choices=("num", "msgs", "last", "name"), default="num")
    sp.add_argument("--selected", action="store_true")

    for name in ("add", "remove"):
        sp = sub.add_parser(name)
        sp.add_argument("nums", nargs="*", help="catalog numbers or ranges, e.g. 1 3 5-7")
        sp.add_argument("--search")
        sp.add_argument("--server")
        sp.add_argument("--server-id")
        sp.add_argument("--channel-id", action="append")
        sp.add_argument("--kind", choices=common.KINDS)
        sp.add_argument("--all", action="store_true")
        sp.add_argument("--yes", action="store_true", help="skip the y/N prompt (not the ALL prompt)")

    sub.add_parser("clear")
    sp = sub.add_parser("show")
    sp.add_argument("--before")
    sp.add_argument("--after")
    sp.add_argument("--kinds")
    sp = sub.add_parser("export")
    sp.add_argument("file")
    sp = sub.add_parser("import")
    sp.add_argument("file")
    sp.add_argument("--replace", action="store_true", help="clear the current selection first")
    sub.add_parser("pick")
    return p


def main(argv=None, out=print, input_fn=input):
    common.fix_console()
    a = build_parser().parse_args(argv)
    conn = db.connect(a.db)
    try:
        if a.cmd == "list":
            return cmd_list(conn, a, out)
        if a.cmd == "add":
            return cmd_add(conn, a, out, input_fn)
        if a.cmd == "remove":
            return cmd_remove(conn, a, out, input_fn)
        if a.cmd == "clear":
            return cmd_clear(conn, a, out)
        if a.cmd == "show":
            return cmd_show(conn, a, out)
        if a.cmd == "export":
            return cmd_export(conn, a, out)
        if a.cmd == "import":
            return cmd_import(conn, a, out)
        if a.cmd == "pick":
            return cmd_pick(conn, a, out)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
