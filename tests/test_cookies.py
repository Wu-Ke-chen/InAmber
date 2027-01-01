"""cookies.py: finding the browser profile (or the cookies file) that holds the login."""

import dataclasses
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from common import (
    REAL_YTDLP,
    SANDBOX,
    SANDBOX_CONFIG,
    SANDBOX_HOME,
    Base,
    BrowserCookieManager,
    Config,
    DownloaderCore,
    ProcessManager,
    ShutdownRequested,
    cookies_path,
    make_chromium_cookies,
    make_firefox_profile,
    sites,
    write_fake_ytdlp,
)

TAB = "\t"


class TestCookies(Base):
    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        os.environ["HOME"] = self.home
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.home, ".config")

    def tearDown(self):
        os.environ["HOME"] = SANDBOX_HOME
        os.environ["XDG_CONFIG_HOME"] = SANDBOX_CONFIG

    def test_no_false_positive_from_lookalike_hosts(self):
        # Old query (LIKE '%x.com%') matched netflix.com / box.com -> wrong browser + leaked cookies
        prof = make_firefox_profile(
            os.path.join(self.home, ".mozilla", "firefox"),
            "p.default",
            [("auth_token", "BOX", ".box.com"), ("sess", "N", ".netflix.com")],
        )
        m = BrowserCookieManager(self.log, sites.X)
        self.assertIsNone(m.detect_browser())
        exported = os.path.join(self.base, "exported.txt")
        self.assertFalse(m._export_firefox_cookies(Path(prof) / "cookies.sqlite", exported))
        self.assertFalse(os.path.exists(exported))

    def test_what_a_site_names_reaches_the_database_as_values_not_as_sql(self):
        site = dataclasses.replace(sites.X, login_cookie="it's")
        prof = make_firefox_profile(self.base, "p", [("it's", "1", ".x.com")])
        self.assertTrue(BrowserCookieManager(self.log, site)._db_has_login("firefox", Path(prof) / "cookies.sqlite"))

    def test_firefox_xdg_detect_and_export(self):
        root = os.path.join(self.home, ".config", "mozilla", "firefox")  # Firefox 147+ layout
        make_firefox_profile(root, "old.default", [("sess", "N", ".netflix.com")])
        prof = make_firefox_profile(
            root,
            "main.default-release",
            [
                ("auth_token", "AAA", ".x.com"),
                ("ct0", "BBB", ".x.com"),
                ("guest_id", "G", "twitter.com"),
                ("sess", "NETFLIX", ".netflix.com"),
                ("auth_token", "BOX", ".box.com"),
                ("k", "SUB", "api.x.com"),
            ],
        )
        m = BrowserCookieManager(self.log, sites.X)
        self.assertEqual(m.detect_browser(), "firefox")
        self.assertEqual(m._detected_profile, prof)
        self.assertTrue(m.ensure_cookies())
        import http.cookiejar

        with m.cookie_args() as args:  # what one run of yt-dlp gets
            self.assertEqual(args[0], "--cookies")
            with open(args[1], encoding="utf-8") as f:
                content = f.read()
            mode = stat.S_IMODE(os.stat(args[1]).st_mode)
            jar = http.cookiejar.MozillaCookieJar(args[1])
            jar.load(ignore_expires=True)  # loadable as a cookie jar
        self.assertFalse(os.path.exists(args[1]))  # gone when the run is over
        self.assertTrue(content.startswith("# Netscape HTTP Cookie File"))
        self.assertIn("\tauth_token\tAAA", content)
        self.assertIn("\tct0\tBBB", content)
        self.assertIn("twitter.com\tFALSE", content)
        self.assertIn("api.x.com", content)
        self.assertNotIn("NETFLIX", content)
        self.assertNotIn("BOX", content)
        self.assertEqual(mode, 0o600)
        self.assertEqual({c.name for c in jar}, {"auth_token", "ct0", "guest_id", "k"})

    def test_a_firefox_profile_below_profiles_is_found(self):
        # yt-dlp finds it there. Without it, a login there was lost to a profile logged out beside "Profiles".
        root = os.path.join(self.home, ".mozilla", "firefox")
        make_firefox_profile(root, "out.default", [("sess", "N", ".netflix.com")])
        prof = make_firefox_profile(os.path.join(root, "Profiles"), "in.default", [("auth_token", "A", ".x.com")])
        m = BrowserCookieManager(self.log, sites.X)
        self.assertEqual(m.detect_browser(), "firefox")
        self.assertEqual(m._detected_profile, prof)

    def test_firefox_wal_is_read(self):
        root = os.path.join(self.home, ".mozilla", "firefox")
        prof = os.path.join(root, "w.default")
        os.makedirs(prof)
        db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(
            "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, name TEXT, value TEXT, host TEXT, "
            "path TEXT, expiry INTEGER, isSecure INTEGER)"
        )
        db.commit()
        db.execute(
            "INSERT INTO moz_cookies (name,value,host,path,expiry,isSecure) VALUES ('auth_token','W','.x.com','/',0,1)"
        )
        db.commit()  # stays in -wal while the connection is open (like a running Firefox)
        try:
            self.assertTrue(os.path.getsize(os.path.join(prof, "cookies.sqlite-wal")) > 0)
            m = BrowserCookieManager(self.log, sites.X)
            self.assertEqual(m.detect_browser(), "firefox")
        finally:
            db.close()

    def test_inconsistent_snapshot_is_retried(self):
        # The browser may checkpoint between our copy of the db and of its -wal: the copy is then
        # "malformed" and used to be reported as "no login cookie" (silent false negative).
        root = os.path.join(self.home, ".mozilla", "firefox")
        prof = make_firefox_profile(
            root,
            "m.default",
            [("auth_token", "A", ".x.com")] + [(f"n{i}", "v", f"h{i}.example.com") for i in range(3000)],
        )
        real_copy, calls = shutil.copyfile, []

        def torn_copy(src, dst, **kw):
            real_copy(src, dst, **kw)
            calls.append(src)
            if len(calls) == 1:  # The first snapshot is intentionally truncated (torn).
                with open(dst, "r+b") as f:
                    f.truncate(8192)

        with mock.patch.object(shutil, "copyfile", torn_copy):
            m = BrowserCookieManager(self.log, sites.X)
            self.assertEqual(m.detect_browser(), "firefox")
        self.assertEqual(len(calls), 2)
        self.assertEqual(m._detected_profile, prof)

    def test_persistently_malformed_snapshot_gives_up(self):
        root = os.path.join(self.home, ".mozilla", "firefox")
        make_firefox_profile(root, "m.default", [(f"n{i}", "v", f"h{i}.example.com") for i in range(3000)])
        real_copy = shutil.copyfile

        def torn_copy(src, dst, **kw):
            real_copy(src, dst, **kw)
            with open(dst, "r+b") as f:
                f.truncate(8192)

        with mock.patch.object(shutil, "copyfile", torn_copy):
            self.assertIsNone(BrowserCookieManager(self.log, sites.X).detect_browser())

    def test_null_expiry_is_exported_as_session_cookie(self):
        root = os.path.join(self.home, ".mozilla", "firefox")
        prof = make_firefox_profile(root, "n.default", [("auth_token", "A", ".x.com"), ("ct0", "B", ".x.com")])
        db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
        db.execute("UPDATE moz_cookies SET expiry = NULL WHERE name = 'ct0'")
        db.commit()
        db.close()
        exported = os.path.join(self.base, "exported.txt")
        self.assertTrue(
            BrowserCookieManager(self.log, sites.X)._export_firefox_cookies(Path(prof) / "cookies.sqlite", exported)
        )
        with open(exported) as f:
            content = f.read()
        self.assertNotIn("None", content)
        self.assertIn("\t0\tct0\tB", content)

    def test_a_cookie_with_a_tab_or_newline_is_left_out_of_the_export(self):
        # It would split or break a line of the Netscape file, and yt-dlp would read the wrong columns.
        prof = make_firefox_profile(
            self.home,
            "d.default",
            [
                ("auth_token", "A", ".x.com"),
                ("ct0", "B", ".x.com"),
                ("tab", "a\tb", ".x.com"),
                ("newline", "a\nb", ".x.com"),
                ("crlf", "a\r\nb", ".x.com"),
            ],
        )
        exported = os.path.join(self.base, "exported.txt")
        self.assertTrue(
            BrowserCookieManager(self.log, sites.X)._export_firefox_cookies(Path(prof) / "cookies.sqlite", exported)
        )
        with open(exported, encoding="utf-8") as f:
            rows = [line.split("\t") for line in f.read().splitlines() if line and not line.startswith("#")]
        self.assertEqual([len(row) for row in rows], [7, 7])
        self.assertEqual({row[5] for row in rows}, {"auth_token", "ct0"})

    def test_chromium_profile_detection(self):
        cfg = os.path.join(self.home, ".config")
        # Chrome installed but not logged in, Brave logged in on "Profile 2"
        make_chromium_cookies(
            os.path.join(cfg, "google-chrome", "Default", "Network", "Cookies"), [("sess", ".netflix.com")]
        )
        make_chromium_cookies(
            os.path.join(cfg, "BraveSoftware", "Brave-Browser", "Profile 2", "Network", "Cookies"),
            [("auth_token", ".x.com"), ("ct0", ".x.com")],
        )
        m = BrowserCookieManager(self.log, sites.X)
        self.assertEqual(m.detect_browser(), "brave")
        self.assertEqual(m._detected_profile, os.path.join(cfg, "BraveSoftware", "Brave-Browser", "Profile 2"))
        self.assertEqual(m._browser_spec("brave", m._detected_profile), "brave:" + m._detected_profile)

        # Snap Chromium layout (Ubuntu default)
        shutil.rmtree(os.path.join(cfg, "BraveSoftware"))
        snap_prof = os.path.join(self.home, "snap", "chromium", "common", "chromium", "Default")
        make_chromium_cookies(
            os.path.join(snap_prof, "Network", "Cookies"), [("auth_token", ".x.com"), ("ct0", ".x.com")]
        )
        m2 = BrowserCookieManager(self.log, sites.X)
        self.assertEqual(m2.detect_browser(), "chromium")
        self.assertEqual(m2._detected_profile, snap_prof)

    @unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
    def test_ensure_cookies_with_real_ytdlp(self):
        shutil.copy(REAL_YTDLP, Config.YT_DLP_EXE)
        prof = make_firefox_profile(
            os.path.join(self.home, ".config", "mozilla", "firefox"),
            "x.default",
            [("auth_token", "AAA", ".x.com"), ("ct0", "BBB", ".x.com")],
        )
        m = BrowserCookieManager(self.log, sites.X)
        self.assertTrue(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), ["--cookies-from-browser", "firefox:" + prof])
        self.assertTrue(m.is_using_browser("firefox"))
        # What a run gets instead is our copy: the real yt-dlp loads it, and writes its cookie jar back into it.
        info = os.path.join(self.base, "info.json")
        with open(info, "w") as f:
            json.dump(
                {
                    "id": "1",
                    "title": "t",
                    "ext": "mp4",
                    "url": "http://127.0.0.1:9/x.mp4",
                    "protocol": "http",
                    "_type": "video",
                },
                f,
            )
        with m.cookie_args() as args:
            run = subprocess.run(
                [REAL_YTDLP, "--ignore-config", *args, "--load-info-json", info, "--simulate"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            with open(args[1]) as f:
                saved = f.read()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("This file is generated by yt-dlp", saved)
        self.assertIn("\tauth_token\tAAA", saved)

    def test_ensure_cookies_prefers_valid_cookies_txt_when_browser_unusable(self):
        # Old bug: get_cookie_args() returned --cookies-from-browser even after ensure_cookies()
        # had found it unusable and fallen back to cookies.txt.
        with open(Config.YT_DLP_EXE, "w") as f:
            f.write("#!/bin/sh\necho 'ERROR: failed to decrypt' >&2\nexit 1\n")
        os.chmod(Config.YT_DLP_EXE, 0o755)
        make_chromium_cookies(
            os.path.join(self.home, ".config", "chromium", "Default", "Cookies"), [("auth_token", ".x.com")]
        )
        with open(cookies_path(), "w") as f:
            f.write(
                "# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tA\n"
                ".x.com\tTRUE\t/\tTRUE\t0\tct0\tB\n"
            )
        os.chmod(cookies_path(), 0o664)
        m = BrowserCookieManager(self.log, sites.X)
        self.assertTrue(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), ["--cookies", cookies_path()])
        self.assertEqual(stat.S_IMODE(os.stat(cookies_path()).st_mode), 0o600)

    def test_a_cookies_file_that_cannot_be_made_private_is_named(self):
        with open(cookies_path(), "w") as f:
            f.write(".x.com\tTRUE\t/\tTRUE\t0\tauth_token\tA\n.x.com\tTRUE\t/\tTRUE\t0\tct0\tB\n")
        os.chmod(cookies_path(), 0o664)
        m = BrowserCookieManager(self.log, sites.X)
        chmod_fails = mock.patch("inamber.cookies.os.chmod", side_effect=PermissionError("not yours"))
        with chmod_fails, self.assertLogs(self.log, "WARNING") as logs:
            self.assertTrue(m._check_cookies_file())  # still used
        self.assertTrue(any("cookies.txt" in line and "not yours" in line for line in logs.output), logs.output)

    def test_the_probe_of_a_browser_says_no_when_yt_dlp_cannot_run_or_never_finishes(self):
        # _test_browser_cookies() names the errors it takes: anything else is a bug and must not pass for "no cookies".
        m = BrowserCookieManager(self.log, sites.X)
        with self.subTest("yt-dlp is missing"):
            self.assertFalse(m._test_browser_cookies("firefox"))  # FileNotFoundError
        with open(Config.YT_DLP_EXE, "w") as f:
            f.write("not a program\n")
        os.chmod(Config.YT_DLP_EXE, 0o755)
        with self.subTest("yt-dlp is not a program"):
            self.assertFalse(m._test_browser_cookies("firefox"))  # OSError: Exec format error
        write_fake_ytdlp("sleep 30")
        with self.subTest("yt-dlp never finishes"), mock.patch.object(Config, "COOKIE_TEST_TIMEOUT", 0.3):
            self.assertFalse(m._test_browser_cookies("firefox"))  # TimeoutExpired

    def test_the_probe_of_a_browser_lets_a_stop_through(self):
        self.install_fake_tools()
        ProcessManager.cancel()
        self.addCleanup(ProcessManager.clear_cancel)
        with self.assertRaises(ShutdownRequested):  # Stop: CancelRequested, a subclass of it
            BrowserCookieManager(self.log, sites.X)._test_browser_cookies("firefox")

    def test_guest_mode(self):
        self.install_fake_tools()
        m = BrowserCookieManager(self.log, sites.X)
        self.assertFalse(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), [])

    def test_a_cookies_file_that_is_not_text_is_not_a_login(self):
        self.install_fake_tools()
        with open(cookies_path(), "wb") as f:
            f.write(b"\xff\xfe\x00\x80" * 64)  # e.g. a browser's cookie database saved under this name
        m = BrowserCookieManager(self.log, sites.X)
        self.assertFalse(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), [])

    def test_firefox_skips_redundant_probe(self):
        self.install_fake_tools()
        prof = make_firefox_profile(
            os.path.join(self.home, ".mozilla", "firefox"),
            "f.default",
            [("auth_token", "AAA", ".x.com"), ("ct0", "BBB", ".x.com")],
        )
        m = BrowserCookieManager(self.log, sites.X)
        with mock.patch.object(m, "_test_browser_cookies") as m_probe:
            self.assertTrue(m.ensure_cookies())
            self.assertFalse(m_probe.called)
        self.assertEqual(m.get_cookie_args(), ["--cookies-from-browser", "firefox:" + prof])


class TestASiteWithoutALoginCookieIsNotLookedUp(Base):
    """A site that names no login cookie (the one for every other site, see sites.py) was looked up like X: every browser
    database was copied for a query that names no host (an SQL syntax error), yt-dlp probed every installed browser, and
    the cookies file of no name was the project folder itself, which then got mode 0600 and locked the program out."""

    GUEST = sites.Site(
        name="Guest",
        url_prefixes=("https://video.example/",),
        cookie_domains=(),
        login_cookie="",
        required_cookies=(),
        probe_url="",
        cookies_name="",
    )

    def setUp(self):
        super().setUp()
        self.install_fake_tools()  # a probe of a browser would show up in calls.log
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                "XDG_RUNTIME_DIR": tempfile.mkdtemp(prefix="run_", dir=SANDBOX),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        make_firefox_profile(
            os.path.join(self.home, ".mozilla", "firefox"), "p.default", [("sid", "A", ".video.example")]
        )
        make_chromium_cookies(
            os.path.join(self.home, ".config", "google-chrome", "Default", "Network", "Cookies"),
            [("sid", ".video.example")],
        )
        # mkdtemp made it 0700, which the cookies-file check leaves alone: only a folder others can read gets chmod.
        os.chmod(self.base, 0o755)
        self.addCleanup(os.chmod, self.base, 0o700)  # also when the code under test took it away

    def test_no_browser_is_looked_at_and_nothing_is_changed(self):
        m = BrowserCookieManager(self.log, self.GUEST)
        with mock.patch("inamber.cookies.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertTrue(m.ensure_cookies())
            self.assertEqual(m.get_cookie_args(), [])
            with m.cookie_args() as args:
                self.assertEqual(args, [])
        self.assertEqual(stat.S_IMODE(os.stat(self.base).st_mode), 0o755)
        self.assertFalse(connect.called)
        self.assertEqual(self.calls(), [])


class TestTheBrowserChosenForOtherSites(Base):
    """Settings → Advanced names the browser whose cookies the sites without a login cookie of their own get. Nothing
    tells whether that browser is logged into a given site, so all that is checked is that yt-dlp can read its cookies;
    otherwise those sites are downloaded as a guest."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                "XDG_RUNTIME_DIR": tempfile.mkdtemp(prefix="run_", dir=SANDBOX),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.firefox = os.path.join(self.home, ".mozilla", "firefox")

    def probe_prints(self, output: str):
        write_fake_ytdlp(f"""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            echo "{output}"
            """)

    def test_off_is_a_guest_and_nothing_runs(self):
        make_firefox_profile(self.firefox, "p.default", [("sid", "A", ".video.example")])
        m = BrowserCookieManager(self.log, sites.GENERIC)
        self.assertTrue(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), [])
        self.assertEqual(self.calls(), [])

    def test_the_profile_used_last_is_taken_when_yt_dlp_reads_it(self):
        old = make_firefox_profile(self.firefox, "old.default", [("sid", "OLD", ".video.example")])
        then = time.time() - 3600
        os.utime(os.path.join(old, "cookies.sqlite"), (then, then))
        prof = make_firefox_profile(self.firefox, "new.default", [("sid", "NEW", ".video.example")])
        self.probe_prints("Extracted 3 cookies from firefox")
        with (
            mock.patch.object(Config, "OTHER_SITES_BROWSER", "firefox"),
            mock.patch("inamber.cookies.sqlite3.connect", wraps=sqlite3.connect) as connect,
        ):
            m = BrowserCookieManager(self.log, sites.GENERIC)
            self.assertTrue(m.ensure_cookies())
            with m.cookie_args() as args:  # a run gets it as it is: no copy of Firefox's database
                self.assertEqual(args, ["--cookies-from-browser", "firefox:" + prof])
        self.assertFalse(connect.called)
        self.assertEqual(m.get_cookie_args(), ["--cookies-from-browser", "firefox:" + prof])
        probe = self.calls()[0].split()
        self.assertEqual(probe[probe.index("--cookies-from-browser") + 1], "firefox:" + prof)
        self.assertEqual(probe[-2:], ["--", "https://example.invalid/"])

    def test_cookies_that_cannot_be_read_make_a_guest(self):
        for output in ("Extracted 0 cookies from chrome", "ERROR: could not find chrome cookies database"):
            with self.subTest(output=output), mock.patch.object(Config, "OTHER_SITES_BROWSER", "chrome"):
                self.probe_prints(output)
                m = BrowserCookieManager(self.log, sites.GENERIC)
                with self.assertLogs(self.log, "WARNING") as logs:
                    self.assertTrue(m.ensure_cookies())
                self.assertEqual(m.get_cookie_args(), [])
                self.assertTrue(any("Could not read any cookies from chrome" in line for line in logs.output), logs)


class TestTheLastResortSparesABrowserKnownNotToBeLoggedIn(Base):
    """When no browser holds the login and there is no cookies.txt, the last resort took the first installed browser
    yt-dlp read any cookie from. yt-dlp got every cookie of a browser known not to be logged into X (bank, mail), against
    the README, and neither the advice to log in nor the hint after a failed download appeared."""

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                "XDG_RUNTIME_DIR": tempfile.mkdtemp(prefix="run_", dir=SANDBOX),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.firefox = os.path.join(self.home, ".mozilla", "firefox")
        self.fake_ytdlp()

    def fake_ytdlp(self, broken: str = "nothing"):
        """A probe says yes for every browser but *broken*: it reports cookies, and puts an X login into the file of
        --cookies if there is one, as yt-dlp saves there what it loaded."""
        write_fake_ytdlp(f"""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            case "$*" in *"--cookies-from-browser {broken}:"*) exit 1 ;; esac
            prev=""
            for a in "$@"; do
                [ "$prev" = "--cookies" ] && printf '.x.com\\tTRUE\\t/\\tTRUE\\t0\\t%s\\tv\\n' auth_token ct0 >> "$a"
                prev=$a
            done
            echo "Extracted 2 cookies from a browser"
            """)

    def chromium_db(self, browser_dir: str, profile: str = "Default") -> str:
        return os.path.join(self.home, ".config", browser_dir, profile, "Cookies")

    def resolve(self):
        m = BrowserCookieManager(self.log, sites.X)
        ok = m.ensure_cookies()
        return m, ok, m.get_cookie_args()

    def test_browsers_that_are_read_and_not_logged_in_are_left_alone(self):
        make_firefox_profile(self.firefox, "p.default", [("session", "BANK", ".bank.example")])
        make_chromium_cookies(self.chromium_db("google-chrome"), [("session", ".bank.example")])
        make_chromium_cookies(self.chromium_db("chromium"), [("auth_token", ".x.com", 1)])  # expired long ago
        _, ok, args = self.resolve()
        self.assertEqual((ok, args), (False, []))  # a guest, so the hint after a failure appears
        self.assertEqual(self.calls(), [])

    def test_a_database_that_cannot_be_read_is_tried_by_its_profile(self):
        make_firefox_profile(self.firefox, "p.default", [("session", "BANK", ".bank.example")])
        os.makedirs(os.path.dirname(self.chromium_db("google-chrome")))
        with open(self.chromium_db("google-chrome"), "wb") as f:
            f.write(b"a layout the program does not know" * 100)
        _, _, args = self.resolve()
        profile = os.path.dirname(self.chromium_db("google-chrome"))
        self.assertEqual(args, ["--cookies-from-browser", "chrome:" + profile])

    def test_a_browser_whose_database_is_not_found_is_tried(self):
        os.makedirs(os.path.join(self.home, ".config", "vivaldi", "somewhere", "else"))
        _, _, args = self.resolve()
        self.assertEqual(args, ["--cookies-from-browser", "vivaldi"])

    def test_the_unreadable_profile_is_tried_not_a_newer_one_that_is_not_logged_in(self):
        old = self.chromium_db("google-chrome")
        os.makedirs(os.path.dirname(old))
        with open(old, "wb") as f:
            f.write(b"a layout the program does not know" * 100)
        os.utime(old, (1_000_000_000, 1_000_000_000))
        make_chromium_cookies(self.chromium_db("google-chrome", "Profile 1"), [("session", ".bank.example")])
        _, _, args = self.resolve()
        self.assertEqual(args, ["--cookies-from-browser", "chrome:" + os.path.dirname(old)])

    def test_another_logged_in_browser_still_takes_over_from_one_yt_dlp_cannot_read(self):
        make_chromium_cookies(self.chromium_db("google-chrome"), [("auth_token", ".x.com"), ("ct0", ".x.com")])
        make_chromium_cookies(self.chromium_db("vivaldi"), [("auth_token", ".x.com"), ("ct0", ".x.com")])
        self.fake_ytdlp(broken="chrome")
        _, ok, args = self.resolve()
        self.assertTrue(ok)  # yt-dlp got that login: no "no valid authentication" behind it
        self.assertEqual(args, ["--cookies-from-browser", "vivaldi:" + os.path.dirname(self.chromium_db("vivaldi"))])

    def test_logged_out_of_firefox_during_a_batch_is_a_guest(self):
        # The copy for a run found no login, and yt-dlp was given Firefox itself instead: every cookie it has.
        prof = make_firefox_profile(
            self.firefox,
            "p.default",
            [("auth_token", "A", ".x.com"), ("ct0", "B", ".x.com"), ("session", "BANK", ".bank.example")],
        )
        Config.MAX_RETRIES = 1
        core = DownloaderCore(self.log)
        core.prepare(["https://x.com/u/status/1"])
        db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
        db.execute("DELETE FROM moz_cookies WHERE host = '.x.com'")
        db.commit()
        db.close()
        write_fake_ytdlp("""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            echo "ERROR: [twitter] 1: No video could be found in this tweet" >&2
            exit 1
            """)
        with self.assertLogs(self.log, "ERROR") as logs:
            self.assertFalse(core.run("https://x.com/u/status/1"))
        self.assertNotIn("--cookies", self.calls()[-1])
        self.assertTrue(any("not logged into" in line for line in logs.output), logs.output)


class TestYtDlpGetsACopyOfTheCookiesFile(Base):
    """yt-dlp got cookies.txt itself. It printed each line it could not load, the login token included, into our log
    (which others may read), refused the whole file where the second column did not match the domain, and wrote its
    own cookies back when it ended: over a new export made during the download, or into a new file, readable by
    others, where the user had removed it."""

    TOKEN = "0123456789abcdef0123456789abcdef01234567"  # fake

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)  # no browser
        self.run_dir = tempfile.mkdtemp(prefix="run_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"), "XDG_RUNTIME_DIR": self.run_dir},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def line(domain: str, flag: str, expiry: str, name: str, value: str) -> str:
        return TAB.join([domain, flag, "/", "TRUE", expiry, name, value])

    def write(self, *lines: str, encoding: str = "utf-8", newline: str = "\n") -> bytes:
        data = newline.join(lines).encode(encoding) + newline.encode()
        with open(cookies_path(), "wb") as f:
            f.write(data)
        os.chmod(cookies_path(), 0o600)
        return data

    def login(self, expiry: str = "1999999999") -> list[str]:
        return [
            self.line(".x.com", "TRUE", expiry, "auth_token", self.TOKEN),
            self.line(".x.com", "TRUE", expiry, "ct0", "C"),
        ]

    def test_the_copy_holds_what_yt_dlp_can_load_and_the_file_is_left_alone(self):
        data = self.write(
            "# Netscape HTTP Cookie File",
            "#HttpOnly_" + self.line(".x.com", "TRUE", "1999999999.5", "auth_token", self.TOKEN),
            self.line(".x.com", "FALSE", "-1", "ct0", "C"),  # the flag says otherwise than the domain
            "",
            "# a comment",
            self.line("twitter.com", "TRUE", "", "guest_id", "G"),
            self.line(".x.com", "TRUE", "Session", "session", self.TOKEN),
            ".x.com\tTRUE\t/\tTRUE\t0\tsix_columns",
            '[{"name": "auth_token"}]',
            self.line(".x.com", "TRUE", "1e999", "infinite", "v"),
            encoding="utf-8-sig",
            newline="\r\n",
        )
        m = BrowserCookieManager(self.log, sites.X)
        with self.assertLogs(self.log, "WARNING") as logs:
            self.assertTrue(m.ensure_cookies())
        warned = "\n".join(logs.output)
        self.assertIn("4 line(s)", warned)
        self.assertIn("line 7", warned)
        self.assertNotIn(self.TOKEN, warned)
        with m.cookie_args() as args:
            self.assertEqual(args[0], "--cookies")
            copy = args[1]
            self.assertNotEqual(os.path.realpath(copy), os.path.realpath(cookies_path()))
            self.assertEqual(os.path.dirname(os.path.dirname(copy)), self.run_dir)
            self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(copy)).st_mode), 0o700)
            with open(copy, encoding="utf-8") as f:
                self.assertEqual(
                    f.read().splitlines(),
                    [
                        "# Netscape HTTP Cookie File",
                        self.line(".x.com", "TRUE", "1999999999", "auth_token", self.TOKEN),
                        self.line(".x.com", "TRUE", "0", "ct0", "C"),
                        self.line("twitter.com", "FALSE", "0", "guest_id", "G"),
                    ],
                )
        self.assertEqual(os.listdir(self.run_dir), [])
        with open(cookies_path(), "rb") as f:
            self.assertEqual(f.read(), data)

    def test_the_copy_is_removed_when_the_run_is_stopped(self):
        self.write(*self.login())
        m = BrowserCookieManager(self.log, sites.X)
        with self.assertRaises(ShutdownRequested), m.cookie_args() as args:
            self.assertEqual(os.path.dirname(os.path.dirname(args[1])), self.run_dir)
            raise ShutdownRequested()
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_a_copy_left_by_a_killed_run_is_removed(self):
        self.write(*self.login())
        stale = os.path.join(self.run_dir, "xdl-cookies-k1ll3d00")
        os.mkdir(stale)
        with open(os.path.join(stale, "cookies.txt"), "w") as f:
            f.write(self.TOKEN)
        os.utime(stale, (1_000_000_000, 1_000_000_000))
        with BrowserCookieManager(self.log, sites.X).cookie_args():
            self.assertFalse(os.path.exists(stale))

    def test_a_copy_still_in_use_is_not_taken_for_one(self):
        # An instance from another project folder uses the same place, and a download can take hours: without the file,
        # yt-dlp failed at its end.
        self.write(*self.login())
        with BrowserCookieManager(self.log, sites.X).cookie_args() as args:
            os.utime(os.path.dirname(args[1]), (1_000_000_000, 1_000_000_000))
            with BrowserCookieManager(self.log, sites.X).cookie_args():
                self.assertTrue(os.path.exists(args[1]))
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_where_there_are_no_locks_the_age_of_a_copy_counts(self):
        self.write(*self.login())
        stale = os.path.join(self.run_dir, "xdl-cookies-k1ll3d00")
        os.mkdir(stale)
        os.utime(stale, (1_000_000_000, 1_000_000_000))
        no_locks = mock.patch("inamber.cookies.fcntl.flock", side_effect=OSError(95, "Operation not supported"))
        with no_locks, BrowserCookieManager(self.log, sites.X).cookie_args() as args:
            self.assertEqual(args[0], "--cookies")
            self.assertFalse(os.path.exists(stale))

    def test_a_login_line_yt_dlp_cannot_load_is_no_login(self):
        self.write(*self.login(expiry="Session"))
        m = BrowserCookieManager(self.log, sites.X)
        with self.assertLogs(self.log, "WARNING") as logs:
            self.assertFalse(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), [])
        self.assertTrue(any("missing key login cookies" in line for line in logs.output), logs.output)
        self.assertNotIn(self.TOKEN, "\n".join(logs.output))

    def test_without_a_copy_yt_dlp_gets_no_cookies_rather_than_the_file(self):
        self.write(*self.login())
        m = BrowserCookieManager(self.log, sites.X)
        self.assertTrue(m.ensure_cookies())
        with self.subTest("no private folder can be made"):
            full = mock.patch("inamber.cookies.tempfile.TemporaryDirectory", side_effect=OSError(28, "No space"))
            with full, self.assertLogs(self.log, "WARNING"), m.cookie_args() as args:
                self.assertEqual(args, [])
        with self.subTest("the file is gone since the batch started"):
            os.rename(cookies_path(), cookies_path() + ".moved")
            with self.assertLogs(self.log, "WARNING"), m.cookie_args() as args:
                self.assertEqual(args, [])
            self.assertFalse(os.path.exists(cookies_path()))
        with self.subTest("another export without the login has taken its place"):
            self.write(self.line(".x.com", "TRUE", "0", "guest_id", "G"))
            with self.assertLogs(self.log, "WARNING") as logs, m.cookie_args() as args:
                self.assertEqual(args, [])
            self.assertIn("missing key login cookies: auth_token, ct0", logs.output[0])

    def test_a_runtime_folder_without_room_leaves_the_temp_folder(self):
        # It is in memory, 10 % of it as a rule: the login was dropped and the download went on as a guest.
        self.write(*self.login())
        tmp = tempfile.mkdtemp(prefix="tmp_", dir=SANDBOX)
        full = mock.patch("inamber.cookies.shutil.disk_usage", return_value=mock.Mock(free=4096))
        with (
            full,
            mock.patch.object(tempfile, "tempdir", tmp),
            BrowserCookieManager(self.log, sites.X).cookie_args() as args,
        ):
            self.assertEqual(os.path.dirname(os.path.dirname(args[1])), tmp)

    @unittest.skipIf(os.geteuid() == 0, "root ignores folder permissions")
    def test_a_runtime_folder_that_cannot_be_written_leaves_the_temp_folder(self):
        # XDG_RUNTIME_DIR of another user (su): yt-dlp read the file itself; its copy must not fail there instead.
        self.write(*self.login())
        os.chmod(self.run_dir, 0o500)
        self.addCleanup(os.chmod, self.run_dir, 0o700)
        tmp = tempfile.mkdtemp(prefix="tmp_", dir=SANDBOX)
        with mock.patch.object(tempfile, "tempdir", tmp), BrowserCookieManager(self.log, sites.X).cookie_args() as args:
            self.assertEqual(os.path.dirname(os.path.dirname(args[1])), tmp)

    @unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
    def test_the_real_yt_dlp_loads_the_copy(self):
        data = self.write(
            "# Netscape HTTP Cookie File",
            *self.login(),
            self.line("example.org", "TRUE", "0", "flag", "v"),  # alone it made yt-dlp refuse the whole file
            self.line(".x.com", "TRUE", "-1", "session", "v"),  # and this one it printed
        )
        info = os.path.join(self.base, "info.json")
        with open(info, "w") as f:
            json.dump({"id": "1", "title": "t", "ext": "mp4", "url": "http://127.0.0.1:9/x.mp4", "_type": "video"}, f)
        m = BrowserCookieManager(self.log, sites.X)
        self.assertTrue(m.ensure_cookies())
        with m.cookie_args() as args:
            run = subprocess.run(
                [REAL_YTDLP, "--ignore-config", *args, "--load-info-json", info, "--simulate"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            with open(args[1]) as f:
                saved = f.read()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("skipping cookie file entry", run.stderr)
        self.assertIn(f"\tauth_token\t{self.TOKEN}", saved)  # yt-dlp wrote into the copy
        with open(cookies_path(), "rb") as f:
            self.assertEqual(f.read(), data)


class TestCookieSnapshotsLeaveNothingBehind(Base):
    """To read a browser's cookie database the program copies all of it (every site's cookies, in plain text for
    Firefox) into the temp folder, which is the project folder's .tmp/ when /tmp is noexec. A run killed while it held
    the copy (SIGKILL, power loss) left the whole cookie jar there for good."""

    def setUp(self):
        super().setUp()
        self.db = os.path.join(self.base, "cookies.sqlite")
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE t (x)")
        conn.close()
        self.run_dir = os.path.join(self.base, "run")
        os.mkdir(self.run_dir, 0o700)
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.run_dir})
        patcher.start()
        self.addCleanup(patcher.stop)

    def leftover(self, folder: str, name: str, age: float) -> str:
        path = os.path.join(folder, name)
        os.mkdir(path)
        with open(os.path.join(path, "cookies.db"), "w") as f:
            f.write("every cookie of the browser")
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    def query(self):
        return BrowserCookieManager._query_copy(Path(self.db), "SELECT COUNT(*) FROM t")

    def test_the_copy_is_made_in_memory_for_this_user_only(self):
        # $XDG_RUNTIME_DIR: a tmpfs only its user can enter, emptied at logout; never the disk or the project folder.
        with mock.patch("inamber.cookies.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.query(), [(0,)])
        self.assertTrue(connect.call_args[0][0].startswith(self.run_dir + os.sep), connect.call_args)
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_a_copy_left_by_a_killed_run_is_removed(self):
        stale = self.leftover(self.run_dir, "xdl-cookies-k1ll3d00", age=3600)
        running = self.leftover(self.run_dir, "xdl-cookies-n0wrun00", age=0)  # another copy of the app, right now
        others = [self.leftover(self.run_dir, name, age=3600) for name in ("xdl_test_sandbox", "other-program")]
        self.query()
        self.assertFalse(os.path.exists(stale))
        for path in [running] + others:
            self.assertTrue(os.path.exists(path), path)

    def test_a_copy_left_in_the_temp_folder_is_removed_too(self):
        # The run that left it took the temp folder, the runtime folder being full then.
        tmp = os.path.join(self.base, "tmp")
        os.mkdir(tmp)
        stale = self.leftover(tmp, "xdl-cookies-k1ll3d00", age=3600)
        with mock.patch.object(tempfile, "tempdir", tmp):
            self.query()
        self.assertFalse(os.path.exists(stale))

    def test_without_a_runtime_folder_the_temp_folder_is_used_and_cleaned(self):
        tmp = os.path.join(self.base, "tmp")
        os.mkdir(tmp)
        stale = self.leftover(tmp, "xdl-cookies-k1ll3d00", age=3600)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), mock.patch.object(tempfile, "tempdir", tmp):
            self.assertEqual(self.query(), [(0,)])
        self.assertFalse(os.path.exists(stale))
        self.assertEqual(os.listdir(tmp), [])


class TestFirefoxLoginReachesYtDlpWithoutAFileLeftBehind(Base):
    """For Firefox the app wrote the login cookies into the project's cookies.txt when a download failed with any error
    that is retried (an HTTP 500, a dropped connection): the file stayed next to the program for good, and it replaced
    a cookies.txt the user had put there (another account's, for instance). It did not even help where it was meant to:
    yt-dlp reads Firefox's cookies.sqlite but not its write-ahead log, where a login of the last minutes still is
    (measured with yt-dlp 2026.11.04), and the "not logged in" error that follows is not retried at all."""

    URL = "https://x.com/u/status/1"

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        Config.RETRY_DELAY = 0
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        self.run_dir = tempfile.mkdtemp(prefix="run_", dir=SANDBOX)  # a private tmpfs on a real desktop
        patcher = mock.patch.dict(
            os.environ,
            {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"), "XDG_RUNTIME_DIR": self.run_dir},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.firefox = os.path.join(self.home, ".mozilla", "firefox")

    def fake_ytdlp(self, outcome: str):
        """A yt-dlp that notes whether the cookies it got hold the login, then ends like *outcome* says."""
        write_fake_ytdlp(f"""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            file=""; prev=""
            for a in "$@"; do [ "$prev" = "--cookies" ] && file=$a; prev=$a; done
            if [ -n "$file" ] && grep -q auth_token "$file"; then
                echo "login $(stat -c %a "$file") $(stat -c %a "$(dirname "$file")")" >> "$(dirname "$0")/logins.log"
            else
                echo "no login" >> "$(dirname "$0")/logins.log"
            fi
            {outcome}""")

    def logins(self):
        with open(os.path.join(self.base, "logins.log")) as f:
            return f.read().splitlines()

    def download(self):
        core = DownloaderCore(self.log)
        core.prepare([self.URL])
        return core.run(self.URL)

    def test_a_failed_download_leaves_the_users_cookies_file_alone(self):
        make_firefox_profile(
            self.firefox, "a.default", [("auth_token", "FIREFOX-ACCOUNT", ".x.com"), ("ct0", "FIREFOX-CT0", ".x.com")]
        )
        own = "# Netscape HTTP Cookie File\n" + "".join(
            TAB.join([".x.com", "TRUE", "/", "TRUE", "1999999999", name, value]) + "\n"
            for name, value in (("auth_token", "OWN-ACCOUNT"), ("ct0", "OWN-CT0"))
        )
        with open(cookies_path(), "w") as f:
            f.write(own)
        self.fake_ytdlp(
            'echo "ERROR: unable to download video data: HTTP Error 500: Internal Server Error" >&2; exit 1'
        )
        self.assertFalse(self.download())
        with open(cookies_path()) as f:
            self.assertEqual(f.read(), own)
        self.assertEqual(self.logins(), ["login 600 700"] * Config.MAX_RETRIES)  # every try had the login, privately

    def test_no_copy_of_the_login_is_left_behind(self):
        make_firefox_profile(
            self.firefox, "a.default", [("auth_token", "FIREFOX-ACCOUNT", ".x.com"), ("ct0", "FIREFOX-CT0", ".x.com")]
        )
        before = set(os.listdir(self.base))
        self.fake_ytdlp(
            'echo "ERROR: unable to download video data: HTTP Error 500: Internal Server Error" >&2; exit 1'
        )
        self.assertFalse(self.download())
        self.assertEqual(set(os.listdir(self.base)) - before - {"calls.log", "logins.log"}, set())
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_a_login_still_in_the_write_ahead_log_reaches_yt_dlp(self):
        prof = os.path.join(self.firefox, "w.default")
        os.makedirs(prof)
        db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
        self.addCleanup(db.close)  # still open, like a running Firefox: nothing checkpointed
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(
            "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, name TEXT, value TEXT, host TEXT, "
            "path TEXT, expiry INTEGER, isSecure INTEGER)"
        )
        db.commit()
        db.execute(
            "INSERT INTO moz_cookies (name,value,host,path,expiry,isSecure) "
            "VALUES ('auth_token','FRESH','.x.com','/',1999999999,1)"
        )
        db.commit()
        self.fake_ytdlp(
            '[ -n "$file" ] && grep -q auth_token "$file" && exit 0\n'
            'echo "ERROR: [twitter] 1: No video could be found in this tweet" >&2; exit 1'
        )
        self.assertTrue(self.download())
        self.assertEqual(self.logins(), ["login 600 700"])


class TestExpiredLoginsDoNotCount(Base):
    """A login cookie that ran out long ago still counted as "logged in": a Firefox profile nobody had opened for a year
    won over a valid cookies.txt, or over a browser that really is logged in, and every download then went out as a
    guest (measured: an auth_token 400 days past its expiry was chosen). Firefox 142 and later (database schema 16)
    store the expiry in milliseconds, so the date has to be read in the unit of the schema."""

    DAY = 86400

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                "XDG_RUNTIME_DIR": tempfile.mkdtemp(prefix="run_", dir=SANDBOX),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def firefox(self, expiry: int, schema: int = 15):
        prof = make_firefox_profile(
            os.path.join(self.home, ".mozilla", "firefox"),
            "p.default",
            [("auth_token", "FIREFOX", ".x.com"), ("ct0", "FIREFOX", ".x.com")],
        )
        db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
        db.execute("UPDATE moz_cookies SET expiry = ?", (expiry,))
        db.execute(f"PRAGMA user_version = {schema}")
        db.commit()
        db.close()

    @staticmethod
    def chromium_time(unix: float) -> int:
        return int((unix + 11644473600) * 1_000_000)  # microseconds since 1601-01-01

    def test_an_expired_firefox_login_gives_way_to_a_valid_cookies_file(self):
        self.firefox(int(time.time()) - 400 * self.DAY)
        with open(cookies_path(), "w") as f:
            f.write(
                "# Netscape HTTP Cookie File\n"
                + "".join(
                    TAB.join([".x.com", "TRUE", "/", "TRUE", "1999999999", name, "OWN"]) + "\n"
                    for name in ("auth_token", "ct0")
                )
            )
        m = BrowserCookieManager(self.log, sites.X)
        self.assertTrue(m.ensure_cookies())
        self.assertEqual(m.get_cookie_args(), ["--cookies", cookies_path()])

    def test_an_expiry_in_milliseconds_is_read_as_milliseconds(self):
        self.firefox(int((time.time() - self.DAY) * 1000), schema=16)  # ran out yesterday
        self.assertIsNone(BrowserCookieManager(self.log, sites.X).detect_browser())

    def test_a_valid_login_in_milliseconds_still_counts(self):
        self.firefox(int((time.time() + self.DAY) * 1000), schema=16)
        self.assertEqual(BrowserCookieManager(self.log, sites.X).detect_browser(), "firefox")

    def test_an_expired_chromium_login_gives_way_to_a_browser_that_is_logged_in(self):
        cfg = os.path.join(self.home, ".config")
        make_chromium_cookies(
            os.path.join(cfg, "google-chrome", "Default", "Network", "Cookies"),
            [("auth_token", ".x.com", self.chromium_time(time.time() - 400 * self.DAY))],
        )
        make_chromium_cookies(
            os.path.join(cfg, "BraveSoftware", "Brave-Browser", "Default", "Network", "Cookies"),
            [("auth_token", ".x.com", self.chromium_time(time.time() + self.DAY))],
        )
        self.assertEqual(BrowserCookieManager(self.log, sites.X).detect_browser(), "brave")

    def test_the_copy_for_yt_dlp_gives_the_expiry_in_seconds(self):
        # A cookies file counts seconds. Firefox 142+ stores milliseconds, which the copy wrote as they were: a cookie
        # that "expires" 57,817 years from now (measured), so one that ran out was still sent.
        in_a_year = int(time.time()) + 365 * self.DAY
        for schema, stored in ((15, in_a_year), (16, in_a_year * 1000)):
            with self.subTest(schema=schema):
                prof = make_firefox_profile(
                    os.path.join(self.base, f"firefox{schema}"),
                    "p.default",
                    [("auth_token", "A", ".x.com"), ("ct0", "B", ".x.com")],
                )
                db = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
                db.execute("UPDATE moz_cookies SET expiry = ?", (stored,))
                db.execute(f"PRAGMA user_version = {schema}")
                db.commit()
                db.close()
                exported = os.path.join(self.base, f"exported{schema}.txt")
                self.assertTrue(
                    BrowserCookieManager(self.log, sites.X)._export_firefox_cookies(
                        Path(prof) / "cookies.sqlite", exported
                    )
                )
                with open(exported) as f:
                    expiries = {
                        fields[5]: int(fields[4]) for fields in (line.split(TAB) for line in f) if len(fields) == 7
                    }
                self.assertEqual(expiries, {"auth_token": in_a_year, "ct0": in_a_year})

    def test_a_session_cookie_of_chromium_counts(self):
        make_chromium_cookies(
            os.path.join(self.home, ".config", "google-chrome", "Default", "Network", "Cookies"),
            [("auth_token", ".x.com", 0)],
        )
        self.assertEqual(BrowserCookieManager(self.log, sites.X).detect_browser(), "chrome")


class TestALoginYtDlpCannotDecryptIsNotUsed(Base):
    """Chromium encrypts cookies with a key kept in the system's keyring. Where yt-dlp could not get it (KDE without
    kwallet-query, a wrong or missing entry) it still reported cookies extracted, the program said the browser was fine
    and ignored a valid cookies.txt, and every download went out with an empty login."""

    BOTH = ((".x.com", "auth_token", "A"), (".x.com", "ct0", "B"))

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="home_", dir=SANDBOX)
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
                "XDG_RUNTIME_DIR": tempfile.mkdtemp(prefix="run_", dir=SANDBOX),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.profile = os.path.join(self.home, ".config", "google-chrome", "Default")
        with open(cookies_path(), "w") as f:
            f.writelines(TAB.join([d, "TRUE", "/", "TRUE", "0", n, v]) + "\n" for d, n, v in self.BOTH)

    def resolve(self, site=sites.X):
        m = BrowserCookieManager(self.log, site)
        with self.assertLogs(self.log, "INFO") as logs:
            m.ensure_cookies()
        return m.get_cookie_args(), "\n".join(logs.output)

    def fake_ytdlp(self, loaded, *said: str):
        """A yt-dlp that writes *loaded* (domain, name, value) into the file of --cookies, as the real one writes there
        what it read from the browser, and prints *said* to stderr."""
        rows = os.path.join(self.base, "loaded.txt")
        with open(rows, "w") as f:
            f.writelines(TAB.join([d, "TRUE", "/", "TRUE", "0", n, v]) + "\n" for d, n, v in loaded)
        messages = os.path.join(self.base, "said.txt")
        with open(messages, "w") as f:
            f.write("\n".join(said) + "\n")
        write_fake_ytdlp(f"""\
            prev=""
            for a in "$@"; do [ "$prev" = "--cookies" ] && cat "{rows}" > "$a"; prev=$a; done
            cat "{messages}" >&2
            echo "Extracted {len(loaded)} cookies from chrome"
            """)

    def test_cookies_the_keyring_gave_no_key_for_leave_the_cookies_file(self):
        make_chromium_cookies(os.path.join(self.profile, "Cookies"), [("auth_token", ".x.com"), ("ct0", ".x.com")])
        self.fake_ytdlp(
            [(".x.com", "ct0", "")],
            "ERROR: kwallet-query command not found. KWallet and kwallet-query must be installed",
            "WARNING: failed to decrypt cookie (AES-CBC) because UTF-8 decoding failed. Possibly the key is wrong?",
            "ERROR: [twitter] 1: Unable to download JSON metadata",
        )
        args, said = self.resolve()
        self.assertEqual(args, ["--cookies", cookies_path()])
        self.assertIn("kwallet-query command not found", said)
        self.assertIn("failed to decrypt", said)
        self.assertNotIn("Unable to download", said)  # about the probe's request, not about the cookies

    def test_a_wrong_key_that_yt_dlp_says_nothing_about(self):
        make_chromium_cookies(os.path.join(self.profile, "Cookies"), [("auth_token", ".x.com"), ("ct0", ".x.com")])
        self.fake_ytdlp([(".x.com", "auth_token", ""), (".x.com", "ct0", ""), (".box.com", "auth_token", "B")])
        self.assertEqual(self.resolve()[0], ["--cookies", cookies_path()])

    def test_another_cookie_that_cannot_be_decrypted_does_not_matter(self):
        make_chromium_cookies(os.path.join(self.profile, "Cookies"), [("auth_token", ".x.com"), ("ct0", ".x.com")])
        self.fake_ytdlp(
            [*self.BOTH, (".stale.example", "old", "")],
            "WARNING: failed to decrypt cookie (AES-CBC) because UTF-8 decoding failed. Possibly the key is wrong?",
        )
        self.assertEqual(self.resolve()[0], ["--cookies-from-browser", "chrome:" + self.profile])

    def chromium_db(self, encrypted: bool):
        """A database the real yt-dlp reads: the values in plain, or in a form it cannot decrypt."""
        os.makedirs(self.profile)
        db = sqlite3.connect(os.path.join(self.profile, "Cookies"))
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('version', '24')")
        db.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, path TEXT, "
            "expires_utc INTEGER, is_secure INTEGER)"
        )
        db.execute("INSERT INTO cookies VALUES ('.x.com', 'guest_id', 'g', x'', '/', 0, 1)")  # readable either way
        for name in ("auth_token", "ct0"):
            value = ("", b"v12" + bytes(48)) if encrypted else ("plain", b"")
            db.execute("INSERT INTO cookies VALUES ('.x.com', ?, ?, ?, '/', 0, 1)", (name, *value))
        db.commit()
        db.close()

    @unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
    def test_the_real_yt_dlp(self):
        shutil.copy(REAL_YTDLP, Config.YT_DLP_EXE)
        site = dataclasses.replace(sites.X, probe_url="https://example.invalid/")  # nothing is sent anywhere
        for encrypted, expected in ((False, ["--cookies-from-browser", "chrome:" + self.profile]), (True, None)):
            with self.subTest(encrypted=encrypted):
                shutil.rmtree(self.profile, ignore_errors=True)
                self.chromium_db(encrypted)
                self.assertEqual(self.resolve(site)[0], expected or ["--cookies", cookies_path()])


if __name__ == "__main__":
    unittest.main()
