"""downloader.py: one URL with its retries (DownloaderCore) and a whole batch (DownloadThread)."""

import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from unittest import mock

from common import (
    BY_HOST,
    PROJECT,
    REAL_YTDLP,
    Base,
    BrowserCookieManager,
    Config,
    DownloaderCore,
    DownloadThread,
    EnvManager,
    ProcessManager,
    ShutdownRequested,
    atomic_write_lines,
    cookies_path,
    read_lines,
    sites,
    write_fake_ytdlp,
)

from inamber import downloader
from inamber.system import CancelRequested


class FakeToolsBase(Base):
    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        Config.RETRY_DELAY = 0
        mgr = BrowserCookieManager(self.log, sites.X)
        mgr._cookie_args = []  # guest: never touch the (sandboxed) browsers
        self.core = DownloaderCore(self.log, {sites.X.name: mgr})


class BatchBase(FakeToolsBase):
    def run_batch(self, urls, timeout=30):
        """Runs a DownloadThread like the GUI does; returns the URLs handed back through on_finish."""
        pending = []
        done = threading.Event()
        thread = DownloadThread(urls, lambda p: (pending.extend(p), done.set()))
        thread.start()
        self.assertTrue(done.wait(timeout), "on_finish was never called")
        thread.join(5)
        return pending


class TestDownloaderCore(Base):
    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        Config.RETRY_DELAY = 0
        self.cm = BrowserCookieManager(self.log, sites.X)
        self.cm._cookie_args = ["--cookies", cookies_path()]

    def test_success_and_command_shape(self):
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertTrue(core.run("https://x.com/u/status/1/video/1?ok=1"))
        args = self.calls()[0].split()
        self.assertIn("-S", args)
        self.assertEqual(args[args.index("-S") + 1], Config.FORMAT_SORT)
        self.assertIn("--merge-output-format", args)
        self.assertEqual(args[args.index("--merge-output-format") + 1], Config.MERGE_FORMAT)
        self.assertIn("--remux-video", args)
        self.assertEqual(args[args.index("--remux-video") + 1], Config.MERGE_FORMAT)
        self.assertIn("-N", args)
        self.assertEqual(args[args.index("-N") + 1], str(Config.CONCURRENT_FRAGMENTS))
        # A file in one request: as 1 MiB range requests, one after another, a download took 18% to 176% longer (real
        # yt-dlp, 20 to 400 Mbit/s at the 80 ms round trip to X's video servers). yt-dlp's X extractor sets no chunk
        # size either.
        self.assertNotIn("--http-chunk-size", args)
        self.assertIn("-P", args)
        self.assertEqual(args[args.index("-P") + 1], self.base)
        self.assertIn("%(id)s", args[args.index("-o") + 1])
        self.assertIn("--abort-on-unavailable-fragments", args)
        # Every video of the post, and at most 8 of a list a link leads to.
        self.assertEqual(args[-5:], ["--yes-playlist", "-I", ":8", "--", "https://x.com/u/status/1"])

    def test_x_keeps_its_own_format(self):
        # X serves every resolution as one progressive mp4, which this format takes first (no merge, no HLS).
        # Config.FORMAT, which the other sites get, merges the best video and audio instead.
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertTrue(core.run("https://x.com/u/status/1?ok=1"))
        args = self.calls()[0].split()
        self.assertEqual(args[args.index("-f") + 1], "best[protocol^=http]/bestvideo+bestaudio/best")

    def test_non_retryable(self):
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertFalse(core.run("https://x.com/gone/status/2"))
        self.assertEqual(len(self.calls()), 1)

    def test_retries(self):
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertFalse(core.run("https://x.com/flaky/status/3"))
        self.assertEqual(len(self.calls()), Config.MAX_RETRIES)

    def test_missing_binary_does_not_raise(self):
        os.remove(Config.YT_DLP_EXE)
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertFalse(core.run("https://x.com/u/status/4"))

    def test_shutdown_during_retry_wait(self):
        patcher = mock.patch.object(Config, "RETRY_DELAY", 30)
        patcher.start()
        self.addCleanup(patcher.stop)
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        threading.Timer(0.5, ProcessManager.kill_all).start()
        t0 = time.time()
        with self.assertRaises(ShutdownRequested):
            core.run("https://x.com/flaky/status/5")
        self.assertLess(time.time() - t0, 5)

    def test_custom_download_dir_in_command(self):
        custom_target = os.path.join(self.base, "target_folder")
        Config.DOWNLOAD_DIR = custom_target
        core = DownloaderCore(self.log, {sites.X.name: self.cm})
        self.assertTrue(core.run("https://x.com/u/status/100?ok=1"))
        args = self.calls()[-1].split()
        self.assertIn("-P", args)
        self.assertEqual(args[args.index("-P") + 1], custom_target)


class TestDownloadThread(Base):
    def setUp(self):
        super().setUp()
        Config.RETRY_DELAY = 0
        self.done = []

    def run_thread(self, urls, timeout=30):
        ev = threading.Event()

        def on_finish(pending):
            self.done.append(pending)
            ev.set()

        t = DownloadThread(urls, on_finish)
        t.start()
        t.join(timeout)
        self.assertFalse(t.is_alive())
        return ev.is_set()

    def test_full_batch(self):
        self.install_fake_tools()
        atomic_write_lines(Config.LIST_FILE, ["https://x.com/old/status/9?ok"])
        urls = ["https://x.com/a/status/1?ok", "https://x.com/gone/status/2"]
        self.assertTrue(self.run_thread(urls))
        # The GUI list is the source of truth: stale download_queue.txt lines (removed in the UI) are dropped
        self.assertFalse(os.path.exists(Config.PROCESSING_FILE))
        with open(Config.FAILED_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), "https://x.com/gone/status/2\n")
        self.assertEqual(self.done, [[]])
        self.assertEqual(read_lines(Config.LIST_FILE), [])

    def test_external_additions_survive(self):
        self.install_fake_tools()
        urls = ["https://x.com/slowok/status/1?ok"]

        orig = DownloaderCore.run

        def run_and_append(core, url):
            # simulate the user appending to download_queue.txt while downloading
            with open(Config.LIST_FILE, "a") as f:
                f.write("https://x.com/new/status/77\n")
            return orig(core, url)

        DownloaderCore.run = run_and_append
        try:
            self.assertTrue(self.run_thread(urls))
        finally:
            DownloaderCore.run = orig
        self.assertEqual(self.done, [["https://x.com/new/status/77"]])
        self.assertEqual(read_lines(Config.LIST_FILE), ["https://x.com/new/status/77"])

    def test_notes_stay_in_the_list_file_during_and_after_the_batch(self):
        self.install_fake_tools()
        notes = ["# for later", "https://x.com/someone"]
        new = "https://x.com/new/status/7"
        atomic_write_lines(Config.LIST_FILE, ["https://x.com/old/status/9?ok", *notes])  # "old" was deleted in the UI
        write_fake_ytdlp(f"""\
            cd "$(dirname "$0")"
            cp download_queue.txt during.txt    # what a crash at this moment would leave
            echo {new} >> download_queue.txt    # another program appends meanwhile
            """)
        pending, done = [], threading.Event()
        thread = DownloadThread(
            ["https://x.com/a/status/1"], lambda p: (pending.extend(p), done.set()), other_lines=notes
        )
        thread.start()
        self.assertTrue(done.wait(30), "on_finish was never called")
        thread.join(5)
        self.assertEqual(read_lines(os.path.join(self.base, "during.txt")), notes)
        self.assertEqual(pending, [new])  # the notes are not URLs to download
        self.assertEqual(read_lines(Config.LIST_FILE), [new, *notes])

    def test_dependency_failure_keeps_urls(self):
        # Old bug: the GUI cleared the list even though nothing was downloaded.
        urls = ["https://x.com/a/status/1", "https://x.com/b/status/2"]
        self.assertTrue(self.run_thread(urls))
        self.assertEqual(self.done, [urls])
        self.assertEqual(read_lines(Config.LIST_FILE), urls)
        self.assertFalse(os.path.exists(Config.PROCESSING_FILE))

    def test_failed_list_reset_does_not_resurrect_done_urls(self):
        self.install_fake_tools()
        done_url = "https://x.com/a/status/1?ok"
        atomic_write_lines(Config.LIST_FILE, [done_url])
        real_write, real_run = downloader.atomic_write_lines, DownloaderCore.run
        state = {"failed": False}

        def flaky_write(path, lines, mode=None):
            if path == Config.LIST_FILE and lines == [] and not state["failed"]:
                state["failed"] = True  # only the reset at batch start fails
                raise PermissionError("simulated")
            return real_write(path, lines, mode)

        def run_and_append(c, url):
            with open(Config.LIST_FILE, "a") as f:
                f.write("https://x.com/new/status/77\n")
            return real_run(c, url)

        downloader.atomic_write_lines, DownloaderCore.run = flaky_write, run_and_append
        try:
            self.assertTrue(self.run_thread([done_url]))
        finally:
            downloader.atomic_write_lines, DownloaderCore.run = real_write, real_run
        self.assertTrue(state["failed"])
        self.assertEqual(self.done, [["https://x.com/new/status/77"]])
        self.assertEqual(read_lines(Config.LIST_FILE), ["https://x.com/new/status/77"])

    def test_shutdown_keeps_resume_queue(self):
        self.install_fake_tools()
        urls = ["https://x.com/a/status/1", "https://x.com/slow/status/2", "https://x.com/c/status/3"]
        threading.Timer(1.5, ProcessManager.kill_all).start()
        finished = self.run_thread(urls, timeout=20)
        self.assertFalse(finished)  # on_finish not called during shutdown
        self.assertEqual(read_lines(Config.PROCESSING_FILE), urls[1:])
        self.assertFalse(os.path.exists(Config.FAILED_FILE))  # interrupted URL is not "failed"
        # exactly two yt-dlp invocations: no process spawned after kill_all
        self.assertEqual(len(self.calls()), 2)

    def test_batch_with_custom_download_dir(self):
        self.install_fake_tools()
        custom_target = os.path.join(self.base, "batch_target_dir")
        Config.DOWNLOAD_DIR = custom_target
        urls = ["https://x.com/batch/status/1?ok", "https://x.com/batch/status/2?ok"]
        self.assertTrue(self.run_thread(urls))
        self.assertEqual(self.done, [[]])
        self.assertTrue(os.path.isdir(custom_target))
        # Ensure yt-dlp received -P <custom_target> for every call
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        for c in calls:
            args = c.split()
            self.assertIn("-P", args)
            self.assertEqual(args[args.index("-P") + 1], custom_target)


@unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
class TestOutputTemplateLength(Base):
    """CJK / emoji display names used to overflow the 255-byte file name limit ("File name too long")."""

    def filename(self, uploader, text, template=None):
        info = {
            "id": "2098189997572870571",
            "title": f"{uploader} - {text}",
            "uploader": uploader,
            "ext": "mp4",
            "url": "http://127.0.0.1:9/x.mp4",
            "protocol": "http",
            "_type": "video",
        }
        path = os.path.join(self.base, "info.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False)
        r = subprocess.run(
            [
                REAL_YTDLP,
                "--ignore-config",
                "--load-info-json",
                path,
                "--print",
                "filename",
                "-o",
                template or Config.OUTPUT_TEMPLATE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_multibyte_names_stay_under_the_limit(self):
        for uploader, text in (
            ("あ" * 50, "今日の絵です。" * 12),
            ("😀" * 50, "😀" * 80),
            ("株式会社" * 12, "中" * 80),
        ):
            name = self.filename(uploader, text)
            # leave room for yt-dlp's own suffixes (.f1234, .part, .temp, ...)
            self.assertLess(len(name.encode()), 255 - 30, name)

    def test_ascii_names_are_unchanged(self):
        # Existing downloads must still be recognised as "already downloaded".
        legacy = "%(uploader)s_%(title).50s_%(id)s.%(ext)s"
        for uploader, text in (("1101sui", "x" * 120), ("N" * 50, "short"), ("Café Zoë", "Ça va très bien " * 5)):
            self.assertEqual(self.filename(uploader, text), self.filename(uploader, text, legacy))


@unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
class TestAFailedDownloadLogsWhatWentWrongNotItsProgress(Base):
    """yt-dlp writes its progress as updates separated by \\r, and the log turned each update into a line: one failed
    attempt of a 40 MiB download logged 329 lines, 311 of them progress (measured with the real yt-dlp). From about
    85 MiB on, yt-dlp's error was pushed out of the log panel, which keeps the last 900 to 1000 lines."""

    TOTAL, FAIL_AT = 4 << 20, 3 << 20  # the connection drops after the third MiB; asked for the rest: 500

    def serve(self) -> str:
        total, fail_at = self.TOTAL, self.FAIL_AT

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                start = int(m.group(1)) if m else 0
                end = min(int(m.group(2)) if m and m.group(2) else total - 1, total - 1)
                if start >= fail_at:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206 if m else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(end - start + 1))
                if m:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()
                self.close_connection = end >= fail_at  # less than promised: yt-dlp must not wait for the rest
                try:
                    self.wfile.write(b"\0" * (min(end + 1, fail_at) - start))
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/"

    def test_one_failed_attempt_logs_the_error_and_no_progress(self):
        self.install_fake_tools()
        shutil.copy(REAL_YTDLP, Config.YT_DLP_EXE)
        Config.MAX_RETRIES = 1
        prefix = self.serve()
        local = sites.Site(
            name="Loopback",
            url_prefixes=(prefix,),
            cookie_domains=("127.0.0.1",),
            login_cookie="sid",
            required_cookies=("sid",),
            probe_url=prefix,
            cookies_name="cookies_127.0.0.1.txt",
        )
        mgr = BrowserCookieManager(self.log, local)
        mgr._cookie_args = []
        core = DownloaderCore(self.log, {local.name: mgr})
        with mock.patch.object(sites, "SITES", [local]), self.assertLogs(self.log, "DEBUG") as logs:
            self.assertFalse(core.run(prefix + "clip.mp4"))
        ytdlp = [line for line in logs.output if "yt-dlp:" in line]
        self.assertTrue(any("HTTP Error 500" in line for line in ytdlp), ytdlp[:5])
        self.assertEqual([line for line in ytdlp if re.search(r"\d% of", line)], [])
        self.assertEqual([line for line in ytdlp if downloader._PROGRESS_MARK.strip() in line], [])
        self.assertLess(len(ytdlp), 40)


class TestProgressOfADownload(BatchBase):
    """yt-dlp reports its progress on stdout while it runs; on_progress gets it, the log does not."""

    MARK = downloader._PROGRESS_MARK

    def setUp(self):
        super().setUp()
        self.seen = []
        self.core._on_progress = self.seen.append

    def report(self, done, total, title="A title", files=1, size_of_both=0, size=0, vcodec=""):
        return self.MARK + json.dumps([done, total, files, size_of_both, size, vcodec, title])

    def parse(self, *args, **kwargs):
        return downloader.Progress.parse(self.report(*args, **kwargs)[len(self.MARK) :])

    def test_a_report_before_the_first_url_does_not_end_the_batch(self):
        with mock.patch.object(DownloaderCore, "prepare", lambda core, urls: core._on_progress(None)):
            self.assertEqual(self.run_batch(["https://x.com/ok/status/1"]), [])
        self.assertEqual(len(self.calls()), 1)

    def test_it_arrives_while_yt_dlp_runs(self):
        # The fake yt-dlp goes on only when its first report has arrived: read at its end, that would never happen.
        go_on = os.path.join(self.base, "go-on")
        write_fake_ytdlp(f"""\
            echo '{self.report(50, 200)}'
            for i in $(seq 100); do [ -e "{go_on}" ] && break; sleep 0.05; done
            [ -e "{go_on}" ] || exit 1
            echo '{self.report(200, 200)}'""")

        def on_progress(progress):
            self.seen.append(progress)
            with open(go_on, "w"):
                pass

        self.core._on_progress = on_progress
        Config.MAX_RETRIES = 1
        self.assertTrue(self.core.run("https://x.com/u/status/1"))
        self.assertEqual(self.seen, [("A title", 50, 200), ("A title", 200, 200), None])  # None: it has ended

    def test_a_failure_logs_everything_but_the_progress(self):
        Config.MAX_RETRIES = 2
        write_fake_ytdlp(f"""\
            echo "[download] Destination: clip.mp4"
            echo '{self.report(1, 4)}'
            echo '2: {self.report(2, 4)}'
            echo "ERROR: HTTP Error 500" >&2
            exit 1""")
        with self.assertLogs(self.log, "WARNING") as logs:
            self.assertFalse(self.core.run("https://x.com/u/status/1"))
        text = "\n".join(logs.output)
        self.assertIn("Destination: clip.mp4", text)
        self.assertIn("HTTP Error 500", text)
        self.assertNotIn(self.MARK.strip(), text)
        self.assertEqual(self.seen, [("A title", 1, 4), ("A title", 2, 4), None] * 2)  # two attempts

    def test_a_report_that_cannot_be_read_does_not_fail_the_download(self):
        write_fake_ytdlp(f"""\
            echo '{self.MARK}NA'
            echo '{self.MARK}[1, 2]'
            echo '{self.report(3, 4)}'""")
        self.assertTrue(self.core.run("https://x.com/u/status/1"))
        self.assertEqual(self.seen, [("A title", 3, 4), None])

    # Lines that begin like a report and are none: JSON of another shape, values of other types, numbers no size can be.
    # yt-dlp updates itself at every start, and a later version may print other things than this one.
    ODD = (
        "5",
        "null",
        "true",
        '"text"',
        "{}",
        "NA",
        "[1, 2]",
        "[1, 2, 3, 4, 5, 6, 7]",
        '[1, 2, 1, 0, 0, "", 7]',
        '[1, 2, 1, 0, 0, "", null]',
        '[1, 2, 2, "x", 50, "none", "t"]',
        '["1", 2, 1, 0, 0, "", "t"]',
        '[1, null, 1, 0, 0, "", "t"]',
        '[1.5, 2, 1, 0, 0, "", "t"]',
        '[true, 2, 1, 0, 0, "", "t"]',
        '[-1, 2, 1, 0, 0, "", "t"]',
        '[NaN, 2, 1, 0, 0, "", "t"]',
        '[1e999, 2, 1, 0, 0, "", "t"]',
        f'[1, {10**30}, 1, 0, 0, "", "t"]',
        '[1, 2, 1, 0, 0, "", "t"] x',
    )

    def test_only_the_exact_shape_is_a_report(self):
        for odd in self.ODD:
            self.assertIsNone(downloader.Progress.parse(odd), odd)
        self.assertEqual(self.parse(3, 4, title="t"), ("t", 3, 4))  # the one that is

    def test_a_line_that_is_none_neither_stops_the_reading_nor_fails_the_download(self):
        # One such line made the reader fail and stop: the pipe was closed, yt-dlp ended on it with the next line it
        # wrote (-13, SIGPIPE), and a download that was fine counted as failed. 4000 lines are more than a pipe holds.
        odd_file = os.path.join(self.base, "odd")
        for odd in self.ODD:
            with self.subTest(odd=odd):
                with open(odd_file, "w", encoding="utf-8") as f:
                    f.write(f"{self.MARK}{odd}\n")
                write_fake_ytdlp(f"""\
                    cat '{odd_file}'
                    for i in $(seq 4000); do echo "[download] filler line $i, padded padded padded padded"; done""")
                self.seen.clear()
                self.assertTrue(self.core.run("https://video.example/v/1"))
                self.assertEqual(self.seen, [None])  # no report, and it has ended

    def test_a_missing_yt_dlp_ends_it_too(self):
        os.remove(Config.YT_DLP_EXE)
        self.assertFalse(self.core.run("https://x.com/u/status/1"))
        self.assertEqual(self.seen, [None])

    def test_video_and_audio_in_two_files_count_as_one_download(self):
        both = {"title": "T", "files": 2}
        steps = ((0, 700, "avc1"), (350, 700, "avc1"), (700, 700, "avc1"), (0, 300, "none"), (300, 300, "none"))
        known = [
            self.parse(done, total, vcodec=vcodec, size_of_both=1000, size=total, **both)
            for done, total, vcodec in steps
        ]
        self.assertEqual(known, [("T", done, 1000) for done in (0, 350, 700, 700, 1000)])
        # A site does not always tell the sizes: the audio counts as a tenth of both then.
        unknown = [self.parse(done, total, vcodec=vcodec, **both) for done, total, vcodec in steps]
        self.assertEqual([round(p.done / p.total, 2) for p in unknown], [0, 0.45, 0.9, 0.9, 1])
        # A live stream has no end to count to, and a single audio file nothing before it.
        self.assertEqual(self.parse(50, 0, vcodec="none", size_of_both=80, size=20, **both), ("T", 50, 0))
        self.assertEqual(self.parse(50, 100, vcodec="none", size_of_both=120, size=100), ("A title", 50, 100))

    def test_a_title_is_one_line_that_tk_can_show(self):
        self.assertEqual(self.parse(1, 2, title="two\nlines\t \u2028 end ").title, "two lines end")
        self.assertEqual(self.parse(1, 2, title="cut \ud83d").title, "cut ?")  # half of an emoji

    def test_a_batch_says_which_url_it_is_at(self):
        write_fake_ytdlp(f"""\
            case "${{@: -1}}" in *gone*) echo "ERROR: This tweet is unavailable" >&2; exit 1 ;; esac
            echo '{self.report(1, 2)}'""")
        done, seen = threading.Event(), []
        urls = ["https://x.com/a/status/1", "https://x.com/gone/status/2", "https://x.com/c/status/3"]
        DownloadThread(urls, lambda pending: done.set(), lambda *progress: seen.append(progress)).start()
        self.assertTrue(done.wait(30), "on_finish was never called")
        step = ("A title", 1, 2)
        self.assertEqual(seen, [(step, 1, 3), (None, 1, 3), (None, 2, 3), (step, 3, 3), (None, 3, 3)])


@unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
class TestProgressOfTheRealYtdlp(Base):
    """The fields _PROGRESS_TEMPLATE asks yt-dlp for are its own: they must still mean what Progress.parse() expects."""

    SIZES: ClassVar[dict[str, int]] = {"/video.mp4": 3_000_000, "/audio.m4a": 400_000}

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        shutil.copy(REAL_YTDLP, Config.YT_DLP_EXE)
        Config.MAX_RETRIES = 1
        Config.DOWNLOAD_DIR = os.path.join(self.base, "downloads")
        sizes = self.SIZES

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(sizes[self.path]))
                self.end_headers()
                try:
                    for _ in range(0, sizes[self.path], 50_000):  # about 3 MB/s: the video takes a second
                        self.wfile.write(b"\0" * 50_000)
                        time.sleep(0.016)
                except OSError:
                    pass  # yt-dlp looks at the start of a file first

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.root = f"http://127.0.0.1:{server.server_address[1]}"

    def assert_runs_from_start_to_end(self, seen, title):
        self.assertEqual({p.title for p in seen}, {title})
        done = [p.done / p.total for p in seen]
        self.assertEqual(done, sorted(done))
        self.assertLess(done[0], 0.1)
        self.assertEqual(done[-1], 1)
        # In small steps: by itself yt-dlp reads more and more at once, here the last two thirds of the video.
        self.assertLess(max(b - a for a, b in itertools.pairwise(done)), 0.5)

    def test_one_file(self):
        seen = []
        self.assertTrue(DownloaderCore(self.log, on_progress=seen.append).run(self.root + "/video.mp4"))
        self.assertIsNone(seen.pop())
        self.assertEqual({p.total for p in seen}, {self.SIZES["/video.mp4"]})
        self.assert_runs_from_start_to_end(seen, "video")

    def test_video_and_audio_in_two_files(self):
        # As YouTube serves its better formats, with an exact and an estimated size each (measured).
        seen = self.download_two_files(lambda size: {"filesize": size, "filesize_approx": size - 1})
        self.assertEqual({p.total for p in seen}, {sum(self.SIZES.values())})
        self.assert_runs_from_start_to_end(seen, "標題 🎉")

    def test_video_and_audio_whose_sizes_the_site_does_not_tell(self):
        self.assert_runs_from_start_to_end(self.download_two_files(lambda size: {}), "標題 🎉")

    def download_two_files(self, sizes) -> list:
        """What is reported while both are downloaded. They are not merged: the ffmpeg of the tests is a fake one."""
        info = os.path.join(self.base, "info.json")
        formats = [
            {
                "format_id": name[1:6],
                "url": self.root + name,
                "ext": name[-3:],
                "protocol": "http",
                "vcodec": "none" if "audio" in name else "avc1",
                "acodec": "mp4a" if "audio" in name else "none",
                **sizes(size),
            }
            for name, size in self.SIZES.items()
        ]
        with open(info, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "id": "AbC123",
                    "title": "標題 🎉",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "formats": formats,
                },
                f,
            )
        cmd = DownloaderCore(self.log)._base_cmd("https://www.youtube.com/watch?v=AbC123", [], sites.GENERIC)
        cmd = cmd[: cmd.index("--")] + ["--load-info-json", info]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(len(os.listdir(Config.DOWNLOAD_DIR)), 2, r.stdout + r.stderr)
        reports = filter(None, map(downloader._PROGRESS_LINE.match, r.stdout.splitlines()))
        return [downloader.Progress.parse(report[1]) for report in reports]


@unittest.skipUnless(os.path.exists(REAL_YTDLP), "real yt-dlp not present")
class TestVideosOfOtherSitesWithTheSameFileName(Base):
    """yt-dlp's generic extractor (a direct media link, a manifest, a page it knows nothing about) takes id and title
    from the file name in the URL: ".../monday/video.mp4" and ".../friday/video.mp4" got one file name, so the second
    was skipped as "already downloaded", logged as a success and taken off the list (measured with the real yt-dlp)."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        shutil.copy(REAL_YTDLP, Config.YT_DLP_EXE)
        Config.MAX_RETRIES = 1
        Config.DOWNLOAD_DIR = os.path.join(self.base, "downloads")
        self.core = DownloaderCore(self.log)  # another site: a guest, no browser is looked at

    def serve(self, files: dict) -> str:
        """A local site: *files* maps a path to (content type, body)."""

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self, head=False):
                found = files.get(self.path)
                if found is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", found[0])
                self.send_header("Content-Length", str(len(found[1])))
                self.end_headers()
                if not head:
                    self.wfile.write(found[1])

            def do_HEAD(self):
                self.do_GET(head=True)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def downloaded(self) -> list[bytes]:
        """The contents of the files in the download folder, sorted."""
        found = []
        for name in os.listdir(Config.DOWNLOAD_DIR):
            with open(os.path.join(Config.DOWNLOAD_DIR, name), "rb") as f:
                found.append(f.read())
        return sorted(found)

    def test_two_videos_with_one_file_name_are_both_kept(self):
        monday, friday = b"monday " * 500, b"friday " * 500
        root = self.serve({"/monday/video.mp4": ("video/mp4", monday), "/friday/video.mp4": ("video/mp4", friday)})
        self.assertTrue(self.core.run(root + "/monday/video.mp4"))
        self.assertTrue(self.core.run(root + "/friday/video.mp4"))
        self.assertEqual(self.downloaded(), sorted([monday, friday]))
        self.assertTrue(self.core.run(root + "/monday/video.mp4"))  # the same URL again: already there
        self.assertEqual(self.downloaded(), sorted([monday, friday]))

    def test_two_pages_with_one_file_name_are_both_kept(self):
        # A page yt-dlp has no extractor for: its <video> is read by the "html5" extractor, which names it after the
        # page ("watch-1").
        pages = {}
        for day in ("monday", "friday"):
            page = f'<html><head><title>Watch</title></head><body><video src="/{day}/clip.mp4"></video></body></html>'
            pages[f"/{day}/watch.html"] = ("text/html", page.encode())
            pages[f"/{day}/clip.mp4"] = ("video/mp4", f"{day} ".encode() * 500)
        root = self.serve(pages)
        self.assertTrue(self.core.run(root + "/monday/watch.html"))
        self.assertTrue(self.core.run(root + "/friday/watch.html"))
        self.assertEqual(self.downloaded(), sorted([b"monday " * 500, b"friday " * 500]))

    def test_the_videos_of_one_page_with_a_long_name_are_all_kept(self):
        # Their ids are "<name>-1" and "<name>-2": cut short to keep the file name under the limit, they must still
        # differ. Uncut, such a name was too long for the file system.
        name = "p" * 200
        page = (
            f'<html><head><title>{name}</title></head><body><video src="/first.mp4"></video>'
            '<video src="/second.mp4"></video></body></html>'
        ).encode()
        first, second = b"first " * 500, b"second " * 500
        root = self.serve(
            {
                f"/{name}.html": ("text/html", page),
                "/first.mp4": ("video/mp4", first),
                "/second.mp4": ("video/mp4", second),
            }
        )
        self.assertTrue(self.core.run(f"{root}/{name}.html"))
        self.assertEqual(self.downloaded(), sorted([first, second]))

    def test_the_result_of_another_extractor_keeps_its_name(self):
        # Sites yt-dlp has an extractor for give every video an id of its own: their names stay as they are.
        info = os.path.join(self.base, "info.json")
        with open(info, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "id": "AbC123",
                    "title": "Some title",
                    "uploader": "Someone",
                    "ext": "mp4",
                    "extractor": "youtube",
                    "extractor_key": "Youtube",
                    "url": "http://127.0.0.1:9/x.mp4",
                    "protocol": "http",
                },
                f,
            )
        url = "https://www.youtube.com/watch?v=AbC123"
        cmd = self.core._base_cmd(url, [], sites.GENERIC)
        cmd = cmd[: cmd.index("--")] + ["--load-info-json", info, "--simulate", "--print", "filename"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.basename(r.stdout.strip()), "Someone_Some title_AbC123.mp4")


class TestOtherSites(FakeToolsBase):
    """A URL of another site goes to yt-dlp as it was pasted, with the format that suits most sites and no cookies."""

    def test_a_url_of_another_site_is_downloaded_as_written(self):
        url = "https://www.youtube.com/watch?v=AbC123xyz&t=5"
        self.assertTrue(self.core.run(url))
        args = self.calls()[0].split()
        self.assertEqual(args[-3:], ["--no-playlist", "--", url])
        self.assertEqual(args[args.index("-f") + 1], Config.FORMAT)
        self.assertEqual([a for a in args if a.startswith("--cookies")], [])

    def test_what_may_have_been_left_out_is_said(self):
        # One video of several at a URL of another site; the videos past the 8th of a list an X link leads to.
        x, other = "https://x.com/u/status/1", "https://video.example/v/1"
        for url, line, said in (
            (other, "[youtube] Downloading just the video abc because of --no-playlist", "Only one video"),
            (x, "[youtube:tab] Playlist p: Downloading 8 items of 12", "At most 8 video(s)"),
            (x, "[youtube:tab] Playlist p: Downloading 8 items", "At most 8 video(s)"),
            (x, "[twitter] Playlist p: Downloading 8 items of 8", None),
            (x, "[twitter] Playlist p: Downloading 4 items of 4", None),
            (other, "[youtube:tab] Playlist p: Downloading 8 items", None),
        ):
            with self.subTest(url=url, line=line):
                write_fake_ytdlp(f'echo "{line}"')
                with self.assertLogs(self.log, "INFO") as logs:
                    self.assertTrue(self.core.run(url))
                warnings = [entry for entry in logs.output if entry.startswith("WARNING")]
                self.assertEqual(len(warnings), 1 if said else 0, warnings)
                if said:
                    self.assertIn(said, warnings[0])

    def test_the_browser_chosen_for_other_sites_is_for_them_only(self):
        write_fake_ytdlp("""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            echo "Extracted 2 cookies from chrome"
            """)
        with mock.patch.object(Config, "OTHER_SITES_BROWSER", "chrome"):
            self.assertTrue(self.core.run("https://video.example/v/1"))
            self.assertTrue(self.core.run("https://x.com/u/status/1"))
        probe, other, x = (line.split() for line in self.calls())
        self.assertEqual(probe[-1], "https://example.invalid/")
        self.assertEqual(other[other.index("--cookies-from-browser") + 1], "chrome")
        self.assertNotIn("--cookies-from-browser", x)

    def test_a_failure_log_leaves_out_what_the_new_ids_print(self):
        # For a result of another extractor yt-dlp prints "[MetadataParser] Could not interpret ..." about the argument
        # that gives pages their ids: in a failure's log it read like the reason of the failure.
        write_fake_ytdlp("""\
            echo "[MetadataParser] Could not interpret '%(extractor)s' as '(?P<id>.+)'"
            echo "ERROR: unable to download video data: HTTP Error 403: Forbidden" >&2
            exit 1""")
        with self.assertLogs(self.log, "WARNING") as logs:
            self.assertFalse(self.core.run("https://video.example/v/1"))
        self.assertTrue(any("HTTP Error 403" in line for line in logs.output), logs.output)
        self.assertEqual([line for line in logs.output if "MetadataParser" in line], [])

    def test_only_other_sites_have_their_ids_changed(self):
        # X numbers its posts: its command line, and its file names, stay as they were.
        self.assertTrue(self.core.run("https://video.example/v/1"))
        self.assertTrue(self.core.run("https://x.com/u/status/1"))
        other, x = (line.split() for line in self.calls())
        self.assertIn("--parse-metadata", other)
        self.assertNotIn("--parse-metadata", x)


class TestErrorsOfOtherSitesThatRetryingCannotFix(FakeToolsBase):
    """yt-dlp's answers that no retry changes, in the words it uses for every site: they were tried MAX_RETRIES times,
    a wait in between, and a guest was not told that the video needs a login."""

    LOGIN = (
        "ERROR: [instagram] AbC123: This content is only available for registered users. Use --cookies, "
        "--cookies-from-browser, --username and --password, --netrc-cmd, or --netrc (instagram) to provide account "
        "credentials. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to "
        "manually pass cookies"
    )
    DRM = "ERROR: [vimeo] 123456: This video is DRM protected"
    GEO = (
        "ERROR: [bilibili] BV1xx411c7mD: The uploader has not made this video available in your country. You might "
        "want to use a VPN or a proxy server (with --proxy) to workaround."
    )

    def fail_with(self, message: str):
        write_fake_ytdlp(f"""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            echo "{message}" >&2
            exit 1
            """)

    def attempts(self, url: str, core=None) -> int:
        before = len(self.calls())
        self.assertFalse((core or self.core).run(url))
        return len(self.calls()) - before

    def test_are_tried_once(self):
        for message in (self.LOGIN, self.DRM, self.GEO):
            with self.subTest(message=message[:40]):
                self.fail_with(message)
                self.assertEqual(self.attempts("https://video.example/v/1"), 1)

    def test_x_keeps_its_own_list(self):
        self.fail_with(self.GEO)
        self.assertEqual(self.attempts("https://x.com/u/status/1"), Config.MAX_RETRIES)

    def test_a_guest_is_told_where_to_choose_a_browser(self):
        self.fail_with(self.LOGIN)
        with self.assertLogs(self.log, "INFO") as logs:
            self.attempts("https://video.example/v/1")
        self.assertTrue(any("not logged into this site" in line for line in logs.output), logs.output)
        self.assertTrue(any("Settings → Advanced" in line for line in logs.output), logs.output)

    def test_no_hint_when_cookies_were_sent(self):
        self.fail_with(self.LOGIN)
        mgr = BrowserCookieManager(self.log, sites.GENERIC)
        mgr._cookie_args = ["--cookies-from-browser", "firefox"]
        core = DownloaderCore(self.log, {sites.GENERIC.name: mgr})
        with self.assertLogs(self.log, "INFO") as logs:
            self.assertEqual(self.attempts("https://video.example/v/1", core), 1)
        self.assertEqual([line for line in logs.output if "not logged into" in line], [])


class TestTheNotLoggedInHintIsForGuestsOnly(FakeToolsBase):
    """X answers "No video could be found" for a post without a video too. The hint "you are not logged in" came with it
    even when the download had the login cookies (the real log: 1000 cookies extracted from Firefox, then that hint),
    which sent people after a login that was fine."""

    def hints(self, cookie_args):
        write_fake_ytdlp('echo "ERROR: [twitter] 1: No video could be found in this tweet" >&2; exit 1')
        mgr = BrowserCookieManager(self.log, sites.X)
        mgr._cookie_args = cookie_args
        core = DownloaderCore(self.log, {sites.X.name: mgr})
        with self.assertLogs(self.log, "INFO") as logs:
            self.assertFalse(core.run("https://x.com/u/status/1"))
        return [line for line in logs.output if "not logged into" in line]

    def test_no_hint_when_the_login_cookies_were_sent(self):
        self.assertEqual(self.hints(["--cookies", cookies_path()]), [])

    def test_a_guest_still_gets_the_hint(self):
        self.assertEqual(len(self.hints([])), 1)


class TestErrorsThatRetryingCannotFix(FakeToolsBase):
    """These were retried (with a wait in between) up to MAX_RETRIES times."""

    MESSAGES = (
        "unable to open for writing: [Errno 36] File name too long: 'x'",
        "unable to write data: [Errno 28] No space left on device",
    )

    def test_are_not_retried(self):
        for message in self.MESSAGES:
            with self.subTest(message=message):
                before = len(self.calls())
                write_fake_ytdlp(f"""\
                    echo "$@" >> "$(dirname "$0")/calls.log"
                    echo "ERROR: {message}" >&2
                    exit 1""")
                self.assertFalse(self.core.run("https://x.com/u/status/1"))
                self.assertEqual(len(self.calls()) - before, 1)


class TestUndecodableOutput(FakeToolsBase):
    """A stray non-UTF-8 byte in yt-dlp's output used to raise UnicodeDecodeError and abort the whole batch."""

    BAD_OUTPUT = """\
        echo "$@" >> "$(dirname "$0")/calls.log"
        printf 'ERROR: bad \\377\\376 bytes\\n' >&2
        exit 1"""

    def test_process_manager_replaces_bad_bytes(self):
        r = ProcessManager.run(
            ["sh", "-c", "printf 'bad \\377\\376 bytes' >&2; exit 1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("bad", r.stderr)

    def test_batch_keeps_going(self):
        write_fake_ytdlp(self.BAD_OUTPUT)
        done = threading.Event()
        thread = DownloadThread(["https://x.com/a/status/1", "https://x.com/b/status/2"], lambda pending: done.set())
        thread.start()
        thread.join(30)
        self.assertTrue(done.is_set())
        self.assertEqual(len(self.calls()), 2 * Config.MAX_RETRIES)  # both URLs were really attempted
        self.assertEqual(read_lines(Config.FAILED_FILE), ["https://x.com/a/status/1", "https://x.com/b/status/2"])


class TestMaxAttemptsMeaning(FakeToolsBase):
    """The setting was labelled "Max Retries" but N meant N *attempts* in total (first try included):
    3 gave 2 retries, and 1 meant no retry at all. The text now says what the code does."""

    def attempts_for(self, setting, fails_before_success):
        # a URL whose first `fails_before_success` tries fail with a transient error
        Config.MAX_RETRIES = setting
        counter = os.path.join(self.base, "tries")
        if os.path.exists(counter):
            os.remove(counter)
        write_fake_ytdlp(f"""\\
            echo "$@" >> "$(dirname "$0")/calls.log"
            n=$(cat "{counter}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{counter}"
            if [ "$n" -le {fails_before_success} ]; then echo "ERROR: HTTP Error 500" >&2; exit 1; fi
            exit 0""")
        before = len(self.calls())
        ok = self.core.run("https://x.com/u/status/1")
        return ok, len(self.calls()) - before

    def test_the_setting_is_the_total_number_of_tries(self):
        for setting in (1, 2, 3, 5):
            with self.subTest(setting=setting):
                ok, tries = self.attempts_for(setting, fails_before_success=999)  # never succeeds
                self.assertEqual((ok, tries), (False, setting))

    def test_one_means_no_retry_two_means_one_retry(self):
        self.assertEqual(self.attempts_for(1, fails_before_success=1), (False, 1))
        self.assertEqual(self.attempts_for(2, fails_before_success=1), (True, 2))
        self.assertEqual(self.attempts_for(2, fails_before_success=2), (False, 2))
        self.assertEqual(self.attempts_for(3, fails_before_success=2), (True, 3))

    def test_the_texts_say_what_the_number_means_in_both_languages(self):
        from inamber import translations

        for lang, label_word, first_try_word in (("en", "Attempts", "first try"), ("zh_TW", "嘗試", "含第一次")):
            self.assertIn(label_word, translations.TRANSLATIONS[lang]["label_max_retries"], lang)
            self.assertIn(first_try_word, translations.TRANSLATIONS[lang]["desc_max_retries"], lang)
        self.assertNotIn("Retries", translations.TRANSLATIONS["en"]["label_max_retries"])
        self.assertNotIn("重試次數", translations.TRANSLATIONS["zh_TW"]["label_max_retries"])


class TestFailedListHasNoDuplicates(FakeToolsBase):
    """failed_urls.txt gained another copy of a URL every time a batch failed on it again."""

    def test_a_url_that_keeps_failing_is_listed_once(self):
        with open(Config.FAILED_FILE, "w") as f:
            f.write("https://x.com/earlier/status/1\n")
        for _ in range(3):
            done = threading.Event()
            thread = DownloadThread(["https://x.com/gone/status/9"], lambda pending, done=done: done.set())
            thread.start()
            thread.join(20)
            self.assertTrue(done.is_set())
        self.assertEqual(
            read_lines(Config.FAILED_FILE), ["https://x.com/earlier/status/1", "https://x.com/gone/status/9"]
        )


class TestOtherFilesAreNeverDeleted(FakeToolsBase):
    """A failed download used to delete *any* .part/.ytdl file older than a day in the download folder
    (other programs' partial downloads, e.g. Firefox / Transmission, live there too)."""

    def test_failed_download_leaves_the_folder_alone(self):
        old = time.time() - 3 * 86400
        names = ("ubuntu.iso.part", "paper.docx.part", "old.mp4.ytdl", "notes.txt")
        for name in names:
            path = os.path.join(self.base, name)
            open(path, "w").close()
            os.utime(path, (old, old))
        self.assertFalse(self.core.run("https://x.com/flaky/status/3"))
        self.assertEqual(len(self.calls()), Config.MAX_RETRIES)
        for name in names:
            self.assertTrue(os.path.exists(os.path.join(self.base, name)), name)


class TestLeftoversOfSegmentedDownloads(FakeToolsBase):
    """yt-dlp resumes a segmented (HLS, DASH) download by its own note of how far it came. After a full disk or a stop
    that note can be wrong: the video then has parts missing or double, and counts as downloaded."""

    URL = "https://x.com/u/status/1"
    ALL = ("other.mp4.part", "v.mp4.part", "v.mp4.part-Frag3", "v.mp4.part-Frag4.part", "v.mp4.ytdl")

    def fake(self, ending, fragments="60", part="touch v.mp4.part"):
        """yt-dlp's two lines as it starts a segmented file, that file's leftovers (and another's), then *ending*."""
        write_fake_ytdlp(f"""\
            cd "$(dirname "$0")"
            printf '[hlsnative] Total fragments: {fragments}\\n[download] Destination: %s/v.mp4\\n' "$PWD"
            {part}
            touch v.mp4.ytdl v.mp4.part-Frag3 v.mp4.part-Frag4.part other.mp4.part
            {ending}
            """)

    def left(self):
        return sorted(name for name in os.listdir(self.base) if name.startswith(("v.mp4", "other")))

    def test_a_failed_run_takes_its_leftovers_and_nothing_else(self):
        self.fake("exit 1")
        self.assertFalse(self.core.run(self.URL))
        self.assertEqual(self.left(), ["other.mp4.part"])

    def test_so_does_a_stop(self):
        ProcessManager.clear_cancel()
        self.addCleanup(ProcessManager.clear_cancel)
        self.fake("sleep 30")

        def stop_once_there():
            end = time.time() + 10
            while not os.path.exists(os.path.join(self.base, "other.mp4.part")) and time.time() < end:
                time.sleep(0.02)
            ProcessManager.cancel()

        threading.Thread(target=stop_once_there, daemon=True).start()
        with self.assertRaises(CancelRequested):
            self.core.run(self.URL)
        self.assertEqual(self.left(), ["other.mp4.part"])

    def test_a_live_recording_and_a_finished_download_are_left_alone(self):
        for fragments, ending, ok in (("unknown (live)", "exit 1", False), ("60", "exit 0", True)):
            with self.subTest(fragments=fragments, ending=ending):
                self.fake(ending, fragments)
                self.assertEqual(self.core.run(self.URL), ok)
                self.assertEqual(self.left(), list(self.ALL))

    def test_a_leftover_that_cannot_be_deleted_is_reported(self):
        self.fake("exit 1", part="mkdir -p v.mp4.part")  # unlink() refuses a folder
        with self.assertLogs(self.log, "WARNING") as logs:
            self.assertFalse(self.core.run(self.URL))
        self.assertTrue(any("Cannot delete" in line and "v.mp4.part (" in line for line in logs.output), logs.output)


class TestListFileIsNotRewrittenNeedlessly(FakeToolsBase):
    """A batch used to replace download_queue.txt (temp file + fsync, i.e. milliseconds) even when its content did not
    change, so a URL another program appended in that window was silently lost."""

    def run_batch(self, urls):
        done = threading.Event()
        thread = DownloadThread(urls, lambda pending: done.set())
        thread.start()
        thread.join(30)
        self.assertTrue(done.is_set())

    def test_unchanged_list_file_is_left_alone(self):
        open(Config.LIST_FILE, "w").close()  # nothing stale, nothing appended
        inode = os.stat(Config.LIST_FILE).st_ino
        self.run_batch(["https://x.com/a/status/1?ok"])
        self.assertEqual(os.stat(Config.LIST_FILE).st_ino, inode)  # never replaced

    def test_urls_appended_during_the_batch_are_kept_without_a_rewrite(self):
        open(Config.LIST_FILE, "w").close()
        inode = os.stat(Config.LIST_FILE).st_ino
        orig_run = DownloaderCore.run

        def run_and_append(core, url):
            with open(Config.LIST_FILE, "a") as f:  # another program appends mid-download
                f.write("https://x.com/new/status/7\n")
            return orig_run(core, url)

        with mock.patch.object(DownloaderCore, "run", run_and_append):
            self.run_batch(["https://x.com/a/status/1?ok"])
        self.assertEqual(read_lines(Config.LIST_FILE), ["https://x.com/new/status/7"])
        self.assertEqual(os.stat(Config.LIST_FILE).st_ino, inode)


class TestErrorsAreJudgedByWhatYtDlpReportsOnStderr(FakeToolsBase):
    """yt-dlp prints "[download] Destination: <title>" on stdout, and a title can hold any phrase. A tweet whose title
    said "does not exist" was given up after one try, and one with "Connection reset" in it was taken for a dead
    network (its URL stayed in the list, and three in a row stopped the batch), whatever had really gone wrong."""

    def fail_with_title(self, title, error="ERROR: unable to download video data: HTTP Error 503: Service Unavailable"):
        write_fake_ytdlp(f"""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            echo "[download] Destination: /x/NA_{title}_1.mp4"
            echo "{error}" >&2
            exit 1""")

    def test_a_title_that_sounds_like_an_unrecoverable_error_is_still_retried(self):
        self.fail_with_title("Mars does not exist anymore")
        self.assertFalse(self.core.run("https://x.com/u/status/1"))
        self.assertEqual(len(self.calls()), Config.MAX_RETRIES)

    def test_a_title_that_sounds_like_a_dead_network_is_not_one(self):
        self.fail_with_title("Connection reset by peer lol")
        self.assertFalse(self.core.run("https://x.com/u/status/1"))
        self.assertFalse(self.core.network_failure)

    def test_what_yt_dlp_reports_on_stderr_still_counts(self):
        self.fail_with_title("Sunset timelapse", "ERROR: [twitter] 1: No video could be found in this tweet")
        self.assertFalse(self.core.run("https://x.com/u/status/1"))
        self.assertEqual(len(self.calls()), 1)  # unrecoverable: not retried
        self.fail_with_title(
            "Sunset timelapse", "ERROR: <urlopen error [Errno -3] Temporary failure in name resolution>"
        )
        self.assertFalse(self.core.run("https://x.com/u/status/2"))
        self.assertTrue(self.core.network_failure)


class TestNetworkFlagBelongsToTheLastUrl(FakeToolsBase):
    """DownloaderCore.network_failure says whether the *last* run() failed because the network is down; a URL that
    run() turned away at once (a page that no site can download) kept the answer of the URL before it."""

    def test_a_url_that_is_not_attempted_is_not_blamed_on_the_network(self):
        write_fake_ytdlp("""\
            echo "ERROR: <urlopen error [Errno 111] Connection refused>" >&2
            exit 1""")
        self.assertFalse(self.core.run("https://x.com/u/status/1"))
        self.assertTrue(self.core.network_failure)
        self.assertFalse(self.core.run("https://x.com/someone"))  # a profile: not even tried
        self.assertFalse(self.core.network_failure)


class TestFailedListIsWrittenLikeEveryOtherFile(FakeToolsBase):
    """failed_urls.txt was the one file that was appended to in place instead of getting the atomic write (temp
    file + fsync + rename) of all the others. A list that ends without a newline (edited by hand) also glued the next
    URL onto its last line."""

    def test_a_list_without_a_final_newline_gets_the_next_url_on_its_own_line(self):
        with open(Config.FAILED_FILE, "w") as f:
            f.write("https://x.com/old/status/1")  # no newline at the end
        done = threading.Event()
        thread = DownloadThread(["https://x.com/gone/status/9"], lambda pending: done.set())
        thread.start()
        thread.join(20)
        self.assertTrue(done.is_set())
        self.assertEqual(read_lines(Config.FAILED_FILE), ["https://x.com/old/status/1", "https://x.com/gone/status/9"])

    def test_a_write_that_dies_before_the_rename_leaves_the_old_list_intact(self):
        with open(Config.FAILED_FILE, "w") as f:
            f.write("https://x.com/old/status/1\n")
        child = textwrap.dedent(f"""\
            import os, signal, sys
            sys.path.insert(0, {PROJECT!r})
            from inamber import file_utils
            from inamber.config import Config
            from inamber.downloader import DownloadThread
            Config.FAILED_FILE = {Config.FAILED_FILE!r}
            Config.LIST_FILE = {Config.LIST_FILE!r}
            file_utils.os.replace = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
            DownloadThread([], lambda pending: None)._record_failure("https://x.com/gone/status/9")
        """)
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child], capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)  # the premise: it died right before the rename
        self.assertEqual(read_lines(Config.FAILED_FILE), ["https://x.com/old/status/1"])


class TestYtDlpIgnoresConfigFiles(FakeToolsBase):
    """yt-dlp also reads a yt-dlp.conf from the folder given to -P (the download folder) and, without -P, from the
    current folder. Only the cookie probe passed --ignore-config, so a download folder that other people can write
    to (a shared drive, a synced folder) could change what yt-dlp does."""

    def test_every_yt_dlp_call_ignores_config_files(self):
        write_fake_ytdlp("""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            exit 0
        """)
        self.assertTrue(self.core.run("https://x.com/u/status/1"))
        EnvManager(self.log).update_yt_dlp()
        BrowserCookieManager(self.log, sites.X)._test_browser_cookies("firefox")
        calls = self.calls()
        self.assertEqual(len(calls), 3, calls)  # download, update, cookie probe
        self.assertEqual([c for c in calls if "--ignore-config" not in c.split()], [])


class TestUndecodableQueueFiles(BatchBase):
    """A download_queue.txt note saved as Big5 / UTF-16 made read_lines() raise: the batch aborted, nothing was
    downloaded."""

    def write_bad_list(self, *lines):
        with open(Config.LIST_FILE, "wb") as f:
            f.write(b"\xff\xfe\xfa note\n" + "".join(line + "\n" for line in lines).encode())

    def test_read_lines_keeps_the_urls(self):
        self.write_bad_list("https://x.com/ok/status/1")
        self.assertIn("https://x.com/ok/status/1", read_lines(Config.LIST_FILE))

    def test_batch_runs_and_list_survives(self):
        self.write_bad_list("https://x.com/ok/status/1")
        pending = self.run_batch(["https://x.com/ok/status/1", "https://x.com/ok/status/2"])
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(pending, [])


class TestDenoIsForOtherSitesOnly(BatchBase):
    """yt-dlp needs a JavaScript runtime for YouTube and finds none in the project folder by itself; X never needs one."""

    def test_a_batch_of_x_alone_does_not_fetch_it(self):
        with mock.patch.object(EnvManager, "_download_deno", return_value=False) as fetch:
            self.run_batch(["https://x.com/ok/status/1"])
        self.assertFalse(fetch.called)

    def test_a_batch_with_another_site_tries_it_and_goes_on_without_it(self):
        with mock.patch.object(EnvManager, "_download_deno", return_value=False) as fetch:
            pending = self.run_batch(["https://x.com/ok/status/1", "https://video.example/v/1"])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(pending, [])

    def test_only_other_sites_get_it_on_their_command_line(self):
        with open(Config.DENO_EXE, "w") as f:
            f.write("#!/bin/sh\necho deno 2.0.0\n" + "#" * 2048 + "\n")
        os.chmod(Config.DENO_EXE, 0o755)
        self.assertTrue(self.core.run("https://video.example/v/1"))
        self.assertTrue(self.core.run("https://x.com/u/status/1"))
        other, x = (line.split() for line in self.calls())
        self.assertEqual(other[other.index("--js-runtimes") + 1], "deno:" + Config.DENO_EXE)
        self.assertEqual(other[-3:], ["--no-playlist", "--", "https://video.example/v/1"])
        self.assertNotIn("--js-runtimes", x)

    def test_without_it_no_runtime_is_named(self):
        self.assertTrue(self.core.run("https://video.example/v/1"))
        self.assertNotIn("--js-runtimes", self.calls()[0].split())


class TestOneBadUrlDoesNotStopTheBatch(BatchBase):
    """An exception other than OSError / CalledProcessError (NUL byte -> ValueError) aborted the batch,
    and the offending URL was put back first, so every rerun stopped at the same place."""

    POISON = "https://x.com/a\x00b/status/1"  # no site takes it: subprocess would raise ValueError for the NUL byte

    def test_rest_of_the_batch_is_downloaded_and_the_url_is_recorded(self):
        pending = self.run_batch(["https://x.com/ok/status/1", self.POISON, "https://x.com/ok/status/2"])
        self.assertEqual(len(self.calls()), 2)  # both good URLs were downloaded
        self.assertEqual(read_lines(Config.FAILED_FILE), [self.POISON])
        self.assertEqual(pending, [])

    def test_an_unexpected_error_fails_that_url_only(self):
        urls = [f"https://x.com/ok/status/{i}" for i in (1, 2, 3)]
        with mock.patch.object(DownloaderCore, "run", side_effect=[True, ValueError("boom"), True]):
            pending = self.run_batch(urls)
        self.assertEqual(read_lines(Config.FAILED_FILE), [urls[1]])
        self.assertEqual(pending, [])


class TestFailedListUnwritable(BatchBase):
    """A failed URL used to vanish without a trace when failed_urls.txt could not be written."""

    def test_url_is_named_in_the_log(self):
        os.mkdir(Config.FAILED_FILE)  # reading it, like replacing it -> IsADirectoryError
        with self.assertLogs("inamber", level="ERROR") as logs:
            self.run_batch(["https://x.com/gone/status/9"])
        self.assertTrue(
            any("failed_urls.txt" in line and "https://x.com/gone/status/9" in line for line in logs.output),
            logs.output,
        )


class TestNetworkDown(BatchBase):
    """A dead network used to push the whole queue into failed_urls.txt and empty the GUI list."""

    def setUp(self):
        super().setUp()
        write_fake_ytdlp(BY_HOST)

    def test_batch_stops_and_keeps_every_url(self):
        urls = [f"https://x.com/dns{i}/status/{i}" for i in range(1, 7)]
        pending = self.run_batch(urls)
        self.assertEqual(len(self.calls()), 3 * Config.MAX_RETRIES)  # stopped after the 3rd URL
        self.assertEqual(pending, urls)  # nothing lost, original order
        self.assertFalse(os.path.exists(Config.FAILED_FILE))

    def test_a_success_resets_the_count(self):
        urls = [
            "https://x.com/dns1/status/1",
            "https://x.com/dns2/status/2",
            "https://x.com/ok/status/3",
            "https://x.com/dns4/status/4",
            "https://x.com/dns5/status/5",
            "https://x.com/ok/status/6",
        ]
        pending = self.run_batch(urls)
        self.assertEqual(len(self.calls()), 4 * Config.MAX_RETRIES + 2)  # every URL was tried
        self.assertEqual(pending, [urls[0], urls[1], urls[3], urls[4]])  # only the offline ones come back
        self.assertFalse(os.path.exists(Config.FAILED_FILE))

    def test_ordinary_failures_still_go_to_failed_list(self):
        urls = [f"https://x.com/gone/status/{i}" for i in range(1, 6)]
        pending = self.run_batch(urls)
        self.assertEqual(read_lines(Config.FAILED_FILE), urls)  # not mistaken for a network problem
        self.assertEqual(pending, [])


class TestCancel(BatchBase):
    """Nothing could end a stuck download except closing the program."""

    def setUp(self):
        super().setUp()
        ProcessManager.clear_cancel()
        self.addCleanup(ProcessManager.clear_cancel)
        write_fake_ytdlp(BY_HOST)

    def start(self, urls):
        pending, done = [], threading.Event()
        thread = DownloadThread(urls, lambda p: (pending.extend(p), done.set()))
        thread.start()
        self.addCleanup(thread.join, 10)  # also when an assertion fails: no worker outlives its test
        return pending, done

    def wait_for_calls(self, n):
        end = time.time() + 10
        while len(self.calls()) < n and time.time() < end:
            time.sleep(0.02)
        self.assertGreaterEqual(len(self.calls()), n)

    def test_cancel_stops_the_running_download_and_returns_the_urls(self):
        urls = ["https://x.com/ok/status/1", "https://x.com/slow/status/2", "https://x.com/ok/status/3"]
        pending, done = self.start(urls)
        self.wait_for_calls(2)  # the slow download is running
        ProcessManager.cancel()
        self.assertTrue(done.wait(10), "cancel did not end the batch")
        self.assertEqual(pending, urls[1:])  # the interrupted URL is not 'failed'
        self.assertFalse(os.path.exists(Config.FAILED_FILE))
        self.assertFalse(ProcessManager.is_shutting_down())  # the program itself keeps running

    def test_cancel_interrupts_the_wait_between_retries(self):
        patcher = mock.patch.object(Config, "RETRY_DELAY", 60)
        patcher.start()
        self.addCleanup(patcher.stop)
        write_fake_ytdlp(BY_HOST.replace("*slow*) sleep 30 ;;", "*slow*) echo 'ERROR: HTTP Error 500' >&2; exit 1 ;;"))
        pending, done = self.start(["https://x.com/slow/status/1"])
        self.wait_for_calls(1)
        time.sleep(0.3)  # now inside the 60 s wait
        ProcessManager.cancel()
        self.assertTrue(done.wait(5), "cancel did not interrupt the retry wait")
        self.assertEqual(pending, ["https://x.com/slow/status/1"])

    def test_no_new_process_after_cancel_until_cleared(self):
        ProcessManager.cancel()
        with self.assertRaises(CancelRequested):
            DownloaderCore(self.log).run("https://x.com/ok/status/1")
        self.assertEqual(self.calls(), [])
        ProcessManager.clear_cancel()
        self.assertTrue(DownloaderCore(self.log).run("https://x.com/ok/status/1"))


class TestListChangesDuringABatch(Base):
    """download_queue.txt edits around a running batch: a URL added again during its own download is kept, one removed
    in the window stays gone, and URLs appended as the batch starts are kept."""

    # --- 2. Core: DownloadThread Queue Concurrency & Stale List ---
    def test_core_readded_identical_url_during_download_survives(self):
        """CRITICAL: If user re-adds an identical URL during download, it MUST NOT be dropped as stale."""
        self.install_fake_tools()
        batch_url = "https://x.com/user/status/100?ok"
        atomic_write_lines(Config.LIST_FILE, [batch_url])

        done = []
        ev = threading.Event()

        def on_finish(pending):
            done.append(pending)
            ev.set()

        orig_run = DownloaderCore.run

        def slow_run(core_inst, url):
            # Mid-download: user appends the EXACT SAME URL back into download_queue.txt
            with open(Config.LIST_FILE, "a") as f:
                f.write(f"{batch_url}\n")
            return orig_run(core_inst, url)

        with mock.patch.object(DownloaderCore, "run", side_effect=slow_run, autospec=True):
            thread = DownloadThread([batch_url], on_finish=on_finish)
            thread.start()
            thread.join(timeout=10)

        self.assertTrue(ev.is_set())
        # The re-added URL MUST survive into download_queue.txt!
        self.assertIn(batch_url, read_lines(Config.LIST_FILE))
        self.assertEqual(done, [[batch_url]])

    def test_core_dropped_url_in_ui_does_not_resurrect(self):
        """If user removed a URL in UI before download, it must NOT come back after download."""
        self.install_fake_tools()
        stale_url = "https://x.com/stale_removed_in_ui/status/1"
        kept_url = "https://x.com/ok/status/2"

        # Initially download_queue.txt has both
        atomic_write_lines(Config.LIST_FILE, [stale_url, kept_url])

        done = []
        # UI only submits kept_url
        thread = DownloadThread([kept_url], on_finish=done.append)
        thread.start()
        thread.join(timeout=10)

        # stale_url must be gone!
        self.assertEqual(read_lines(Config.LIST_FILE), [])
        self.assertEqual(done, [[]])

    def test_core_external_additions_before_run_start_survive(self):
        """A URL appended to download_queue.txt after the batch was set up (its lines are known by then) but before it
        starts counts as new and is kept. (The append used to race the start of the batch, 50 times over: one that
        lands in the milliseconds while the file is rewritten is lost, as the README says, and under load about half
        the runs failed. That window cannot be closed without the appending program's cooperation.)"""
        self.install_fake_tools()
        batch_url = "https://x.com/ok/status/1"
        ext_url = "https://x.com/ext/status/2"
        atomic_write_lines(Config.LIST_FILE, [batch_url])
        done = threading.Event()
        thread = DownloadThread([batch_url], on_finish=lambda p: done.set())
        with open(Config.LIST_FILE, "a") as f:
            f.write(f"{ext_url}\n")
        thread.start()
        self.assertTrue(done.wait(10))
        self.assertEqual(read_lines(Config.LIST_FILE), [ext_url])


if __name__ == "__main__":
    unittest.main()
