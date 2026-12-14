"""Tunable constants.

Every UPPERCASE constant can be overridden without editing code by setting an
environment variable named CLEANER_<NAME>, e.g. CLEANER_BASE_DELAY_S=2.0
(also honoured when placed in .env).
"""
import os

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

API_BASE            = "https://discord.com/api/v9"
BASE_DELAY_S        = 1.2     # between deletes
JITTER_S            = 0.4     # random 0..JITTER added each time
MAX_DELAY_S         = 10.0    # adaptive ceiling
MIN_DELAY_S         = 0.9     # adaptive floor
SPEEDUP_AFTER       = 200     # consecutive successes before delay *= 0.9
INVALID_BUDGET      = 300     # max 401/403/429 per rolling window before pausing
INVALID_WINDOW_S    = 600     # the rolling window (10 min)
INVALID_PAUSE_S     = 900     # pause when the budget is exceeded (15 min)
CLOUDFLARE_PAUSE_S  = 3600    # pause if we get an HTML 429 (IP-level block)
MAX_CLOUDFLARE_PAUSES = 3     # consecutive HTML 429 pauses before giving up
MAX_RETRIES_5XX     = 5
MAX_RATELIMIT_RETRIES = 50    # 429s for a single message before marking it error
MAX_NOT_READY       = 10      # search "index not ready" (202) retries
UNKNOWN_STREAK_STOP = 10      # stop if N unclassified responses in a row
REQUEST_TIMEOUT_S   = 20

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DB_PATH   = os.path.join(PROJECT_DIR, "state.db")
LOG_DIR   = os.path.join(PROJECT_DIR, "logs")
STOP_FILE = os.path.join(PROJECT_DIR, "STOP")
ENV_FILE  = os.path.join(PROJECT_DIR, ".env")


def _load_env_file(path):
    """Minimal .env reader (KEY=VALUE lines). Never overrides real env vars."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                val = val[1:-1]
            os.environ.setdefault(key, val)


def _apply_env_overrides():
    g = globals()
    for name, val in list(g.items()):
        if not name.isupper() or name == "PROJECT_DIR":
            continue
        if isinstance(val, (int, float, str)) and not isinstance(val, bool):
            env = os.environ.get("CLEANER_" + name)
            if env is not None:
                g[name] = type(val)(env)


_load_env_file(ENV_FILE)
_apply_env_overrides()
