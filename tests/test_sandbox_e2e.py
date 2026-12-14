"""Rung 3 (simulated): the plan's sandbox scenarios, end to end over real HTTP
against tests/fake_discord.py instead of a live Discord server.

Also covers Phase 8 gap-fill (crawl + search) and the Phase 9 idempotency check.
"""
import requests

from tests.fake_discord import ME, OTHER, TOKEN, FakeDiscord
from tests.helpers import Capture, Inputs, TempProject

import client as C
import gapfill
import ingest
import report
import run

SANDBOX = "800000000000000001"
THREAD = "800000000000000002"
FAKE_CH = "812345678901234567"      # random snowflake, does not exist on the server
GUILD = "900000000000000001"


def mid(i):
    return str(810000000000000000 + i)


class SandboxBase(TempProject):
    def setUp(self):
        super().setUp()
        self.fake = FakeDiscord().start()
        self.sleeps = []

    def tearDown(self):
        self.fake.stop()
        super().tearDown()

    def factory(self, interrupt_after_paces=None):
        paces = [0]

        def make(tok, **kw):
            s = requests.Session()
            s.trust_env = False                       # ignore system proxies for 127.0.0.1
            cl = C.DiscordClient(tok, api_base=self.fake.api_base, session=s,
                                 sleep=self.sleeps.append, **kw)
            if interrupt_after_paces is not None:
                orig = cl.pace

                def pace():
                    paces[0] += 1
                    if paces[0] == interrupt_after_paces:
                        raise KeyboardInterrupt
                    orig()
                cl.pace = pace
            return cl
        return make

    def run_main(self, *argv, interrupt_after_paces=None, inputs=("yes", "DELETE")):
        out = Capture()
        rc = run.main(["--db", self.db_path, *argv], client_factory=self.factory(interrupt_after_paces),
                      input_fn=Inputs(*inputs), out=out)
        return rc, out

    def build_sandbox(self, only=None):
        """The plan's Rung 3 setup: 40 messages + a pin notice, 2 deleted by hand,
        an archived thread, and a non-existent channel."""
        self.fake.add_channel(SANDBOX, guild=GUILD)
        for i in range(40):
            self.fake.add_message(SANDBOX, mid(i))
        self.fake.add_message(SANDBOX, mid(40), system=True)           # "pinned a message"
        self.fake.add_message(SANDBOX, mid(41), author=OTHER)          # someone else's (never in our list)
        sandbox_ids = [mid(i) for i in range(41)]
        del self.fake.channels[SANDBOX]["messages"][mid(3)]            # deleted by hand first
        del self.fake.channels[SANDBOX]["messages"][mid(7)]
        self.fake.add_channel(THREAD, archived=True, guild=GUILD)
        for i in range(100, 103):
            self.fake.add_message(THREAD, mid(i))

        for cid, ids, kind in ((SANDBOX, sandbox_ids, "guild"), (THREAD, [mid(i) for i in range(100, 103)], "thread"),
                               (FAKE_CH, [mid(i) for i in range(200, 203)], "guild")):
            p = self.tmp / f"{cid}.txt"
            p.write_text("\n".join(ids), encoding="utf-8")
            self.assertEqual(ingest.ingest_manual(p, cid, kind=kind, name=f"sb-{kind}-{cid[-3:]}",
                                                  guild_id=GUILD, guild_name="Sandbox", db_path=self.db_path,
                                                  out=Capture()), 0)
        c = self.conn()
        if only:
            c.execute("UPDATE channels SET selected=1 WHERE channel_id=?", (only,))
        else:
            c.execute("UPDATE channels SET selected=1")
        c.commit(); c.close()


class TestRung3Sandbox(SandboxBase):
    def test_full_sandbox_scenario(self):
        self.build_sandbox()

        # 1) --limit 10
        rc, out = self.run_main("--limit", "10")
        self.assertEqual(rc, 0, out.text)
        self.assertIn("Logged in as: Test User", out.text)
        self.assertEqual(self.fake.count("DELETE"), 10)

        # 2) Ctrl+C mid-run, then resume
        rc, out = self.run_main("--yes", interrupt_after_paces=6)
        self.assertEqual(rc, 130, out.text)
        rc, out = self.run_main("--yes")
        self.assertEqual(rc, 0, out.text)

        st = self.statuses(SANDBOX)
        self.assertEqual(st, {"deleted": 38, "gone": 2, "skipped_system": 1})
        self.assertEqual(self.fake.remaining(SANDBOX), [mid(40), mid(41)])  # pin notice + other user's msg
        # archived thread & fake channel: exactly ONE request each, then whole channel skipped
        self.assertEqual(self.fake.count("DELETE", f"/api/v9/channels/{THREAD}/"), 1)
        self.assertEqual(self.fake.count("DELETE", f"/api/v9/channels/{FAKE_CH}/"), 1)
        c = self.conn()
        ch = dict(c.execute("SELECT channel_id, status FROM channels").fetchall())
        c.close()
        self.assertEqual(ch, {SANDBOX: "done", THREAD: "archived", FAKE_CH: "gone"})
        self.assertEqual(self.statuses(THREAD), {"blocked": 3})
        # no duplicates: every sandbox message got exactly one DELETE (no 10008 except the 2 hand-deleted)
        sandbox_deletes = [p for m, p, s in self.fake.requests if m == "DELETE" and f"/{SANDBOX}/" in p]
        self.assertEqual(len(sandbox_deletes), len(set(sandbox_deletes)))
        self.assertEqual(len(sandbox_deletes), 41)
        self.assertEqual(sum(1 for m, p, s in self.fake.requests if m == "DELETE" and s == 404 and f"/{SANDBOX}/" in p), 2)

        # 3) Phase 9 idempotency: a second run exits with 0 pending and sends nothing
        before = len(self.fake.requests)
        rc, out = self.run_main("--yes")
        self.assertEqual(rc, 0)
        self.assertIn("0 pending", out.text)
        self.assertEqual(len(self.fake.requests), before)

        # unarchive thread (Phase 8.3) and retry that channel
        self.fake.channels[THREAD]["archived"] = False
        rc, out = self.run_main("--yes", "--retry-channel", THREAD)
        self.assertEqual(self.statuses(THREAD), {"deleted": 3})

        out = Capture()
        report.main(["--db", self.db_path], out=out)
        self.assertIn("gone", out.text)
        self.assertIn(FAKE_CH, out.text)
        self.assertIn("VERDICT: every selected message", out.text)

        # log hygiene
        entries = self.log_entries()
        self.assertTrue(any(e["event"] == "http" for e in entries))
        for p in (self.tmp / "logs").glob("*.jsonl"):
            self.assertNotIn(TOKEN, p.read_text(encoding="utf-8"))

    def test_token_revoked_mid_run_stops_with_one_401(self):
        self.build_sandbox()
        self.fake.revoke_after_deletes = 5
        rc, out = self.run_main()
        self.assertEqual(rc, 2, out.text)
        self.assertIn("token invalid (401)", out.text)
        self.assertEqual(sum(1 for _, _, s in self.fake.requests if s == 401), 1)
        # thread: archived (1 req). sandbox: 0,1,2 deleted, 3 gone (hand-deleted), 4,5 deleted -> the
        # 5th successful delete revokes the token; mid(6) gets the single 401 and stays pending.
        self.assertEqual(self.statuses(SANDBOX), {"deleted": 5, "gone": 1, "pending": 35})

    def test_ratelimit_json_then_success(self):
        self.build_sandbox(only=SANDBOX)
        self.fake.scripted = [(429, {"message": "You are being rate limited.", "retry_after": 0.25, "global": False})]
        rc, out = self.run_main("--limit", "3")
        self.assertEqual(rc, 0, out.text)
        self.assertEqual(self.statuses(SANDBOX).get("deleted"), 3)
        self.assertAlmostEqual(sum(s for s in self.sleeps if s > 0), 1.25)   # retry_after + 1s margin

    def test_cloudflare_html_429_pauses_then_continues(self):
        self.build_sandbox(only=SANDBOX)
        self.fake.scripted = [(429, "<html><title>Error 1015</title>You are being rate limited</html>")]
        rc, out = self.run_main("--limit", "2")
        self.assertEqual(rc, 0, out.text)
        self.assertIn("IP-level block", out.text)
        self.assertEqual(self.statuses(SANDBOX).get("deleted"), 2)

    def test_5xx_backoff_then_success(self):
        self.build_sandbox(only=SANDBOX)
        self.fake.scripted = [(502, "<html>bad gateway</html>"), (503, {"message": "unavailable"})]
        rc, out = self.run_main("--limit", "1")
        self.assertEqual(rc, 0, out.text)
        self.assertEqual(self.sleeps[:6], [1.0, 1.0, 1.0, 1.0, 1.0, 1.0])     # 2s + 4s, chunked
        self.assertEqual(self.statuses(SANDBOX).get("deleted"), 1)

    def test_captcha_stops_everything(self):
        self.build_sandbox(only=SANDBOX)
        self.fake.scripted = [(400, {"captcha_key": ["captcha-required"], "captcha_sitekey": "x"})]
        rc, out = self.run_main()
        self.assertEqual(rc, 2)
        self.assertIn("captcha", out.text)
        self.assertEqual(self.fake.count("DELETE"), 1)

    def test_verification_required_stops(self):
        self.build_sandbox(only=SANDBOX)
        self.fake.scripted = [(403, {"code": 40002, "message": "You need to verify your account"})]
        rc, out = self.run_main()
        self.assertEqual(rc, 2)
        self.assertIn("verification", out.text)

    def test_bad_token_preflight(self):
        self.build_sandbox()
        self.fake.valid_tokens.clear()
        rc, out = self.run_main()
        self.assertEqual(rc, 2)
        self.assertEqual(len(self.fake.requests), 1)


class TestRung4PilotSimulated(SandboxBase):
    """Rung 4 shape: select ONE conversation; an unselected one is untouched."""
    def test_selected_only(self):
        dm_a, dm_b = "800000000000000101", "800000000000000102"
        for cid, base in ((dm_a, 300), (dm_b, 400)):
            self.fake.add_channel(cid)
            ids = [mid(base + i) for i in range(60)]
            for m in ids:
                self.fake.add_message(cid, m)
            p = self.tmp / f"{cid}.txt"
            p.write_text("\n".join(ids), encoding="utf-8")
            ingest.ingest_manual(p, cid, kind="dm", db_path=self.db_path, out=Capture())
        c = self.conn(); c.execute("UPDATE channels SET selected=1 WHERE channel_id=?", (dm_a,)); c.commit(); c.close()
        rc, out = self.run_main("--limit", "50")
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake.remaining(dm_a)), 10)
        self.assertEqual(len(self.fake.remaining(dm_b)), 60)
        self.assertEqual(self.fake.count("DELETE", f"/api/v9/channels/{dm_b}/"), 0)


class TestGapfill(SandboxBase):
    def test_crawl_after_newest_known_id_only_mine(self):
        cid = "800000000000000301"
        self.fake.add_channel(cid)
        known = [mid(500 + i) for i in range(5)]
        for m in known:
            self.fake.add_message(cid, m)
        p = self.tmp / "k.txt"
        p.write_text("\n".join(known), encoding="utf-8")
        ingest.ingest_manual(p, cid, kind="dm", db_path=self.db_path, out=Capture())
        # sent after the package: 150 of mine + 30 of someone else's
        for i in range(180):
            self.fake.add_message(cid, mid(600 + i), author=ME if i % 6 else OTHER)
        c = self.conn(); c.execute("UPDATE channels SET selected=1"); c.commit(); c.close()
        out = Capture()
        rc = gapfill.main(["--db", self.db_path, "crawl"], client_factory=self.factory(), out=out)
        self.assertEqual(rc, 0, out.text)
        self.assertEqual(self.statuses(cid), {"pending": 5 + 150})
        gets = [p for m, p, s in self.fake.requests if m == "GET" and "/messages" in p]
        self.assertEqual(len(gets), 2)                                # 100 + 80
        rc, _ = self.run_main()
        self.assertEqual(self.statuses(cid), {"deleted": 155})
        self.assertEqual(len(self.fake.remaining(cid)), 30)           # only other people's remain

    def test_search_handles_202_and_adds_unselected_channels(self):
        known_ch, new_ch = "800000000000000401", "800000000000000402"
        self.fake.add_channel(known_ch, guild=GUILD)
        self.fake.add_channel(new_ch, guild=GUILD)
        self.fake.add_message(known_ch, mid(700))
        p = self.tmp / "k.txt"
        p.write_text(mid(700), encoding="utf-8")
        ingest.ingest_manual(p, known_ch, kind="guild", guild_id=GUILD, db_path=self.db_path, out=Capture())
        for i in range(30):
            self.fake.add_message(known_ch if i % 2 else new_ch, mid(800 + i))
        self.fake.add_message(new_ch, mid(900), author=OTHER)
        self.fake.search_not_ready = 1
        out = Capture()
        rc = gapfill.main(["--db", self.db_path, "search", "--guild-id", GUILD],
                          client_factory=self.factory(), out=out)
        self.assertEqual(rc, 0, out.text)
        self.assertIn("30 new messages", out.text)
        self.assertIn("NOT selected", out.text)
        c = self.conn()
        self.assertEqual(c.execute("SELECT selected FROM channels WHERE channel_id=?", (new_ch,)).fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM messages WHERE source='gapfill'").fetchone()[0], 30)
        c.close()
        self.assertTrue(any(s == 202 for _, _, s in self.fake.requests))


class TestSingleConversationWithoutPackage(SandboxBase):
    """Testing one DM before the package arrives: crawl registers it unselected."""
    def test_crawl_unknown_dm_then_select_and_delete(self):
        cid = "1333138944098959543"
        self.fake.add_channel(cid)
        for i in range(250):
            self.fake.add_message(cid, mid(1000 + i), author=ME if i % 5 else OTHER)
        out = Capture()
        rc = gapfill.main(["--db", self.db_path, "crawl", "--channel-id", cid], client_factory=self.factory(), out=out)
        self.assertEqual(rc, 0, out.text)
        self.assertIn("Direct Message with friend", out.text)
        self.assertIn("NOT selected", out.text)
        self.assertEqual(self.statuses(cid), {"pending": 200})
        rc, out = self.run_main()
        self.assertEqual(rc, 1)                                   # still not selected -> refuses
        c = self.conn(); c.execute("UPDATE channels SET selected=1"); c.commit(); c.close()
        rc, out = self.run_main("--limit", "5")
        self.assertEqual(rc, 0, out.text)
        self.assertEqual(len(self.fake.remaining(cid)), 245)

    def test_crawl_unknown_inaccessible_channel_skipped(self):
        out = Capture()
        rc = gapfill.main(["--db", self.db_path, "crawl", "--channel-id", "812345678901234560"],
                          client_factory=self.factory(), out=out)
        self.assertEqual(rc, 0)
        self.assertIn("cannot open channel", out.text)
        self.assertEqual(self.statuses(), {})
