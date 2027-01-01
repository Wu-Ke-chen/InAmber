"""Auto-detects installed browsers and extracts the login cookies of a Site."""

import contextlib
import fcntl
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from .config import Config
from .sites import Site
from .system import ProcessManager, atomic_write_lines

_SNAPSHOT_TRIES = 3  # attempts to get a consistent copy of a live browser database
_SNAPSHOT_PREFIX = "xdl-cookies-"
# Seconds. A copy of a database lives for a second or two, so an older one was left by a killed run. The copy that
# cookie_args() makes for yt-dlp lives as long as one run of it, which can take hours: see _in_use().
_SNAPSHOT_MAX_AGE = 600
# Bytes free in $XDG_RUNTIME_DIR for it to be used: more than any browser's cookie database takes.
_SNAPSHOT_ROOM = 32 << 20


def _xdg_config_home() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def _snapshot_folder() -> str:
    """Where copies of browser cookie databases and of logins go. A database holds every cookie of the browser (in plain
    text for Firefox), so prefer $XDG_RUNTIME_DIR: in memory, only this user can enter it, emptied at logout. Otherwise
    (or when it is another user's, as after su, or full) the temp folder, which may be on disk, or the project folder's
    .tmp/ when /tmp is noexec (see the launch script)."""
    run = os.environ.get("XDG_RUNTIME_DIR")
    if run and os.path.isdir(run) and os.access(run, os.W_OK) and shutil.disk_usage(run).free >= _SNAPSHOT_ROOM:
        return run
    return tempfile.gettempdir()


@contextlib.contextmanager
def _in_use(folder: str):
    """Locks *folder*, a copy, while a run of yt-dlp uses it: an instance of the program in another project folder would
    take it for one left behind after 10 minutes, and yt-dlp fails at its end when its cookies file is gone."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        with contextlib.suppress(OSError):  # a file system without locks
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _remove_stale_snapshots():
    """Removes the copies that runs killed while holding one (SIGKILL, power loss) left behind. Never raises. Both
    folders of _snapshot_folder() are looked through: which one it takes can differ from run to run."""
    now = time.time()
    entries = []
    for folder in (os.environ.get("XDG_RUNTIME_DIR"), tempfile.gettempdir()):
        with contextlib.suppress(OSError):
            entries += os.scandir(folder) if folder else []
    for entry in entries:
        try:
            if not entry.name.startswith(_SNAPSHOT_PREFIX) or not entry.is_dir(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if st.st_uid == os.getuid() and now - st.st_mtime > _SNAPSHOT_MAX_AGE:
                fd = os.open(entry.path, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue  # _in_use()
                except OSError:
                    pass  # a file system without locks: only the age counts
                finally:
                    os.close(fd)
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass


# SQL for the current time in seconds since 1970, and for the expiry of a Firefox cookie in the same unit: Firefox 142
# (database schema 16) stores milliseconds, earlier versions seconds (yt-dlp reads it the same way). 0 or NULL: none.
_NOW_SQL = "CAST(strftime('%s', 'now') AS INTEGER)"
_FIREFOX_EXPIRY_SQL = "(expiry / CASE WHEN (SELECT user_version FROM pragma_user_version) >= 16 THEN 1000 ELSE 1 END)"


# What yt-dlp prints when it cannot get the key of Chromium's cookies or decrypt one (not "ERROR: [extractor] ...",
# which is about the request). Only logged: with a wrong key from the keyring it may print nothing at all.
_COOKIE_PROBLEM = re.compile(r"ERROR: (?!\[)|WARNING: (failed to decrypt|cannot decrypt|unknown cookie version)")


def _host_sql(column: str, domains: tuple[str, ...]) -> tuple[str, list[str]]:
    """SQL condition matching cookie hosts of *domains* (and their subdomains) exactly, and its parameters.

    A plain LIKE '%x.com%' would also match unrelated sites such as netflix.com,
    dropbox.com or box.com and leak their session cookies into cookies.txt.
    """
    exact = [host for d in domains for host in (d, f".{d}")]
    subs = " OR ".join(f"{column} LIKE ?" for _ in domains)
    return f"({column} IN ({', '.join('?' * len(exact))}) OR {subs})", exact + [f"%.{d}" for d in domains]


class BrowserCookieManager:
    """Auto-detects system browsers and extracts the login cookies of one *site*."""

    _CHROMIUM_DIRS: ClassVar[dict[str, str]] = {
        "chrome": "google-chrome",
        "chromium": "chromium",
        "brave": os.path.join("BraveSoftware", "Brave-Browser"),
        "opera": "opera",
        "edge": "microsoft-edge",
        "vivaldi": "vivaldi",
    }
    _CHROMIUM_FLATPAK_IDS: ClassVar[dict[str, str]] = {
        "chrome": "com.google.Chrome",
        "chromium": "org.chromium.Chromium",
        "brave": "com.brave.Browser",
        "opera": "com.opera.Opera",
        "edge": "com.microsoft.Edge",
        "vivaldi": "com.vivaldi.Vivaldi",
    }

    @classmethod
    def _browser_roots(cls, browser: str) -> list[str]:
        home = os.path.expanduser("~")
        cfg = _xdg_config_home()
        if browser == "firefox":
            return [
                os.path.join(cfg, "mozilla", "firefox"),  # Firefox 147+ (XDG layout)
                os.path.join(home, ".mozilla", "firefox"),  # classic layout
                os.path.join(home, "snap", "firefox", "common", ".mozilla", "firefox"),
                os.path.join(home, ".var", "app", "org.mozilla.firefox", ".mozilla", "firefox"),
                os.path.join(home, ".var", "app", "org.mozilla.firefox", "config", "mozilla", "firefox"),
            ]
        sub = cls._CHROMIUM_DIRS.get(browser)
        if not sub:
            return []
        roots = [os.path.join(cfg, sub)]
        if browser == "chromium":
            roots.append(os.path.join(home, "snap", "chromium", "common", "chromium"))
        if browser == "brave":
            roots.append(os.path.join(home, "snap", "brave", "current", ".config", sub))
        flatpak_id = cls._CHROMIUM_FLATPAK_IDS.get(browser)
        if flatpak_id:
            roots.append(os.path.join(home, ".var", "app", flatpak_id, "config", sub))
        return roots

    def __init__(self, logger: logging.Logger, site: Site):
        self._logger = logger
        self.site = site
        self._detected_browser: str | None = None
        self._detected_profile: str | None = None
        self._cookie_args: list[str] | None = None

    @property
    def cookies_file(self) -> str:
        return os.path.join(Config.BASE_PATH, self.site.cookies_name)

    # -- helpers --
    @staticmethod
    def _newest_first(paths) -> list[Path]:
        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        return sorted(set(paths), key=mtime, reverse=True)

    def _cookie_dbs(self, browser: str) -> list[Path]:
        dbs = []
        for root in self._browser_roots(browser):
            if not os.path.isdir(root):
                continue
            r = Path(root)
            if browser == "firefox":
                patterns = ("*/cookies.sqlite", "Profiles/*/cookies.sqlite")
            else:
                patterns = ("Cookies", "Network/Cookies", "*/Cookies", "*/Network/Cookies")
            for pattern in patterns:
                dbs.extend(p for p in r.glob(pattern) if p.is_file())
        return self._newest_first(dbs)

    @staticmethod
    def _profile_dir(browser: str, db_path: Path) -> str:
        parent = db_path.parent
        if browser != "firefox" and parent.name == "Network":
            parent = parent.parent
        return str(parent)

    @staticmethod
    def _query_copy(db_path: Path, sql: str, params: list[str] | tuple = ()) -> list[tuple]:
        """Runs *sql* with *params* on a private copy of the (possibly locked) browser database.

        The db and its -wal cannot be copied atomically; if the browser checkpoints in
        between, the pair is inconsistent ("malformed"), so take the snapshot again.
        """
        folder = _snapshot_folder()
        _remove_stale_snapshots()
        for attempt in range(1, _SNAPSHOT_TRIES + 1):
            with tempfile.TemporaryDirectory(prefix=_SNAPSHOT_PREFIX, dir=folder) as tmpdir:
                tmp_db = os.path.join(tmpdir, "cookies.db")
                shutil.copyfile(str(db_path), tmp_db)
                # Recently written cookies may still live in the write-ahead log.
                wal = str(db_path) + "-wal"
                if os.path.exists(wal):
                    shutil.copyfile(wal, tmp_db + "-wal")
                conn = sqlite3.connect(tmp_db)
                try:
                    return conn.execute(sql, params).fetchall()
                except sqlite3.DatabaseError as e:
                    if "malformed" not in str(e) or attempt == _SNAPSHOT_TRIES:
                        raise
                finally:
                    conn.close()
            time.sleep(0.2)
        return []  # unreachable: the last attempt returns or raises

    def _db_has_login(self, browser: str, db_path: Path) -> bool | None:
        """True if *db_path* holds the site's login cookie and it has not expired: a browser nobody has opened since its
        login ran out still keeps the cookie, and must not win over a valid cookies file or another browser. None if
        the database cannot be read, so that nothing is known about it."""
        if browser == "firefox":
            table, column = "moz_cookies", "host"
            unexpired = f"(expiry IS NULL OR expiry = 0 OR {_FIREFOX_EXPIRY_SQL} > {_NOW_SQL})"
        else:
            # Cookie names are stored unencrypted in Chromium databases. expires_utc counts microseconds since
            # 1601-01-01 (11644473600 s before 1970); 0 is a session cookie.
            table, column = "cookies", "host_key"
            unexpired = f"(expires_utc = 0 OR expires_utc > ({_NOW_SQL} + 11644473600) * 1000000)"
        hosts, params = _host_sql(column, self.site.cookie_domains)
        sql = f"SELECT COUNT(*) FROM {table} WHERE {hosts} AND name = ? AND {unexpired}"
        try:
            return self._query_copy(db_path, sql, [*params, self.site.login_cookie])[0][0] > 0
        except (sqlite3.Error, OSError, IndexError) as e:
            self._logger.debug("Cannot inspect %s: %s", db_path, e)
            return None

    def _installed_browsers(self) -> list[str]:
        return [b for b in Config.SUPPORTED_BROWSERS if any(os.path.isdir(r) for r in self._browser_roots(b))]

    def detect_browser(self) -> str | None:
        """Returns the first browser (and remembers the profile) holding a login cookie."""
        if self._detected_browser:
            return self._detected_browser

        for browser in self._installed_browsers():
            for db_path in self._cookie_dbs(browser):
                if self._db_has_login(browser, db_path):
                    self._detected_browser = browser
                    self._detected_profile = self._profile_dir(browser, db_path)
                    self._logger.info(
                        "Detected browser logged into %s: %s (%s)", self.site.name, browser, self._detected_profile
                    )
                    return browser

        self._logger.warning("! No browser logged into %s was detected.", self.site.name)
        return None

    @staticmethod
    def _browser_spec(browser: str, profile: str | None) -> str:
        # yt-dlp syntax BROWSER[:PROFILE]; an explicit profile path makes yt-dlp read the
        # profile that actually holds the login instead of the most recently used one.
        return f"{browser}:{profile}" if profile else browser

    def _read_firefox_cookies(self, db_path: Path) -> list[tuple]:
        hosts, params = _host_sql("host", self.site.cookie_domains)
        return self._query_copy(
            db_path,
            "SELECT host, "
            "CASE WHEN host LIKE '.%' THEN 'TRUE' ELSE 'FALSE' END, "
            "path, "
            "CASE WHEN isSecure THEN 'TRUE' ELSE 'FALSE' END, "
            f"COALESCE({_FIREFOX_EXPIRY_SQL}, 0), name, value "  # a cookies file counts seconds
            f"FROM moz_cookies WHERE {hosts}",
            params,
        )

    def _export_firefox_cookies(self, db_path: Path, path: str) -> bool | None:
        """Writes the site's cookies of the Firefox database *db_path* to *path* (Netscape format, 0600).

        False if they hold no login cookie; None if they cannot be read or written.
        """
        try:
            rows = self._read_firefox_cookies(db_path)
        except (sqlite3.Error, OSError) as e:
            self._logger.debug("Failed to read Firefox cookies: %s", e)
            return None
        if self.site.login_cookie not in {row[5] for row in rows}:
            return False

        lines = [
            "# Netscape HTTP Cookie File",
            f"# Auto-exported from Firefox - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]
        for row in rows:
            fields = [str(c) for c in row]
            # Tabs / newlines inside a field would corrupt the Netscape format.
            if any(ch in fld for fld in fields for ch in "\t\r\n"):
                continue
            lines.append("\t".join(fields))
        try:
            # 0600: the file contains the account session token.
            atomic_write_lines(path, lines, mode=0o600)
        except OSError as e:
            self._logger.warning("! Cannot write %s: %s", path, e)
            return None
        return True

    def get_cookie_args(self) -> list[str]:
        """Returns the yt-dlp cookie arguments resolved by ensure_cookies()."""
        if self._cookie_args is None:
            self.ensure_cookies()
        return list(self._cookie_args or [])

    @contextlib.contextmanager
    def cookie_args(self):
        """Yields the yt-dlp cookie arguments for one run of yt-dlp: those of get_cookie_args(), except that for the
        cookies file and for Firefox they name a copy made right now, in a private folder that is deleted when the run
        ends: the copy holds the session token.

        The cookies file: yt-dlp writes its cookies back into the file it is given (over a new export made meanwhile, or
        cut short by Stop or a full disk) and prints the lines it cannot load, so it gets a copy of those it can. It
        never gets the file itself: without a copy it gets no cookies.

        Firefox: yt-dlp reads its cookies.sqlite but not its write-ahead log, where a login of the last minutes still is,
        so the copy of the site's cookies is made from both. Without a copy, yt-dlp reads Firefox itself; after a logout
        since the batch started it gets no cookies at all.
        """
        args = self.get_cookie_args()
        from_file = args == ["--cookies", self.cookies_file]
        if not from_file and (self._detected_browser != "firefox" or not self.is_using_browser("firefox")):
            yield args
            return
        folder = _snapshot_folder()
        _remove_stale_snapshots()
        try:
            private = tempfile.TemporaryDirectory(prefix=_SNAPSHOT_PREFIX, dir=folder, ignore_cleanup_errors=True)
        except OSError as e:
            self._logger.warning("! Cannot write %s: %s", folder, e)
            yield [] if from_file else args
            return
        with private as tmpdir, _in_use(tmpdir):
            path = os.path.join(tmpdir, "cookies.txt")
            if from_file:
                copied = self._copy_cookies_file(path)
                args = []  # never the user's own file
            else:
                copied = self._export_firefox_cookies(Path(self._detected_profile) / "cookies.sqlite", path)
                if copied is False:  # logged out: a guest, not every cookie Firefox has
                    args = []
            yield ["--cookies", path] if copied else args

    def is_using_browser(self, browser: str) -> bool:
        args = self._cookie_args or []
        return len(args) == 2 and args[0] == "--cookies-from-browser" and args[1].split(":", 1)[0] == browser

    def ensure_cookies(self) -> bool:
        """Resolves the cookie source once; every download then uses the same, verified source."""
        if not self.site.login_cookie:
            # Nothing tells whether a browser is logged into such a site (GENERIC in sites.py), so no browser is looked
            # for: the user picks one in Settings, or none. _check_cookies_file() must not run either: with no
            # cookies_name, cookies_file is the project folder itself, which it would chmod 0600. Nor is
            # _detected_browser set, or cookie_args() would copy Firefox's cookies of no domain at all for every run.
            self._cookie_args = self._chosen_browser_args()
            return True
        browser = self.detect_browser()

        if browser:
            spec = self._browser_spec(browser, self._detected_profile)
            # Firefox cookies are plain sqlite: no probe needed, cookie_args() copies them for every run of yt-dlp.
            # Chromium's are encrypted: only yt-dlp can read them.
            if browser == "firefox" or self._test_browser_cookies(spec):
                self._logger.info("✓ Browser cookies available (%s), will be used automatically", browser)
                self._cookie_args = ["--cookies-from-browser", spec]
                return True
            self._logger.warning(
                "! yt-dlp did not get the %s login from %s, trying fallback...", self.site.name, browser
            )

        if self._check_cookies_file():
            self._cookie_args = ["--cookies", self.cookies_file]
            return True

        # Last resort: an installed browser whose login could not be read from its database (e.g. unknown layout) or
        # was not got by yt-dlp from the one tried first. Use it only if yt-dlp gets the login.
        for other in self._installed_browsers():
            if other == browser:
                continue
            spec = self._last_resort_spec(other)
            if spec and self._test_browser_cookies(spec):
                self._logger.info("✓ Browser cookies available (%s), will be used automatically", other)
                self._cookie_args = ["--cookies-from-browser", spec]
                return True

        self._logger.warning(
            "! Cannot acquire cookies, will attempt download as guest (success rate is extremely low)."
        )
        self._logger.warning("   It is recommended to log into %s in your browser and try again.", self.site.name)
        self._cookie_args = []
        return False

    def _last_resort_spec(self, browser: str) -> str | None:
        """What of *browser* the last resort may give yt-dlp, which gets every cookie of it: the profile that holds the
        login (another browser's failed), else one whose database cannot be read; all of *browser* if no database is
        found, as yt-dlp may know where it is. None for a browser known not to be logged in."""
        dbs = self._cookie_dbs(browser)
        if not dbs:
            return browser
        unreadable = None
        for db_path in dbs:
            has_login = self._db_has_login(browser, db_path)
            if has_login:
                return self._browser_spec(browser, self._profile_dir(browser, db_path))
            if has_login is None:
                unreadable = unreadable or db_path
        return self._browser_spec(browser, self._profile_dir(browser, unreadable)) if unreadable else None

    def _chosen_browser_args(self) -> list[str]:
        """The yt-dlp arguments for the browser chosen in Settings for the sites without a login cookie: [] (a guest)
        when none is chosen or yt-dlp cannot read any of its cookies."""
        browser = Config.OTHER_SITES_BROWSER
        if not browser:
            return []
        # The profile used last, so that a Flatpak or Snap one is found too; without one yt-dlp looks by itself.
        dbs = self._cookie_dbs(browser)
        spec = self._browser_spec(browser, self._profile_dir(browser, dbs[0]) if dbs else None)
        if self._test_browser_cookies(spec):
            self._logger.info("✓ Browser cookies available (%s), will be used automatically", browser)
            return ["--cookies-from-browser", spec]
        self._logger.warning(
            "! Could not read any cookies from %s (Settings → Advanced): other sites are downloaded as a guest.",
            browser,
        )
        return []

    def _test_browser_cookies(self, spec: str) -> bool:
        """True if yt-dlp gets cookies from the browser of *spec*; for a site with a login cookie, the login itself.
        Chromium encrypts cookies with a key in the system's keyring: without it, or with a wrong one, yt-dlp reports
        cookies extracted all the same, and the login is empty or missing."""
        try:
            # yt-dlp writes what it loaded into this file, which exists in memory only: it holds every cookie of the
            # browser in plain text.
            with open(os.memfd_create("inamber-cookies"), "w+", encoding="utf-8", errors="replace") as loaded:
                loaded.write("# Netscape HTTP Cookie File\n")  # without it yt-dlp takes this for no cookies file
                loaded.flush()
                save = ["--cookies", f"/proc/self/fd/{loaded.fileno()}"] if self.site.login_cookie else []
                result = ProcessManager.run(
                    [
                        Config.YT_DLP_EXE,
                        "--ignore-config",
                        "--cookies-from-browser",
                        spec,
                        *save,
                        "--simulate",
                        "--skip-download",
                        "--",
                        self.site.probe_url,
                    ],
                    timeout=Config.COOKIE_TEST_TIMEOUT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    pass_fds=(loaded.fileno(),),
                )
                if not self.site.login_cookie:  # no telling which cookies matter: that it read any is all
                    m = re.search(r"Extracted (\d+) cookies from", (result.stdout or "") + (result.stderr or ""))
                    return bool(m and int(m.group(1)) > 0)
                loaded.seek(0)
                rows = [line.rstrip("\n").split("\t") for line in loaded]
        except (OSError, subprocess.TimeoutExpired) as e:  # not a Stop (ShutdownRequested): that goes through
            self._logger.debug("Cookie extraction test failed for %s: %s", spec, e)
            return False

        domains = tuple(f".{d}" for d in self.site.cookie_domains)
        names = {row[5] for row in rows if len(row) == 7 and row[6] and f".{row[0].lstrip('.')}".endswith(domains)}
        if {self.site.login_cookie, *self.site.required_cookies} <= names:
            return True
        for line in (result.stderr or "").splitlines():
            if _COOKIE_PROBLEM.match(line):
                self._logger.warning("  yt-dlp: %s", line)
        return False

    def _check_cookies_file(self) -> bool:
        name, path = self.site.cookies_name, self.cookies_file
        if not os.path.exists(path):
            self._logger.warning("! %s not found, will attempt download as guest.", name)
            return False

        # The file holds a session token: make sure other users cannot read it.
        try:
            if os.stat(path).st_mode & 0o077:
                os.chmod(path, 0o600)
        except OSError as e:
            self._logger.warning("! Cannot restrict %s to your user (mode 0600): %s", name, e)

        try:
            rows, left_out = self._cookies_file_rows()
        except (OSError, UnicodeDecodeError) as e:
            self._logger.warning("! Cannot read %s: %s", name, e)
            return False
        if left_out:
            self._logger.warning(
                "! %s: %d line(s) are not in the Netscape format and are left out, the first is line %d.",
                name,
                len(left_out),
                left_out[0],
            )

        if self._login_missing(rows):
            self._logger.warning(
                "   %s restricts media access for guests. Most videos will fail to download.", self.site.name
            )
            self._logger.warning(
                "   Please log into the site in your browser first; the downloader will automatically read the browser cookies."
            )
            return False

        self._logger.info("✓ %s authentication is valid (%s)", name, " + ".join(self.site.required_cookies))
        return True

    def _login_missing(self, rows: list[list[str]]) -> bool:
        names = {row[5] for row in rows}
        missing = [c for c in self.site.required_cookies if c not in names]
        if missing:
            self._logger.warning("! %s is missing key login cookies: %s", self.site.cookies_name, ", ".join(missing))
        return bool(missing)

    def _cookies_file_rows(self) -> tuple[list[list[str]], list[int]]:
        """The cookies of the cookies file that yt-dlp can load, and the numbers of the other lines. yt-dlp prints a line
        it cannot load, value included, and refuses the whole file where the second column says otherwise than the domain
        about starting with a dot: that column is made from the domain here. Raises OSError, UnicodeDecodeError."""
        rows: list[list[str]] = []
        left_out: list[int] = []
        with open(self.cookies_file, encoding="utf-8-sig") as f:  # -sig: without the byte order mark of some editors
            for number, line in enumerate(f, 1):
                line = line.rstrip("\n").removeprefix("#HttpOnly_")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                try:
                    domain, _, path, secure, expiry, name, value = line.split("\t")
                    expiry = str(max(0, int(float(expiry or 0))))  # 0: a session cookie; so is -1 in some exports
                except (ValueError, OverflowError):
                    left_out.append(number)
                    continue
                rows.append([domain, "TRUE" if domain.startswith(".") else "FALSE", path, secure, expiry, name, value])
        return rows, left_out

    def _copy_cookies_file(self, path: str) -> bool:
        """Writes what yt-dlp can load of the cookies file to *path* (Netscape format, 0600). False if it cannot, or if
        the file holds no login any more: another export can have replaced it since the batch started."""
        try:
            rows, _ = self._cookies_file_rows()
            if self._login_missing(rows):
                return False
            atomic_write_lines(path, ["# Netscape HTTP Cookie File", *map("\t".join, rows)], mode=0o600)
        except (OSError, UnicodeDecodeError) as e:
            self._logger.warning("! Cannot copy %s for yt-dlp: %s", self.site.cookies_name, e)
            return False
        return True
