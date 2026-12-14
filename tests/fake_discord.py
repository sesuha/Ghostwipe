"""A tiny local stand-in for the Discord API, used for the Rung 3 'sandbox' tests.

It reproduces the responses the real API gives for each case in the Phase 4.3
table (204, 10008, 10003, 50001, 50021, 50083, 401, 429 JSON, 429 HTML, 5xx,
captcha, 40002) so the whole program can be exercised end to end over real HTTP.
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ME = "100000000000000001"
OTHER = "100000000000000002"
TOKEN = "test-token-not-real"


class FakeDiscord:
    def __init__(self):
        self.lock = threading.Lock()
        self.valid_tokens = {TOKEN}
        self.me = {"id": ME, "username": "tester", "global_name": "Test User"}
        self.channels = {}        # cid -> {"messages": {mid: {"author", "system"}}, "archived", "access", "guild"}
        self.scripted = []        # list of (status, body_or_str) returned for the next DELETE requests
        self.requests = []        # (method, path, status)
        self.search_not_ready = 1
        self.revoke_after_deletes = None
        self._deletes = 0

    # ---- setup helpers
    def add_channel(self, cid, archived=False, access=True, guild=None):
        self.channels[cid] = {"messages": {}, "archived": archived, "access": access, "guild": guild}

    def add_message(self, cid, mid, author=ME, system=False):
        self.channels[cid]["messages"][mid] = {"author": author, "system": system}

    def remaining(self, cid):
        return sorted(self.channels[cid]["messages"], key=int)

    def count(self, method=None, path_prefix=""):
        return sum(1 for m, p, _ in self.requests if (method is None or m == method) and p.startswith(path_prefix))

    # ---- server
    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body=None, html=None, headers=None):
                with fake.lock:
                    fake.requests.append((self.command, urlparse(self.path).path, status))
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                if html is not None:
                    data = html.encode()
                    self.send_header("Content-Type", "text/html")
                elif body is not None:
                    data = json.dumps(body).encode()
                    self.send_header("Content-Type", "application/json")
                else:
                    data = b""
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth(self):
                if self.headers.get("Authorization") not in fake.valid_tokens:
                    self._send(401, {"message": "401: Unauthorized", "code": 0})
                    return False
                return True

            def do_GET(self):
                u = urlparse(self.path)
                q = parse_qs(u.query)
                if not self._auth():
                    return
                if u.path == "/api/v9/users/@me":
                    return self._send(200, fake.me)
                m = re.fullmatch(r"/api/v9/channels/(\d+)/messages", u.path)
                if m:
                    ch = fake.channels.get(m.group(1))
                    if ch is None:
                        return self._send(404, {"message": "Unknown Channel", "code": 10003})
                    if not ch["access"]:
                        return self._send(403, {"message": "Missing Access", "code": 50001})
                    after = int(q.get("after", ["0"])[0])
                    limit = int(q.get("limit", ["50"])[0])
                    ids = sorted((int(i) for i in ch["messages"] if int(i) > after))[:limit]
                    return self._send(200, [{"id": str(i), "channel_id": m.group(1),
                                             "author": {"id": ch["messages"][str(i)]["author"]}}
                                            for i in reversed(ids)])
                m = re.fullmatch(r"/api/v9/channels/(\d+)", u.path)
                if m:
                    ch = fake.channels.get(m.group(1))
                    if ch is None:
                        return self._send(404, {"message": "Unknown Channel", "code": 10003})
                    if ch["guild"]:
                        return self._send(200, {"id": m.group(1), "type": 0, "name": "general", "guild_id": ch["guild"]})
                    return self._send(200, {"id": m.group(1), "type": 1,
                                            "recipients": [{"id": OTHER, "username": "friend", "global_name": None}]})
                m = re.fullmatch(r"/api/v9/guilds/(\d+)/messages/search", u.path)
                if m:
                    if fake.search_not_ready > 0:
                        fake.search_not_ready -= 1
                        return self._send(202, {"message": "Index not yet available", "code": 110000,
                                                "retry_after": 0.01})
                    author = q.get("author_id", [None])[0]
                    min_id = int(q.get("min_id", ["0"])[0])
                    offset = int(q.get("offset", ["0"])[0])
                    hits = sorted(((cid, mid) for cid, ch in fake.channels.items() if ch["guild"] == m.group(1)
                                   for mid, info in ch["messages"].items()
                                   if info["author"] == author and int(mid) > min_id),
                                  key=lambda x: -int(x[1]))
                    page = hits[offset: offset + 25]
                    return self._send(200, {"total_results": len(hits), "messages": [
                        [{"id": mid, "channel_id": cid, "author": {"id": author}, "hit": True}] for cid, mid in page]})
                self._send(404, {"message": "404: Not Found", "code": 0})

            def do_DELETE(self):
                u = urlparse(self.path)
                if not self._auth():
                    return
                with fake.lock:
                    scripted = fake.scripted.pop(0) if fake.scripted else None
                if scripted:
                    status, body = scripted
                    if isinstance(body, str):
                        return self._send(status, html=body)
                    return self._send(status, body)
                m = re.fullmatch(r"/api/v9/channels/(\d+)/messages/(\d+)", u.path)
                if not m:
                    return self._send(404, {"message": "404: Not Found", "code": 0})
                cid, mid = m.groups()
                ch = fake.channels.get(cid)
                if ch is None:
                    return self._send(404, {"message": "Unknown Channel", "code": 10003})
                if not ch["access"]:
                    return self._send(403, {"message": "Missing Access", "code": 50001})
                if ch["archived"]:
                    return self._send(400, {"message": "Thread is archived", "code": 50083})
                msg = ch["messages"].get(mid)
                if msg is None:
                    return self._send(404, {"message": "Unknown Message", "code": 10008})
                if msg["system"]:
                    return self._send(400, {"message": "Cannot execute action on a system message", "code": 50021})
                if msg["author"] != ME:
                    return self._send(403, {"message": "Missing Permissions", "code": 50013})
                del ch["messages"][mid]
                fake._deletes += 1
                if fake.revoke_after_deletes is not None and fake._deletes >= fake.revoke_after_deletes:
                    fake.valid_tokens.clear()
                self._send(204)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.api_base = f"http://127.0.0.1:{self.httpd.server_address[1]}/api/v9"
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
