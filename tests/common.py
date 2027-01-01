"""
Shared test infrastructure for InAmber.

Importing this module:
  * points HOME / XDG_CONFIG_HOME at a throw-away sandbox, so the tests can never read the
    real browser profiles of the user, and
  * registers an atexit hook that deletes the sandbox.

Every test additionally runs in its own temp "base" directory (see Base.setUp), so the real
project files (download_queue.txt, cookies.txt, logs, yt-dlp, ffmpeg, ...) are never touched.
"""

import atexit
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import traceback
import unittest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

# A git that runs the tests (a hook, "rebase --exec", "bisect run") points every git command at its own repository
# through these: the tests' git, in its throw-away repositories, then changed that one. tools/check.sh drops them too.
for name in (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_CONFIG_PARAMETERS",
):
    os.environ.pop(name, None)

SANDBOX = tempfile.mkdtemp(prefix="xdl_test_")
SANDBOX_HOME = os.path.join(SANDBOX, "home")
SANDBOX_CONFIG = os.path.join(SANDBOX_HOME, ".config")
os.makedirs(SANDBOX_CONFIG)
os.environ["HOME"] = SANDBOX_HOME
os.environ["XDG_CONFIG_HOME"] = SANDBOX_CONFIG
atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)

# Imported only now: the sandbox above has to exist before any inamber module is loaded. What the test modules take
# from here is re-exported.
from inamber import sites
from inamber.config import Config
from inamber.cookies import BrowserCookieManager
from inamber.dependencies import EnvManager
from inamber.downloader import DownloaderCore, DownloadThread
from inamber.system import (
    LockManager,
    ProcessManager,
    QueueManager,
    ShutdownRequested,
    atomic_write_lines,
    merge_unique,
    read_lines,
    setup_logger,
)

# Intentional re-exports for the test modules: pyflakes ignores noqa comments but counts names listed here as used.
__all__ = [
    "BrowserCookieManager",
    "Config",
    "DownloadThread",
    "DownloaderCore",
    "EnvManager",
    "LockManager",
    "ProcessManager",
    "QueueManager",
    "ShutdownRequested",
    "atomic_write_lines",
    "merge_unique",
    "read_lines",
    "setup_logger",
    "sites",
]

# Without any handler Python prints WARNING+ records to stderr; those are expected here.
logging.getLogger("inamber").addHandler(logging.NullHandler())

REAL_YTDLP = os.path.join(PROJECT, "yt-dlp")

FAKE_YTDLP = (
    textwrap.dedent("""\
    #!/usr/bin/env bash
    # Fake yt-dlp: behaviour is selected by a word in the URL.
    echo "$@" >> "$(dirname "$0")/calls.log"
    url="${@: -1}"
    case "$url" in
      *ok*)       echo "[download] done"; exit 0 ;;
      *gone*)     echo "ERROR: [twitter] This tweet is unavailable" >&2; exit 1 ;;
      *flaky*)    echo "ERROR: HTTP Error 500" >&2; exit 1 ;;
      *slow*)     sleep 30; exit 0 ;;
      *)          exit 0 ;;
    esac
    """)
    + "# padding "
    + "x" * 2048
    + "\n"
)  # > 1 KiB so EnvManager treats it as a real binary

# `dns` hosts fail like a dead network, `gone` hosts like a deleted tweet, `slow` hosts never finish in time.
BY_HOST = """\
    echo "$@" >> "$(dirname "$0")/calls.log"
    case "${@: -1}" in
      *dns*)  echo "ERROR: Unable to download webpage: <urlopen error [Errno -3] Temporary failure in name resolution>" >&2; exit 1 ;;
      *gone*) echo "ERROR: [twitter] This tweet is unavailable" >&2; exit 1 ;;
      *slow*) sleep 30 ;;
    esac"""


def write_fake_ytdlp(body: str):
    """Replaces the fake yt-dlp with a script running *body* (padded past the 1 KiB 'real binary' check)."""
    with open(Config.YT_DLP_EXE, "w") as f:
        f.write("#!/usr/bin/env bash\n" + textwrap.dedent(body) + "\n# padding " + "x" * 2048 + "\n")
    os.chmod(Config.YT_DLP_EXE, 0o755)


def point_config_to(base):
    """Redirects every path in Config to *base* and disables real network downloads."""
    Config.BASE_PATH = base
    Config.DOWNLOAD_DIR = base
    Config.MISSING_DOWNLOAD_DIR = None
    Config.YT_DLP_EXE = os.path.join(base, "yt-dlp")
    Config.FFMPEG_EXE = os.path.join(base, "ffmpeg")
    Config.LIST_FILE = os.path.join(base, "download_queue.txt")
    Config.FAILED_FILE = os.path.join(base, "failed_urls.txt")
    Config.LOCK_FILE = os.path.join(base, "downloader.lock")
    Config.LOG_FILE = os.path.join(base, "download.log")
    Config.PROCESSING_FILE = os.path.join(base, ".processing.list")
    Config.SETTINGS_FILE = os.path.join(base, "settings.json")
    Config.SETTINGS_PROBLEM = None
    Config.FFMPEG_ARCHIVE = os.path.join(base, "_ffmpeg_temp.tar.xz")
    Config.DENO_EXE = os.path.join(base, "deno")
    Config.DENO_ARCHIVE = os.path.join(base, "_deno_temp.zip")
    Config.YT_DLP_URL = "http://127.0.0.1:9/yt-dlp"  # unreachable -> fast failure
    Config.FFMPEG_URL = "http://127.0.0.1:9/ffmpeg.tar.xz"
    Config.DENO_URL = "http://127.0.0.1:9/deno.zip"
    Config.HTTP_TIMEOUT = 3
    Config.COOKIE_TEST_TIMEOUT = 90
    Config.UPDATE_TIMEOUT = 300
    Config.TOOL_CHECK_TIMEOUT = 60
    Config.MAX_RETRIES = 3
    Config.RETRY_DELAY = 5
    Config.MERGE_FORMAT = "mp4"
    Config.LANGUAGE = "en"
    Config.STYLE = "dark"  # the default would ask the desktop the tests run on
    Config.OTHER_SITES_BROWSER = ""
    Config.CHOOSER_SCRIPT = ""  # the chooser of the desktop would open a window of the machine the tests run on


def cookies_path():
    """Where the (redirected) cookies fallback file of the X site lives."""
    return os.path.join(Config.BASE_PATH, sites.X.cookies_name)


def git_ignores(path: str) -> bool | None:
    """Whether .gitignore covers *path*, judged by its patterns alone (also for a file that is already tracked).

    None when this is not a git checkout (e.g. a release tarball) or git is missing.
    """
    try:
        inside = subprocess.run(
            ["git", "-C", PROJECT, "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    if inside.returncode != 0:
        return None
    ignored = subprocess.run(["git", "-C", PROJECT, "check-ignore", "-q", "--no-index", "--", path], check=False)
    return ignored.returncode == 0


def skip_where_check_sh_cannot_run(test: unittest.TestCase):
    """tools/check.sh needs GNU timeout: the one of busybox (Alpine) has no --foreground."""
    if subprocess.run(["timeout", "--foreground", "9", "true"], capture_output=True, check=False).returncode:
        test.skipTest("timeout does not know --foreground")


def reset_shutdown():
    """ProcessManager remembers kill_all() and a Stop (cancel()) for the whole process; clear both between tests."""
    ProcessManager._shutdown.clear()
    ProcessManager.clear_cancel()


def process_alive(pid):
    """True while *pid* is running.

    A zombie (Z, waiting to be reaped) is dead. So is state X: for an instant between "zombie" and "gone",
    while init reaps the process, /proc reports X. Counting only Z as dead made a test fail about once in
    250 kills although the process was gone.
    """
    try:
        with open(f"/proc/{pid}/stat", errors="replace") as f:  # the process name in it need not be UTF-8
            return f.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X", "x")
    except (FileNotFoundError, ProcessLookupError):
        return False


def close_app(app, **kwargs):
    """Closes *app* the way the [X] of its window does (kwargs go to App._on_closing()). A cleanup must not replace the
    failure of the test it belongs to, so what closing raises is printed, not raised."""
    try:
        app._on_closing(**kwargs)
    except Exception:  # noqa: BLE001 - see above
        traceback.print_exc()


def force_close_app(app):
    """close_app() for a test that stopped half way: no dialog, whatever state the window is in."""
    try:
        if not app._closing:
            ProcessManager.kill_all()
            app._lock.release()
            app._shutdown_ui()
    except Exception:  # noqa: BLE001 - see close_app()
        traceback.print_exc()


def make_logger():
    lg = logging.getLogger("inamber_test")
    lg.handlers.clear()
    lg.addHandler(logging.NullHandler())
    lg.setLevel(logging.DEBUG)
    return lg


def install_fake_tools(base=None):
    """Writes a fake yt-dlp and a fake ffmpeg into Config's (already redirected) paths."""
    with open(Config.YT_DLP_EXE, "w") as f:
        f.write(FAKE_YTDLP)
    os.chmod(Config.YT_DLP_EXE, 0o755)
    with open(Config.FFMPEG_EXE, "wb") as f:
        f.write(b"\0" * 4096)
    os.chmod(Config.FFMPEG_EXE, 0o755)


def read_calls(base):
    """Lines the fake yt-dlp recorded (one per invocation)."""
    try:
        with open(os.path.join(base, "calls.log")) as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


class Base(unittest.TestCase):
    def setUp(self):
        reset_shutdown()
        self.base = tempfile.mkdtemp(prefix="base_", dir=SANDBOX)
        point_config_to(self.base)
        self.log = make_logger()

    def install_fake_tools(self):
        install_fake_tools()

    def calls(self):
        return read_calls(self.base)


def make_firefox_profile(root, name, cookies):
    """Creates <root>/<name>/cookies.sqlite with (name, value, host) rows; returns the profile dir."""
    prof = os.path.join(root, name)
    os.makedirs(prof, exist_ok=True)
    db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
    db.execute(
        "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, originAttributes TEXT NOT NULL DEFAULT '', "
        "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, lastAccessed INTEGER, "
        "creationTime INTEGER, isSecure INTEGER, isHttpOnly INTEGER, inBrowserElement INTEGER DEFAULT 0, "
        "sameSite INTEGER DEFAULT 0, schemeMap INTEGER DEFAULT 0)"
    )
    for n, v, h in cookies:
        db.execute(
            "INSERT INTO moz_cookies (name,value,host,path,expiry,isSecure,isHttpOnly) "
            "VALUES (?,?,?,'/',9999999999,1,1)",
            (n, v, h),
        )
    db.commit()
    db.close()
    return prof


def make_chromium_cookies(path, cookies):
    """Creates a Chromium-style Cookies database with (name, host_key[, expires_utc]) rows.

    expires_utc counts microseconds since 1601-01-01 UTC, as in Chromium; 0 (the default) is a session cookie.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB, path TEXT, "
        "expires_utc INTEGER NOT NULL DEFAULT 0)"
    )
    for n, h, *expires in cookies:
        db.execute("INSERT INTO cookies VALUES (?,?,x'00','/',?)", (h, n, expires[0] if expires else 0))
    db.commit()
    db.close()
