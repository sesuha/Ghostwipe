"""Rung 1: runner with a fake client (no network)."""
import os
from pathlib import Path

from tests.helpers import Capture, Inputs, TempProject

import client as C
import run
from tests.fixtures import make_fixtures as mf

ME = {"id": "100000000000000001", "username": "tester"}


class FakeClient:
    """Decides per (channel, message) via a function; records every call."""
    def __init__(self, decide=None, me=ME, on_call=None):
        self.decide = decide or (lambda ch, m: C.Outcome("ok", status=204))
        self.calls = []
        self.me = me
        self.delay = 1.0
        self.stats = {}
        self.on_call = on_call

    def get_me(self):
        return self.me

    def delete_message(self, ch, m):
        self.calls.append((ch, m))
        if self.on_call:
            self.on_call(len(self.calls))
        return self.decide(ch, m)

    def pace(self):
        pass


class RunBase(TempProject):
    def setUp(self):
        super().setUp()
        self.ingest_fixture()

    def select(self, *cids):
        c = self.conn()
        c.executemany("UPDATE channels SET selected=1 WHERE channel_id=?", [(x,) for x in cids])
        c.commit(); c.close()

    def run_main(self, *argv, fake=None, inputs=("yes", "DELETE")):
        self.fake = fake or FakeClient()
        out = Capture()
        rc = run.main(["--db", self.db_path, *argv], client_factory=lambda tok, **kw: self.fake,
                      input_fn=Inputs(*inputs), out=out)
        return rc, out

    def ids(self, cid):
        c = self.conn()
        try:
            return [r[0] for r in c.execute("SELECT message_id FROM messages WHERE channel_id=? "
                                            "ORDER BY CAST(message_id AS INTEGER)", (cid,))]
        finally:
            c.close()


class TestRunner(RunBase):
    def test_refuses_with_nothing_selected(self):
        rc, out = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("REFUSING TO RUN", out.text)
        self.assertEqual(self.fake.calls, [])

    def test_only_selected_dm_is_touched(self):
        self.select(mf.DM_ALICE)
        rc, out = self.run_main()
        self.assertEqual(rc, 0, out.text)
        self.assertEqual({ch for ch, _ in self.fake.calls}, {mf.DM_ALICE})
        self.assertEqual([m for _, m in self.fake.calls], self.ids(mf.DM_ALICE))
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 12})
        self.assertEqual(self.statuses(mf.DM_BOB), {"pending": 5})
        c = self.conn()
        self.assertEqual(c.execute("SELECT status FROM channels WHERE channel_id=?", (mf.DM_ALICE,)).fetchone()[0], "done")
        c.close()

    def test_requires_typed_confirmations(self):
        self.select(mf.DM_ALICE)
        rc, _ = self.run_main(inputs=("yes", "delete"))
        self.assertEqual(rc, 1)
        rc, _ = self.run_main(inputs=("no",))
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.calls, [])

    def test_yes_skips_prompts_only_for_known_account(self):
        self.select(mf.DM_ALICE)
        rc, _ = self.run_main("--yes", "--limit", "1", inputs=())       # first run: account unknown
        self.assertEqual(rc, 1)
        self.run_main("--limit", "1")                                     # confirmed run stores user id
        rc, _ = self.run_main("--yes", "--limit", "1", inputs=())
        self.assertEqual(rc, 0)

    def test_wrong_account_refused(self):
        self.select(mf.DM_ALICE)
        self.run_main("--limit", "1")
        rc, out = self.run_main(fake=FakeClient(me={"id": "100000000000000009", "username": "other"}))
        self.assertEqual(rc, 1)
        self.assertIn("belongs to user id", out.text)

    def test_channel_level_error_skips_rest_with_no_further_calls(self):
        self.select(mf.DM_ALICE, mf.DM_BOB)
        fake = FakeClient(lambda ch, m: C.Outcome("channel", "blocked", 403, 50001) if ch == mf.DM_ALICE
                          else C.Outcome("ok", status=204))
        rc, out = self.run_main(fake=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(sum(1 for ch, _ in fake.calls if ch == mf.DM_ALICE), 1)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"blocked": 12})
        self.assertEqual(self.statuses(mf.DM_BOB), {"deleted": 5})
        # retry-channel re-queues
        rc, _ = self.run_main("--retry-channel", mf.DM_ALICE)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 12})

    def test_401_stops_immediately(self):
        self.select(mf.DM_ALICE)
        def decide(ch, m):
            raise C.FatalStop("token invalid (401)")
        rc, out = self.run_main(fake=FakeClient(decide))
        self.assertEqual(rc, 2)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"pending": 12})

    def test_stop_file_stops_loop(self):
        self.select(mf.DM_ALICE)
        fake = FakeClient(on_call=lambda n: n == 3 and open(self.stop_file, "w").close())
        rc, out = self.run_main(fake=fake)
        self.assertEqual(rc, 3)
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 3, "pending": 9})
        rc, out = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("STOP file exists", out.text)
        os.remove(self.stop_file)
        rc, _ = self.run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake.calls), 9)                     # only the pending ones
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 12})

    def test_ctrl_c_then_resume_processes_only_pending(self):
        self.select(mf.DM_ALICE)
        def on_call(n):
            if n == 5:
                raise KeyboardInterrupt
        rc, out = self.run_main(fake=FakeClient(on_call=on_call))
        self.assertEqual(rc, 130)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 4, "pending": 8})
        rc, _ = self.run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(len(set(self.fake.calls)), 8)
        self.assertEqual(self.statuses(mf.DM_ALICE), {"deleted": 12})
        rc, out = self.run_main()                                     # idempotency check
        self.assertIn("0 pending", out.text)
        self.assertEqual(self.fake.calls, [])

    def test_limit(self):
        self.select(mf.DM_ALICE, mf.DM_BOB)
        rc, _ = self.run_main("--limit", "7")
        self.assertEqual(len(self.fake.calls), 7)

    def test_order_dm_group_thread_guild(self):
        self.select(mf.G_MEMES, mf.THREAD, mf.GDM, mf.DM_BOB)
        self.run_main()
        order = []
        for ch, _ in self.fake.calls:
            if not order or order[-1] != ch:
                order.append(ch)
        self.assertEqual(order, [mf.DM_BOB, mf.GDM, mf.THREAD, mf.G_MEMES])

    def test_kinds_filter_within_selection(self):
        self.select(mf.DM_ALICE, mf.G_MEMES)
        self.run_main("--kinds", "guild")
        self.assertEqual({ch for ch, _ in self.fake.calls}, {mf.G_MEMES})

    def test_date_filter_only_narrows(self):
        self.select(mf.G_GENERAL)
        self.run_main("--before", "2021-01-01")
        self.assertEqual(len(self.fake.calls), 4)
        self.assertEqual(self.statuses(mf.G_GENERAL), {"deleted": 4, "pending": 5})
        c = self.conn()
        self.assertEqual(c.execute("SELECT status FROM channels WHERE channel_id=?", (mf.G_GENERAL,)).fetchone()[0],
                         "pending")         # not done: rows outside the filter remain
        c.close()
        # a date filter never widens beyond the selection
        self.run_main("--before", "2030-01-01")
        self.assertEqual({ch for ch, _ in self.fake.calls}, {mf.G_GENERAL})

    def test_unselect_mid_run_takes_effect(self):
        self.select(mf.DM_ALICE)
        def on_call(n):
            if n == 2:
                c = self.conn(); c.execute("UPDATE channels SET selected=0"); c.commit(); c.close()
        self.run_main(fake=FakeClient(on_call=on_call))
        self.assertEqual(len(self.fake.calls), 2)

    def test_gone_system_error_statuses_and_retry_errors(self):
        self.select(mf.DM_ALICE)
        ids = self.ids(mf.DM_ALICE)
        table = {ids[0]: C.Outcome("gone", status=404, code=10008),
                 ids[1]: C.Outcome("skipped_system", status=400, code=50021),
                 ids[2]: C.Outcome("error", "boom", status=500)}
        self.run_main(fake=FakeClient(lambda ch, m: table.get(m, C.Outcome("ok", status=204))))
        self.assertEqual(self.statuses(mf.DM_ALICE), {"gone": 1, "skipped_system": 1, "error": 1, "deleted": 9})
        self.run_main("--retry-errors")
        self.assertEqual(self.fake.calls, [(mf.DM_ALICE, ids[2])])
        self.assertEqual(self.statuses(mf.DM_ALICE), {"gone": 1, "skipped_system": 1, "deleted": 10})

    def test_dry_run_sends_nothing_and_logs_no_http(self):
        self.select(mf.DM_ALICE, mf.THREAD)
        out = Capture()
        rc = run.main(["--db", self.db_path, "--dry-run"], out=out,
                      client_factory=lambda *a, **k: self.fail("dry run must not build a client"))
        self.assertEqual(rc, 0)
        self.assertIn("DRY RUN: 15 messages would be deleted", out.text)
        self.assertIn("Direct Message with alice", out.text)
        self.assertIn("lab-report-help", out.text)
        self.assertNotIn("would delete       5", out.text)            # bob's DM not listed
        entries = self.log_entries()
        self.assertEqual(sum(1 for e in entries if e["event"] == "http"), 0)
        self.assertEqual({e["channel"] for e in entries if e["event"] == "dry_run"}, {mf.DM_ALICE, mf.THREAD})
        self.assertEqual(self.statuses(), {"pending": 42})

    def test_log_never_contains_token(self):
        self.select(mf.DM_ALICE)
        self.run_main("--limit", "2")
        for p in os.listdir(self.log_dir):
            self.assertNotIn("test-token-not-real", Path(self.log_dir, p).read_text(encoding="utf-8"))


class TestQueueSqlGates(RunBase):
    """Each layer of the selection gate must hold on its own (defence in depth)."""
    def args(self, *argv):
        import argparse
        ns = argparse.Namespace(before=None, after=None, kinds=None)
        for k, v in zip(argv[::2], argv[1::2]):
            setattr(ns, k, v)
        return ns

    def test_queue_channels_only_selected(self):
        self.select(mf.DM_ALICE)
        c = self.conn()
        self.assertEqual([r["channel_id"] for r in run.queue_channels(c, self.args())], [mf.DM_ALICE])
        c.close()

    def test_queue_batch_refuses_unselected_channel(self):
        c = self.conn()
        self.assertEqual(run.queue_batch(c, self.args(), mf.DM_BOB), [])
        c.execute("UPDATE channels SET selected=1 WHERE channel_id=?", (mf.DM_BOB,))
        self.assertEqual(len(run.queue_batch(c, self.args(), mf.DM_BOB)), 5)
        c.execute("UPDATE channels SET status='blocked' WHERE channel_id=?", (mf.DM_BOB,))
        self.assertEqual(run.queue_batch(c, self.args(), mf.DM_BOB), [])
        c.close()

    def test_still_eligible(self):
        c = self.conn()
        self.assertFalse(run.still_eligible(c, mf.DM_BOB))
        c.execute("UPDATE channels SET selected=1 WHERE channel_id=?", (mf.DM_BOB,))
        self.assertTrue(run.still_eligible(c, mf.DM_BOB))
        c.close()
