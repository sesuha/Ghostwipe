"""Generate fake Discord data packages for tests.

  python tests/fixtures/make_fixtures.py            # (re)writes the small static fixtures
  python tests/fixtures/make_fixtures.py --realistic OUT_DIR [--messages N]

Static fixtures (expected counts are asserted in tests/test_ingest.py):
  pkg_json/      lowercase messages/, JSON variant, int and string IDs, all kinds,
                 a folder without channel.json, index.json labels
  pkg_csv/       Messages/ (capital), CSV with commas/newlines/quotes/emoji, BOM
  bad_mismatch/  folder name id != channel.json id   -> ingest must abort
  bad_rows/      a row with a non-numeric id and a float id -> rejected, exit non-zero
"""
import argparse
import csv
import datetime as dt
import io
import json
import random
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
EPOCH_MS = 1420070400000
ME = "100000000000000001"


def snowflake(date, inc=0):
    ms = int(date.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    return ((ms - EPOCH_MS) << 22) | (inc & 0xFFF)


def write_json(path, obj, bom=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, indent=1)
    path.write_text(("﻿" if bom else "") + data, encoding="utf-8")


def msgs(start, n, id_as=int, step_h=7):
    out = []
    for i in range(n):
        t = start + dt.timedelta(hours=step_h * i)
        sid = snowflake(t, i)
        out.append({"ID": id_as(sid), "Timestamp": t.strftime("%Y-%m-%d %H:%M:%S"),
                    "Contents": f"message {i}", "Attachments": ""})
    return out


# channel ids
DM_ALICE = "300000000000000001"
DM_BOB = "300000000000000002"
GDM = "300000000000000003"
G_GENERAL = "300000000000000004"
G_MEMES = "300000000000000005"
THREAD = "300000000000000006"
NOMETA = "300000000000000007"
OTHER_GENERAL = "300000000000000008"
GUILD = "400000000000000001"
GUILD2 = "400000000000000002"


def make_pkg_json(root):
    m = root / "messages"
    write_json(m / "index.json", {
        DM_ALICE: "Direct Message with alice#0", DM_BOB: "Direct Message with bob#0",
        GDM: "project-gang", G_GENERAL: "general in BRACU CSE", G_MEMES: "memes in BRACU CSE",
        THREAD: "lab-report-help in BRACU CSE", NOMETA: None, OTHER_GENERAL: "general in Other Server"})
    d = dt.datetime(2019, 3, 2)
    write_json(m / f"c{DM_ALICE}" / "channel.json", {"id": DM_ALICE, "type": "DM", "recipients": [ME, "200000000000000001"]})
    write_json(m / f"c{DM_ALICE}" / "messages.json", msgs(d, 12))
    # string IDs, int type
    write_json(m / f"c{DM_BOB}" / "channel.json", {"id": int(DM_BOB), "type": 1, "recipients": [ME, "200000000000000002"]})
    write_json(m / f"c{DM_BOB}" / "messages.json", msgs(dt.datetime(2021, 7, 11), 5, id_as=str))
    write_json(m / f"c{GDM}" / "channel.json", {"id": GDM, "type": "GROUP_DM", "name": "project-gang",
                                               "recipients": [ME, "200000000000000001", "200000000000000002"]})
    write_json(m / f"c{GDM}" / "messages.json", msgs(dt.datetime(2022, 2, 19), 6))
    write_json(m / f"c{G_GENERAL}" / "channel.json", {"id": G_GENERAL, "type": "GUILD_TEXT", "name": "general",
                                                     "guild": {"id": GUILD, "name": "BRACU CSE"}})
    write_json(m / f"c{G_GENERAL}" / "messages.json", msgs(dt.datetime(2020, 1, 15), 9, step_h=24 * 90))
    write_json(m / f"c{G_MEMES}" / "channel.json", {"id": G_MEMES, "type": 0, "name": "memes",
                                                   "guild": {"id": GUILD, "name": "BRACU CSE"}})
    write_json(m / f"c{G_MEMES}" / "messages.json", msgs(dt.datetime(2020, 2, 1), 4))
    write_json(m / f"c{THREAD}" / "channel.json", {"id": THREAD, "type": "PUBLIC_THREAD", "name": "lab-report-help",
                                                  "guild": {"id": GUILD, "name": "BRACU CSE"}})
    write_json(m / f"c{THREAD}" / "messages.json", msgs(dt.datetime(2025, 4, 3), 3))
    # no channel.json: id from folder, label from index (None) -> fallback
    write_json(m / f"c{NOMETA}" / "messages.json", msgs(dt.datetime(2023, 5, 5), 2))
    write_json(m / f"c{OTHER_GENERAL}" / "channel.json", {"id": OTHER_GENERAL, "type": "GUILD_TEXT", "name": "general",
                                                         "guild": {"id": GUILD2, "name": "Other Server"}})
    write_json(m / f"c{OTHER_GENERAL}" / "messages.json", msgs(dt.datetime(2024, 1, 1), 1))
    return {"channels": 8, "messages": 12 + 5 + 6 + 9 + 4 + 3 + 2 + 1}


CSV_CH = "300000000000000101"


def make_pkg_csv(root):
    m = root / "Messages"
    write_json(m / "index.json", {CSV_CH: "chat in Old Server"}, bom=True)
    write_json(m / f"c{CSV_CH}" / "channel.json", {"id": CSV_CH, "type": 0, "name": "chat",
                                                  "guild": {"id": "400000000000000101", "name": "Old Server"}}, bom=True)
    rows = [
        (snowflake(dt.datetime(2018, 1, 1), 1), "2018-01-01 00:00:00", "plain", ""),
        (snowflake(dt.datetime(2018, 1, 2), 2), "2018-01-02 00:00:00", "comma, inside, text", ""),
        (snowflake(dt.datetime(2018, 1, 3), 3), "2018-01-03 00:00:00", "multi\nline\r\nmessage", ""),
        (snowflake(dt.datetime(2018, 1, 4), 4), "2018-01-04 00:00:00", 'she said "hi", ok', "https://cdn/x.png"),
        (snowflake(dt.datetime(2018, 1, 5), 5), "2018-01-05 00:00:00", "emoji \U0001F600\U0001F44D unicode é", ""),
        (snowflake(dt.datetime(2018, 1, 6), 6), "2018-01-06 00:00:00", "", ""),
    ]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ID", "Timestamp", "Contents", "Attachments"])
    w.writerows(rows)
    p = m / f"c{CSV_CH}" / "messages.csv"
    p.write_bytes(b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"))
    return {"channels": 1, "messages": len(rows)}


def make_bad_mismatch(root):
    m = root / "messages"
    write_json(m / "c300000000000000201" / "channel.json", {"id": "300000000000000999", "type": "DM"})
    write_json(m / "c300000000000000201" / "messages.json", msgs(dt.datetime(2020, 1, 1), 2))


def make_bad_rows(root):
    m = root / "messages"
    write_json(m / "c300000000000000301" / "channel.json", {"id": "300000000000000301", "type": "DM"})
    rows = msgs(dt.datetime(2020, 1, 1), 3)
    rows.append({"ID": "abc", "Timestamp": "2020-01-01 00:00:00", "Contents": "x"})
    rows.append({"Timestamp": "2020-01-01 00:00:00", "Contents": "no id"})
    write_json(m / "c300000000000000301" / "messages.json", rows)
    # float id (precision already lost) must be rejected; json.dumps writes it as 1.2e+17
    p = m / "c300000000000000301" / "messages.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data.append({"ID": 1.2e17, "Timestamp": "2020-01-01 00:00:00"})
    p.write_text(json.dumps(data), encoding="utf-8")


def make_realistic(root, n_messages=20000, seed=7):
    """A bigger package shaped like a real one, for dry-run / performance checks."""
    rng = random.Random(seed)
    m = root / "messages"
    index = {}
    chans = []
    base = 500000000000000000
    for i in range(12):
        chans.append((str(base + i), "DM", None, f"Direct Message with friend{i}#0"))
    for i in range(3):
        chans.append((str(base + 100 + i), "GROUP_DM", f"group-{i}", f"group-{i}"))
    for g in range(4):
        gname = f"Server {g}"
        for c in range(5):
            chans.append((str(base + 1000 + g * 10 + c), "GUILD_TEXT", f"chan-{c}", f"chan-{c} in {gname}", (str(600000000000000000 + g), gname)))
        chans.append((str(base + 2000 + g), "PUBLIC_THREAD", f"thread-{g}", f"thread-{g} in {gname}", (str(600000000000000000 + g), gname)))
    weights = [rng.random() ** 2 for _ in chans]
    tot_w = sum(weights)
    counts = [max(1, int(n_messages * w / tot_w)) for w in weights]
    counts[0] += n_messages - sum(counts)
    for ch, n in zip(chans, counts):
        cid, typ, name, idx = ch[:4]
        index[cid] = idx
        meta = {"id": cid, "type": typ}
        if name:
            meta["name"] = name
        if len(ch) > 4:
            meta["guild"] = {"id": ch[4][0], "name": ch[4][1]}
        if typ == "DM":
            meta["recipients"] = [ME, str(700000000000000000 + int(cid) % 1000)]
        write_json(m / f"c{cid}" / "channel.json", meta)
        start = dt.datetime(2017, 1, 1) + dt.timedelta(days=rng.randint(0, 2500))
        rows = []
        t = start
        for i in range(n):
            t += dt.timedelta(minutes=rng.randint(1, 2000))
            rows.append({"ID": snowflake(t, i), "Timestamp": t.strftime("%Y-%m-%d %H:%M:%S"),
                         "Contents": f"lorem {i}", "Attachments": ""})
        write_json(m / f"c{cid}" / "messages.json", rows)
    write_json(m / "index.json", index)
    return {"channels": len(chans), "messages": sum(counts)}


def make_static():
    for name in ("pkg_json", "pkg_csv", "bad_mismatch", "bad_rows"):
        shutil.rmtree(HERE / name, ignore_errors=True)
    print("pkg_json", make_pkg_json(HERE / "pkg_json"))
    print("pkg_csv", make_pkg_csv(HERE / "pkg_csv"))
    make_bad_mismatch(HERE / "bad_mismatch")
    make_bad_rows(HERE / "bad_rows")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--realistic")
    ap.add_argument("--messages", type=int, default=20000)
    a = ap.parse_args()
    if a.realistic:
        print(make_realistic(Path(a.realistic), a.messages))
    else:
        make_static()
