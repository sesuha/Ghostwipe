import json
import shutil

from tests.helpers import FIXTURES, Capture, TempProject

import common
import ingest
from tests.fixtures import make_fixtures as mf


class TestIngestJson(TempProject):
    def test_json_package_counts_and_validator(self):
        out = Capture()
        rc = ingest.ingest(FIXTURES / "pkg_json", self.db_path, expect_channels=8, expect_messages=42, out=out)
        self.assertEqual(rc, 0, out.text)
        self.assertIn("VALIDATION PASSED", out.text)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM channels").fetchone()[0], 8)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 42)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM channels WHERE selected=1").fetchone()[0], 0,
                         "ingest must never select anything")
        c.close()

    def test_kinds_and_names(self):
        self.ingest_fixture()
        c = self.conn()
        rows = {r["channel_id"]: r for r in c.execute("SELECT * FROM channels")}
        self.assertEqual(rows[mf.DM_ALICE]["kind"], "dm")
        self.assertEqual(rows[mf.DM_ALICE]["name"], "Direct Message with alice#0")
        self.assertEqual(rows[mf.DM_BOB]["kind"], "dm")            # int type 1
        self.assertEqual(rows[mf.GDM]["kind"], "group_dm")
        self.assertEqual(rows[mf.G_GENERAL]["kind"], "guild")
        self.assertEqual(rows[mf.G_GENERAL]["guild_name"], "BRACU CSE")
        self.assertEqual(rows[mf.G_MEMES]["kind"], "guild")         # int type 0 + guild
        self.assertEqual(rows[mf.THREAD]["kind"], "thread")
        self.assertEqual(rows[mf.THREAD]["guild_id"], mf.GUILD)
        self.assertEqual(rows[mf.NOMETA]["kind"], "unknown")        # no channel.json
        self.assertEqual(rows[mf.NOMETA]["name"], f"Unknown DM ({mf.NOMETA})")
        # catalog numbers are unique and ordered dm -> group_dm -> thread -> guild -> unknown
        order = [r["kind"] for r in c.execute("SELECT kind FROM channels ORDER BY num")]
        self.assertEqual(order, sorted(order, key=common.KINDS.index))
        c.close()

    def test_ids_exact_strings(self):
        self.ingest_fixture()
        src = json.loads((FIXTURES / "pkg_json/messages" / f"c{mf.DM_ALICE}" / "messages.json").read_text("utf-8"))
        c = self.conn()
        ids = {r[0] for r in c.execute("SELECT message_id FROM messages WHERE channel_id=?", (mf.DM_ALICE,))}
        self.assertEqual(ids, {str(r["ID"]) for r in src})
        c.close()

    def test_reingest_is_idempotent_and_keeps_selection(self):
        self.ingest_fixture()
        c = self.conn()
        c.execute("UPDATE channels SET selected=1, status='done' WHERE channel_id=?", (mf.DM_ALICE,))
        c.execute("UPDATE messages SET status='deleted' WHERE channel_id=?", (mf.DM_ALICE,))
        nums = dict(c.execute("SELECT channel_id, num FROM channels").fetchall())
        c.commit(); c.close()
        out = Capture()
        self.assertEqual(ingest.ingest(FIXTURES / "pkg_json", self.db_path, out=out), 0)
        self.assertIn("new: 0   already present: 42", out.text)
        c = self.conn()
        r = c.execute("SELECT * FROM channels WHERE channel_id=?", (mf.DM_ALICE,)).fetchone()
        self.assertEqual((r["selected"], r["status"]), (1, "done"))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages WHERE status='deleted'").fetchone()[0], 12)
        self.assertEqual(nums, dict(c.execute("SELECT channel_id, num FROM channels").fetchall()))
        c.close()

    def test_newer_package_adds_only_new_ids(self):
        self.ingest_fixture()
        pkg = self.tmp / "pkg2"
        shutil.copytree(FIXTURES / "pkg_json", pkg)
        f = pkg / "messages" / f"c{mf.DM_ALICE}" / "messages.json"
        rows = json.loads(f.read_text("utf-8"))
        rows.append({"ID": 999999999999999999, "Timestamp": "2026-01-01 00:00:00", "Contents": "new"})
        f.write_text(json.dumps(rows), encoding="utf-8")
        out = Capture()
        self.assertEqual(ingest.ingest(pkg, self.db_path, out=out), 0)
        self.assertIn("new: 1   already present: 42", out.text)

    def test_expect_mismatch_fails_and_writes_nothing(self):
        out = Capture()
        rc = ingest.ingest(FIXTURES / "pkg_json", self.db_path, expect_messages=41, out=out)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out.text)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        c.close()

    def test_point_at_messages_folder_directly(self):
        out = Capture()
        self.assertEqual(ingest.ingest(FIXTURES / "pkg_json" / "messages", self.db_path, out=out), 0)


class TestIngestCsv(TempProject):
    def test_csv_capital_folder_bom_tricky_contents(self):
        out = Capture()
        rc = ingest.ingest(FIXTURES / "pkg_csv", self.db_path, expect_channels=1, expect_messages=6, out=out)
        self.assertEqual(rc, 0, out.text)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 6)
        r = c.execute("SELECT * FROM channels").fetchone()
        self.assertEqual((r["kind"], r["name"], r["guild_name"]), ("guild", "chat", "Old Server"))
        c.close()


class TestIngestBad(TempProject):
    def test_folder_id_mismatch_aborts(self):
        with self.assertRaises(ingest.IngestError) as e:
            ingest.ingest(FIXTURES / "bad_mismatch", self.db_path, out=Capture())
        self.assertIn("!=", str(e.exception))
        self.assertEqual(ingest.main(["--db", self.db_path, str(FIXTURES / "bad_mismatch")]), 2)

    def test_bad_rows_rejected_nonzero_nothing_written(self):
        out = Capture()
        rc = ingest.ingest(FIXTURES / "bad_rows", self.db_path, out=out)
        self.assertEqual(rc, 1)
        self.assertIn("rejected", out.text)
        self.assertIn("row without ID", out.text)
        self.assertIn("'abc'", out.text)
        self.assertIn("1.2e+17", out.text)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        c.close()

    def test_no_messages_folder(self):
        (self.tmp / "empty").mkdir()
        with self.assertRaises(ingest.IngestError):
            ingest.ingest(self.tmp / "empty", self.db_path, out=Capture())


class TestNormId(TempProject):
    def test_norm_id(self):
        self.assertEqual(common.norm_id(" 300000000000000001 "), "300000000000000001")
        self.assertEqual(common.norm_id(300000000000000001), "300000000000000001")
        for bad in ("abc", "1_000000000000000000", "+300000000000000001", 3.0e17, "12", None, True, "１２３"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                common.norm_id(bad)


class TestManual(TempProject):
    def test_manual_ingest(self):
        p = self.tmp / "ids.txt"
        p.write_text("# test ids\n300000000000000901\n\n300000000000000902  # second\n", encoding="utf-8")
        out = Capture()
        self.assertEqual(ingest.ingest_manual(p, "300000000000000900", kind="guild", db_path=self.db_path, out=out), 0)
        self.assertIn("2 ids read, 2 new", out.text)
        p.write_text("300000000000000903\nnot-an-id\n", encoding="utf-8")
        self.assertEqual(ingest.ingest_manual(p, "300000000000000900", db_path=self.db_path, out=Capture()), 1)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        c.close()
