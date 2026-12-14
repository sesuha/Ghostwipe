"""Rung 1: one test per row of the Phase 4.3 classifier table + client behaviour."""
import json
import unittest
from unittest import mock  # noqa: F401  (used as unittest.mock)

import requests

from tests.helpers import FAST, TempProject

import client as C
import config


class FakeResp:
    def __init__(self, status, body=None, html=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = html if html is not None else (json.dumps(body) if body is not None else "")
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class TestClassifier(unittest.TestCase):
    def check(self, resp, decision, info=None):
        d, i = C.classify(resp)
        self.assertEqual(d, decision)
        if info is not None:
            self.assertEqual(i, info)

    def test_204_deleted(self):
        self.check(FakeResp(204), "ok")

    def test_200_ok(self):
        self.check(FakeResp(200, {"id": "1"}), "ok")

    def test_10008_unknown_message_gone(self):
        self.check(FakeResp(404, {"message": "Unknown Message", "code": 10008}), "gone")

    def test_10003_unknown_channel(self):
        self.check(FakeResp(404, {"code": 10003}), "channel", "gone")

    def test_50001_missing_access(self):
        self.check(FakeResp(403, {"code": 50001}), "channel", "blocked")

    def test_50013_missing_permissions(self):
        self.check(FakeResp(403, {"code": 50013}), "channel", "blocked")

    def test_50021_system_message(self):
        self.check(FakeResp(400, {"code": 50021}), "skipped_system")

    def test_50083_archived_thread(self):
        self.check(FakeResp(400, {"code": 50083}), "channel", "archived")

    def test_40002_verification_fatal(self):
        self.check(FakeResp(403, {"code": 40002, "message": "You need to verify your account"}), "fatal")

    def test_captcha_fatal(self):
        self.check(FakeResp(400, {"captcha_key": ["captcha-required"], "captcha_sitekey": "x"}), "fatal",
                   "captcha required")

    def test_401_fatal(self):
        self.check(FakeResp(401, {"code": 0}), "fatal", "token invalid (401)")
        self.check(FakeResp(401, html="<html>"), "fatal")

    def test_429_json_ratelimit(self):
        self.check(FakeResp(429, {"retry_after": 2.5, "global": False}), "ratelimit", 2.5)

    def test_429_json_header_fallback(self):
        self.check(FakeResp(429, {"message": "slow"}, headers={"Retry-After": "7"}), "ratelimit", 7.0)
        self.check(FakeResp(429, {"retry_after": "nonsense"}), "ratelimit", 5.0)

    def test_429_html_cloudflare(self):
        self.check(FakeResp(429, html="<html>Error 1015 You are being rate limited</html>"), "cloudflare")

    def test_5xx_retry(self):
        for s in (500, 502, 503, 504):
            self.check(FakeResp(s, html="bad gateway"), "retry")

    def test_403_without_code_blocks_channel(self):
        self.check(FakeResp(403, html="forbidden"), "channel", "blocked")

    def test_404_without_known_code_is_unknown_not_gone(self):
        # stricter than the plan on purpose: never mark "gone" on an ambiguous 404
        self.check(FakeResp(404, {"message": "404: Not Found", "code": 0}), "unknown")
        self.check(FakeResp(404, html="<html>not found</html>"), "unknown")

    def test_anything_else_unknown(self):
        d, info = C.classify(FakeResp(418, {"code": 12345}))
        self.assertEqual(d, "unknown")
        self.assertIn("418", info)

    def test_202_not_ready(self):
        self.check(FakeResp(202, {"retry_after": 1.5, "code": 110000}), "not_ready", 1.5)


class FakeSession:
    """Returns scripted responses (or raises scripted exceptions)."""
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, params=None, timeout=None):
        self.calls.append((method, url, dict(headers or {}), timeout))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class TestClientBehaviour(TempProject):
    def make(self, *responses, clock=None):
        self.sleeps = []
        self.logged = []
        self.session = FakeSession(*responses)
        t = [0.0]
        return C.DiscordClient("tok", api_base="http://x/api/v9", session=self.session,
                               sleep=self.sleeps.append, clock=clock or (lambda: t[0]),
                               log=self.logged.append)

    def test_headers_and_url(self):
        c = self.make(FakeResp(204))
        self.assertEqual(c.delete_message("300000000000000001", "300000000000000002").decision, "ok")
        method, url, headers, timeout = self.session.calls[0]
        self.assertEqual(method, "DELETE")
        self.assertEqual(url, "http://x/api/v9/channels/300000000000000001/messages/300000000000000002")
        self.assertEqual(headers["Authorization"], "tok")             # no "Bot " prefix
        self.assertIn("Mozilla", headers["User-Agent"])
        self.assertEqual(timeout, config.REQUEST_TIMEOUT_S)

    def test_token_never_logged_or_repr(self):
        c = self.make(FakeResp(204))
        c.delete_message("300000000000000001", "300000000000000002")
        self.assertNotIn("tok", json.dumps(self.logged).replace("token", ""))
        self.assertNotIn("'tok'", repr(c))

    def test_rejects_non_snowflake_ids(self):
        c = self.make()
        with self.assertRaises(ValueError):
            c.delete_message("300000000000000001", "../../users/@me")
        self.assertEqual(self.session.calls, [])

    def test_ratelimit_sleeps_retry_after_plus_1_and_retries_same_message(self):
        c = self.make(FakeResp(429, {"retry_after": 2.0}), FakeResp(204))
        c.delay = 1.0
        out = c.delete_message("300000000000000001", "300000000000000002")
        self.assertEqual(out.decision, "ok")
        self.assertAlmostEqual(sum(self.sleeps), 3.0)
        self.assertEqual(len(self.session.calls), 2)
        self.assertEqual(self.session.calls[0][1], self.session.calls[1][1])
        self.assertAlmostEqual(c.delay, 1.5)                           # raised by 1.5x

    def test_delay_capped(self):
        c = self.make(*([FakeResp(429, {"retry_after": 0})] * 10 + [FakeResp(204)]))
        c.delay = 5.0
        c.delete_message("300000000000000001", "300000000000000002")
        self.assertEqual(c.delay, config.MAX_DELAY_S)

    def test_cloudflare_pause_then_retry(self):
        with unittest.mock.patch.object(config, "CLOUDFLARE_PAUSE_S", 3600):
            c = self.make(FakeResp(429, html="<html>1015</html>"), FakeResp(204))
            self.assertEqual(c.delete_message("300000000000000001", "300000000000000002").decision, "ok")
            self.assertAlmostEqual(sum(self.sleeps), 3600)

    def test_repeated_cloudflare_is_fatal(self):
        c = self.make(*[FakeResp(429, html="<html>") for _ in range(config.MAX_CLOUDFLARE_PAUSES + 1)])
        with self.assertRaises(C.FatalStop):
            c.delete_message("300000000000000001", "300000000000000002")

    def test_5xx_exponential_backoff_then_error(self):
        c = self.make(*[FakeResp(502, html="bad") for _ in range(config.MAX_RETRIES_5XX + 1)])
        out = c.delete_message("300000000000000001", "300000000000000002")
        self.assertEqual(out.decision, "error")
        self.assertEqual(sum(self.sleeps), 2 + 4 + 8 + 16 + 32)
        self.assertEqual(len(self.session.calls), config.MAX_RETRIES_5XX + 1)

    def test_5xx_recovers(self):
        c = self.make(FakeResp(503, html="x"), FakeResp(204))
        self.assertEqual(c.delete_message("300000000000000001", "300000000000000002").decision, "ok")

    def test_timeout_then_ok(self):
        c = self.make(requests.Timeout(), FakeResp(204))
        self.assertEqual(c.delete_message("300000000000000001", "300000000000000002").decision, "ok")

    def test_network_down_stops_instead_of_marking_errors(self):
        c = self.make(*[requests.ConnectionError() for _ in range(config.MAX_RETRIES_5XX + 1)])
        with self.assertRaises(C.FatalStop):
            c.delete_message("300000000000000001", "300000000000000002")

    def test_401_stops_immediately_one_request(self):
        c = self.make(FakeResp(401, {"code": 0}), FakeResp(204))
        with self.assertRaises(C.FatalStop):
            c.delete_message("300000000000000001", "300000000000000002")
        self.assertEqual(len(self.session.calls), 1)

    def test_unknown_streak_stops(self):
        with unittest.mock.patch.object(config, "UNKNOWN_STREAK_STOP", 3):
            c = self.make(*[FakeResp(418, {"code": 1}) for _ in range(3)])
            self.assertEqual(c.delete_message("300000000000000001", "300000000000000002").decision, "error")
            self.assertEqual(c.delete_message("300000000000000001", "300000000000000003").decision, "error")
            with self.assertRaises(C.FatalStop):
                c.delete_message("300000000000000001", "300000000000000004")

    def test_unknown_streak_resets_on_success(self):
        with unittest.mock.patch.object(config, "UNKNOWN_STREAK_STOP", 2):
            c = self.make(FakeResp(418, {}), FakeResp(204), FakeResp(418, {}))
            for i in range(3):
                c.delete_message("300000000000000001", f"30000000000000000{i}")

    def test_invalid_budget_pauses(self):
        t = [0.0]
        with unittest.mock.patch.multiple(config, INVALID_BUDGET=3, INVALID_PAUSE_S=900):
            c = self.make(*[FakeResp(403, {"code": 50001}) for _ in range(5)], clock=lambda: t[0])
            for i in range(3):
                c.delete_message("300000000000000001", f"30000000000000000{i}")
            self.assertEqual(sum(self.sleeps), 0)
            c.delete_message("300000000000000001", "300000000000000005")     # 4th > budget
            self.assertEqual(sum(self.sleeps), 900)
            self.assertEqual(c.stats["budget_pauses"], 1)

    def test_invalid_budget_window_rolls(self):
        t = [0.0]
        with unittest.mock.patch.multiple(config, INVALID_BUDGET=3, INVALID_PAUSE_S=900):
            c = self.make(*[FakeResp(403, {"code": 50001}) for _ in range(4)], clock=lambda: t[0])
            for i in range(4):
                t[0] = i * 300.0           # spread over 15 min: never 4 inside 10 min
                c.delete_message("300000000000000001", f"30000000000000000{i}")
            self.assertEqual(sum(self.sleeps), 0)

    def test_adaptive_speedup_after_streak(self):
        with unittest.mock.patch.multiple(config, SPEEDUP_AFTER=3, MIN_DELAY_S=0.9):
            c = self.make(*[FakeResp(204) for _ in range(6)])
            c.delay = 2.0
            for i in range(3):
                c.delete_message("300000000000000001", f"30000000000000000{i}")
            self.assertAlmostEqual(c.delay, 1.8)
            c.delay = 0.95
            for i in range(3):
                c.delete_message("300000000000000001", f"30000000000000001{i}")
            self.assertAlmostEqual(c.delay, 0.9)              # floor

    def test_pace_includes_jitter(self):
        with unittest.mock.patch.object(config, "JITTER_S", 0.4):
            c = self.make()
            c.delay = 1.2
            c.pace()
            self.assertTrue(1.2 <= sum(self.sleeps) <= 1.6)

    def test_wait_honours_stop_file(self):
        c = self.make()
        c._should_stop = lambda: True
        with self.assertRaises(C.StopRequested):
            c.wait(3600)

    def test_get_me_failure_is_fatal(self):
        c = self.make(FakeResp(401, {}))
        with self.assertRaises(C.FatalStop):
            c.get_me()
