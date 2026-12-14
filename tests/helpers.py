import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import db  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"

FAST = dict(BASE_DELAY_S=0.0, JITTER_S=0.0, MIN_DELAY_S=0.0, MAX_DELAY_S=10.0,
            CLOUDFLARE_PAUSE_S=0.0, INVALID_PAUSE_S=0.0)


class Capture:
    """Collects lines passed to out=..."""
    def __init__(self):
        self.lines = []

    def __call__(self, *a):
        self.lines.append(" ".join(str(x) for x in a))

    @property
    def text(self):
        return "\n".join(self.lines)


class Inputs:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def __call__(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


class TempProject(unittest.TestCase):
    """Each test gets its own DB, log dir and STOP path; config made fast."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dc-test-"))
        self.db_path = str(self.tmp / "state.db")
        self.log_dir = str(self.tmp / "logs")
        self.stop_file = str(self.tmp / "STOP")
        patches = dict(FAST, DB_PATH=self.db_path, LOG_DIR=self.log_dir, STOP_FILE=self.stop_file)
        self._p = mock.patch.multiple(config, **patches)
        self._p.start()
        self._env = mock.patch.dict(os.environ, {"DISCORD_TOKEN": "test-token-not-real"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def conn(self):
        return db.connect(self.db_path)

    def ingest_fixture(self, name="pkg_json"):
        import ingest
        rc = ingest.ingest(FIXTURES / name, self.db_path, out=Capture())
        self.assertEqual(rc, 0)

    def statuses(self, channel_id=None):
        c = self.conn()
        try:
            q = "SELECT status, COUNT(*) n FROM messages" + (" WHERE channel_id=?" if channel_id else "") + " GROUP BY status"
            return {r["status"]: r["n"] for r in c.execute(q, (channel_id,) if channel_id else ())}
        finally:
            c.close()

    def log_entries(self):
        out = []
        for p in sorted(Path(self.log_dir).glob("*.jsonl")):
            out += [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        return out
