"""Phase 4: the HTTP client. One request at a time, classified, throttled.

The only network-facing code in the project. It never logs the token, the
request headers or message contents.
"""
import collections
import random
import time
from dataclasses import dataclass, field

import requests

import common
import config

CHANNEL_LEVEL = {10003: "gone", 50001: "blocked", 50013: "blocked", 50083: "archived"}
FATAL_CODES = {40002: "account verification required"}


class FatalStop(Exception):
    """Stop everything now (401, captcha, verification, repeated unknowns...)."""


class StopRequested(Exception):
    """STOP file appeared while waiting."""


def _body(resp):
    if resp.status_code == 204:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _retry_after(body, resp, default=5.0):
    for raw in ((body or {}).get("retry_after"), resp.headers.get("Retry-After")):
        try:
            if raw is not None and float(raw) >= 0:
                return float(raw)
        except (TypeError, ValueError):
            pass
    return default


def classify_full(resp):
    """Return (decision, info, json_code). Decide by JSON error code first, HTTP status second."""
    body = _body(resp)
    code = body.get("code") if isinstance(body, dict) else None
    s = resp.status_code

    if s in (200, 204):
        return "ok", None, code
    if s == 202:                                      # search index not ready yet
        return "not_ready", _retry_after(body, resp, 2.0), code
    if s == 401:
        return "fatal", "token invalid (401)", code
    if code in FATAL_CODES:
        return "fatal", FATAL_CODES[code], code
    if isinstance(body, dict) and "captcha_key" in body:
        return "fatal", "captcha required", code
    if s == 429:
        if not isinstance(body, dict):
            return "cloudflare", None, code
        return "ratelimit", _retry_after(body, resp), code
    if code == 10008:
        return "gone", None, code
    if code in CHANNEL_LEVEL:
        return "channel", CHANNEL_LEVEL[code], code
    if code == 50021:
        return "skipped_system", None, code
    # NOTE: deliberately stricter than "any 404 = gone". A 404 without code 10008
    # (e.g. a wrong route or proxy page) would otherwise mark messages done that
    # were never deleted. It is counted as unknown so the streak guard trips.
    if s == 403:
        return "channel", "blocked", code
    if s >= 500:
        return "retry", None, code
    return "unknown", f"{s} {resp.text[:300]}", code


def classify(resp):
    d, info, _ = classify_full(resp)
    return d, info


@dataclass
class Outcome:
    decision: str            # ok | gone | skipped_system | channel | error
    info: object = None
    status: int = None
    code: int = None
    resp: object = field(default=None, repr=False)


class DiscordClient:
    def __init__(self, token, *, api_base=None, user_agent=None, session=None,
                 sleep=time.sleep, clock=time.monotonic, log=None, notify=None,
                 should_stop=None, rng=None):
        if not token:
            raise ValueError("token required")
        self.api_base = (api_base or config.API_BASE).rstrip("/")
        self.session = session or requests.Session()
        self._headers = {"Authorization": token,
                         "User-Agent": user_agent or _env_user_agent() or config.DEFAULT_USER_AGENT}
        self._sleep_fn = sleep
        self._clock = clock
        self._log = log or (lambda entry: None)
        self._notify = notify or (lambda msg: None)
        self._should_stop = should_stop or (lambda: False)
        self._rng = rng or random.Random()
        self.delay = config.BASE_DELAY_S
        self.ok_streak = 0
        self.unknown_streak = 0
        self.invalid_times = collections.deque()
        self.stats = collections.Counter()

    def __repr__(self):                      # never show the token
        return f"<DiscordClient {self.api_base} delay={self.delay:.2f}>"

    # ------------------------------------------------------------- waiting
    def wait(self, seconds):
        """Sleep in <=1s chunks so a STOP file is noticed during long pauses."""
        remaining = float(seconds)
        while remaining > 0:
            if self._should_stop():
                raise StopRequested()
            chunk = min(1.0, remaining)
            self._sleep_fn(chunk)
            remaining -= chunk

    def pace(self):
        self.wait(self.delay + self._rng.uniform(0, config.JITTER_S))

    def _note_invalid(self):
        now = self._clock()
        self.invalid_times.append(now)
        while self.invalid_times and now - self.invalid_times[0] > config.INVALID_WINDOW_S:
            self.invalid_times.popleft()
        if len(self.invalid_times) > config.INVALID_BUDGET:
            self._notify(f"{len(self.invalid_times)} invalid responses in {config.INVALID_WINDOW_S}s: "
                         f"pausing {config.INVALID_PAUSE_S}s to protect the IP")
            self.stats["budget_pauses"] += 1
            self.wait(config.INVALID_PAUSE_S)
            self.invalid_times.clear()

    # ------------------------------------------------------------- core
    def call(self, method, path, *, params=None, ctx=None):
        retries = ratelimits = cloudflare = not_ready = 0
        while True:
            if self._should_stop():
                raise StopRequested()
            status = code = None
            try:
                resp = self.session.request(method, self.api_base + path, headers=self._headers,
                                            params=params, timeout=config.REQUEST_TIMEOUT_S)
            except requests.RequestException as e:
                resp = None
                decision, info = "retry", f"transport error: {type(e).__name__}"
            else:
                status = resp.status_code
                decision, info, code = classify_full(resp)
            self.stats["requests"] += 1
            self._log({"event": "http", "method": method, "path": path, **(ctx or {}),
                       "status": status, "code": code, "decision": decision,
                       "info": info if decision in ("unknown", "channel", "fatal", "retry") else None,
                       "delay": round(self.delay, 3)})
            if status in (401, 403, 429):
                self._note_invalid()

            if decision == "fatal":
                raise FatalStop(info)

            if decision == "ratelimit":
                self.stats["429"] += 1
                self.ok_streak = 0
                self.delay = min(self.delay * 1.5, config.MAX_DELAY_S)
                ratelimits += 1
                if ratelimits > config.MAX_RATELIMIT_RETRIES:
                    return Outcome("error", "too many 429s", status, code, resp)
                if info > 5:
                    self._notify(f"rate limited: waiting {info + 1:.0f}s")
                self.wait(info + 1.0)
                continue

            if decision == "cloudflare":
                self.stats["cloudflare"] += 1
                self.ok_streak = 0
                self.delay = min(self.delay * 1.5, config.MAX_DELAY_S)
                cloudflare += 1
                if cloudflare > config.MAX_CLOUDFLARE_PAUSES:
                    raise FatalStop("repeated Cloudflare (HTML 429) blocks; stop and try much later")
                self._notify(f"IP-level block (HTML 429): pausing {config.CLOUDFLARE_PAUSE_S}s")
                self.wait(config.CLOUDFLARE_PAUSE_S)
                continue

            if decision == "not_ready":
                not_ready += 1
                if not_ready > config.MAX_NOT_READY:
                    return Outcome("error", "search index never became ready", status, code, resp)
                self.wait(info + 0.5)
                continue

            if decision == "retry":
                retries += 1
                if retries > config.MAX_RETRIES_5XX:
                    if resp is None:
                        raise FatalStop(f"network unreachable ({info}); resume when it is back")
                    return Outcome("error", f"HTTP {status} after {config.MAX_RETRIES_5XX} retries",
                                   status, code, resp)
                self.wait(2 ** retries)
                continue

            if decision == "unknown":
                self.unknown_streak += 1
                self.stats["unknown"] += 1
                if self.unknown_streak >= config.UNKNOWN_STREAK_STOP:
                    raise FatalStop(f"{self.unknown_streak} unrecognised responses in a row; last: {info}")
                return Outcome("error", info, status, code, resp)

            self.unknown_streak = 0
            if decision in ("ok", "gone"):
                self.ok_streak += 1
                if self.ok_streak >= config.SPEEDUP_AFTER:
                    self.delay = max(self.delay * 0.9, config.MIN_DELAY_S)
                    self.ok_streak = 0
            return Outcome(decision, info, status, code, resp)

    # ------------------------------------------------------------- endpoints
    def get_me(self):
        out = self.call("GET", "/users/@me")
        if out.decision != "ok":
            raise FatalStop(f"pre-flight /users/@me failed: HTTP {out.status} {out.info}")
        return out.resp.json()

    def delete_message(self, channel_id, message_id):
        ch, msg = common.norm_id(channel_id), common.norm_id(message_id)
        return self.call("DELETE", f"/channels/{ch}/messages/{msg}", ctx={"channel": ch, "message": msg})

    def get_json(self, path, params=None, ctx=None):
        out = self.call("GET", path, params=params, ctx=ctx)
        return out, (out.resp.json() if out.decision == "ok" else None)


def _env_user_agent():
    import os
    return os.environ.get("DISCORD_USER_AGENT", "").strip() or None
