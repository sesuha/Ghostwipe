"""Rung 1: selection behaviour (Phase 5.0)."""
from pathlib import Path

from tests.helpers import Capture, Inputs, TempProject

import selection
from tests.fixtures import make_fixtures as mf


class SelBase(TempProject):
    def setUp(self):
        super().setUp()
        self.ingest_fixture()

    def sel(self, *argv, inputs=()):
        out = Capture()
        rc = selection.main(["--db", self.db_path, *argv], out=out, input_fn=Inputs(*inputs))
        return rc, out

    def selected(self):
        c = self.conn()
        try:
            return {r[0] for r in c.execute("SELECT channel_id FROM channels WHERE selected=1")}
        finally:
            c.close()

    def num(self, cid):
        c = self.conn()
        try:
            return c.execute("SELECT num FROM channels WHERE channel_id=?", (cid,)).fetchone()[0]
        finally:
            c.close()


class TestSelection(SelBase):
    def test_list_shows_all_and_totals_match_ingest(self):
        rc, out = self.sel("list")
        self.assertEqual(rc, 0)
        self.assertIn("8 conversations, 42 messages", out.text)
        for name in ("Direct Message with alice#0", "project-gang", "#general", "#memes",
                     "lab-report-help (thread)", "Other Server"):
            self.assertIn(name, out.text)

    def test_list_filters(self):
        _, out = self.sel("list", "--kind", "dm")
        self.assertIn("2 conversations", out.text)
        _, out = self.sel("list", "--server", "bracu")
        self.assertIn("3 conversations", out.text)
        _, out = self.sel("list", "--search", "alice")
        self.assertIn("1 conversations", out.text)

    def test_add_numbers_and_ranges(self):
        a, b = self.num(mf.DM_ALICE), self.num(mf.GDM)
        rc, _ = self.sel("add", str(a), f"{b}-{b}")
        self.assertEqual(rc, 0)
        self.assertEqual(self.selected(), {mf.DM_ALICE, mf.GDM})

    def test_add_bad_number(self):
        with self.assertRaises(SystemExit):
            self.sel("add", "999")
        self.assertEqual(self.selected(), set())

    def test_search_requires_confirmation(self):
        rc, _ = self.sel("add", "--search", "alice", inputs=("n",))
        self.assertEqual(rc, 1)
        self.assertEqual(self.selected(), set())
        rc, _ = self.sel("add", "--search", "alice", inputs=("y",))
        self.assertEqual(self.selected(), {mf.DM_ALICE})

    def test_server_selects_all_its_channels_and_threads_only(self):
        rc, _ = self.sel("add", "--server", "BRACU CSE")      # exact match: no prompt
        self.assertEqual(rc, 0)
        self.assertEqual(self.selected(), {mf.G_GENERAL, mf.G_MEMES, mf.THREAD})

    def test_server_id(self):
        self.sel("add", "--server-id", mf.GUILD2)
        self.assertEqual(self.selected(), {mf.OTHER_GENERAL})

    def test_server_substring_ambiguous(self):
        rc, out = self.sel("add", "--server", "server")      # substring of one server -> asks first
        self.assertEqual(rc, 1)                                 # declined (no input)
        self.assertEqual(self.selected(), set())
        self.sel("add", "--server", "server", inputs=("y",))
        self.assertEqual(self.selected(), {mf.OTHER_GENERAL})
        # "e" matches both servers -> ambiguous
        with self.assertRaises(SystemExit):
            self.sel("add", "--server", "e")

    def test_channel_id(self):
        self.sel("add", "--channel-id", mf.G_MEMES)
        self.assertEqual(self.selected(), {mf.G_MEMES})

    def test_kind_alone_and_as_filter(self):
        self.sel("add", "--kind", "dm", inputs=("y",))
        self.assertEqual(self.selected(), {mf.DM_ALICE, mf.DM_BOB})
        self.sel("clear")
        self.sel("add", "--server", "BRACU CSE", "--kind", "thread")
        self.assertEqual(self.selected(), {mf.THREAD})

    def test_all_requires_typed_ALL_then_remove(self):
        rc, _ = self.sel("add", "--all", "--yes", inputs=("yes",))
        self.assertEqual(rc, 1)
        self.assertEqual(self.selected(), set())
        self.sel("add", "--all", inputs=("ALL",))
        self.assertEqual(len(self.selected()), 8)
        self.sel("remove", str(self.num(mf.DM_BOB)), str(self.num(mf.G_MEMES)))
        self.assertEqual(len(self.selected()), 6)
        self.assertNotIn(mf.DM_BOB, self.selected())

    def test_nothing_specified(self):
        with self.assertRaises(SystemExit):
            self.sel("add")

    def test_clear(self):
        self.sel("add", "--server", "BRACU CSE")
        self.sel("clear")
        self.assertEqual(self.selected(), set())

    def test_show_with_date_filter(self):
        self.sel("add", "--channel-id", mf.G_GENERAL)
        # G_GENERAL: 9 messages every 90 days from 2020-01-15 -> 2020-01-15, 04-14, 07-13, 10-11, 2021-01-09 ...
        rc, out = self.sel("show", "--before", "2021-01-01")
        self.assertIn("SELECTED: 1 conversations, 9 messages, 4 to delete", out.text)
        self.assertIn("NOT selected: 7 conversations, 33 messages", out.text)
        _, out = self.sel("show", "--after", "2021-01-01")
        self.assertIn("5 to delete", out.text)

    def test_export_import_roundtrip(self):
        self.sel("add", "--channel-id", mf.DM_ALICE, "--channel-id", mf.THREAD)
        path = str(self.tmp / "sel.txt")
        self.sel("export", path)
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("Direct Message with alice", text)
        self.sel("clear")
        self.sel("import", path)
        self.assertEqual(self.selected(), {mf.DM_ALICE, mf.THREAD})
        self.sel("add", "--channel-id", mf.G_MEMES)
        self.sel("import", path, "--replace")
        self.assertEqual(self.selected(), {mf.DM_ALICE, mf.THREAD})

    def test_pick_helpers(self):
        c = self.conn()
        rows = selection.catalog(c)
        c.close()
        self.assertEqual(len(selection.filter_rows(rows, "alice")), 1)
        self.assertEqual(len(selection.filter_rows(rows, "")), 8)
        state = {r["channel_id"]: False for r in rows}
        selection.toggle_state(state, mf.DM_ALICE)
        self.assertTrue(state[mf.DM_ALICE])
