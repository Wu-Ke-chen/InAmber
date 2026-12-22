"""The documented extension points (see README "How to extend") really work with data only."""

import dataclasses
import unittest
from unittest import mock

from common import (
    Base,
    BrowserCookieManager,
    Config,
    DownloaderCore,
    DownloadThread,
    EnvManager,
    git_ignores,
    sites,
)

EXAMPLE = sites.Site(
    name="Example",
    url_prefixes=("https://example.com/",),
    cookie_domains=("example.com",),
    login_cookie="sid",
    required_cookies=("sid",),
    probe_url="https://example.com/v/1",
    cookies_name="cookies_example.com.txt",
)


class TestAddingASite(Base):
    def test_cookie_files_can_never_be_committed(self):
        # They hold the account's session token: whatever file name a new Site picks, .gitignore must cover it.
        names = [s.cookies_name for s in sites.SITES] + [EXAMPLE.cookies_name]
        ignored = {name: git_ignores(name) for name in names}
        if None in ignored.values():
            self.skipTest("not a git checkout")
        self.assertEqual([name for name, ok in ignored.items() if not ok], [])

    def test_every_site_gets_its_own_cookies_file(self):
        self.assertEqual(sites.X.cookies_name, "cookies.txt")  # documented name, must not change
        names = [s.cookies_name for s in (sites.X, EXAMPLE)]
        self.assertEqual(len(set(names)), len(names))
        self.assertNotEqual(
            BrowserCookieManager(self.log, EXAMPLE).cookies_file, BrowserCookieManager(self.log, sites.X).cookies_file
        )

    def test_url_helpers_pick_up_the_new_site(self):
        with mock.patch.object(sites, "SITES", [sites.X, EXAMPLE]):
            self.assertIs(sites.find_site("https://example.com/v/1"), EXAMPLE)
            self.assertIs(sites.find_site("https://other.org/"), sites.GENERIC)  # a site not listed
            self.assertEqual(
                sites.extract_urls("https://example.com/v/1 https://x.com/a/status/1 https://other.org/"),
                ["https://example.com/v/1", "https://x.com/a/status/1", "https://other.org/"],
            )

    def test_a_new_site_is_downloaded_with_the_defaults(self):
        self.install_fake_tools()
        mgr = BrowserCookieManager(self.log, EXAMPLE)
        mgr._cookie_args = []  # guest: no browser lookups
        core = DownloaderCore(self.log, {EXAMPLE.name: mgr})
        with mock.patch.object(sites, "SITES", [sites.X, EXAMPLE]):
            self.assertTrue(core.run("https://example.com/v/1"))
        args = self.calls()[0].split()
        first = args.index("-f")  # not necessarily the first option
        self.assertEqual(args[first : first + 2], ["-f", Config.FORMAT])
        self.assertEqual(args[-3:], ["--no-playlist", "--", "https://example.com/v/1"])

    def test_a_new_site_is_given_the_javascript_runtime(self):
        with open(Config.DENO_EXE, "w", encoding="utf-8"):
            pass  # only its presence is looked at here
        cmd = DownloaderCore(self.log)._base_cmd("https://example.com/v/1", [], EXAMPLE)
        self.assertEqual(cmd[cmd.index("--js-runtimes") + 1], "deno:" + Config.DENO_EXE)
        self.assertNotIn("(?P<id>", " ".join(cmd))  # the new id is for the pages of GENERIC: this site's ids stay

    def test_a_batch_of_a_new_site_asks_for_the_javascript_runtime(self):
        with (
            mock.patch.object(sites, "SITES", [sites.X, EXAMPLE]),
            mock.patch.object(EnvManager, "check_all", return_value=False) as check,  # and downloads nothing
        ):
            DownloadThread(["https://example.com/v/1"], lambda pending: None).run()
        check.assert_called_once_with(js_runtime=True)

    def test_a_site_whose_login_cannot_be_looked_up_is_refused(self):
        for missing in ({"cookie_domains": ()}, {"cookies_name": ""}):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "Example"):
                dataclasses.replace(EXAMPLE, **missing)


if __name__ == "__main__":
    unittest.main()
