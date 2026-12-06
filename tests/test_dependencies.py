"""dependencies.py: finding, downloading and updating yt-dlp and ffmpeg."""
import hashlib
import io
import logging
import os
import subprocess
import sys
import tarfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from common import (
    Base, Config, DownloaderCore, DownloadThread, EnvManager, PROJECT, ProcessManager, ShutdownRequested, read_calls,
    write_fake_ytdlp,
)


class TestEnvManager(Base):
    def test_restores_exec_bit(self):
        self.install_fake_tools()
        os.chmod(Config.YT_DLP_EXE, 0o644)
        self.assertTrue(EnvManager(self.log).check_all())
        self.assertTrue(os.access(Config.YT_DLP_EXE, os.X_OK))

    def test_a_file_too_small_to_be_a_program_is_fetched_again(self):
        with open(Config.YT_DLP_EXE, "wb") as f:
            f.write(b"tiny")
        os.chmod(Config.YT_DLP_EXE, 0o755)
        fetched = []
        self.assertTrue(EnvManager(self.log)._ensure(Config.YT_DLP_EXE, "yt-dlp", lambda: fetched.append(1) or True))
        self.assertEqual(fetched, [1])

    def test_download_failure_is_handled(self):
        # Taken first: on a host with an ffmpeg installed, check_all() switches Config.FFMPEG_EXE to it.
        leftovers = (Config.YT_DLP_EXE + ".tmp", Config.FFMPEG_EXE + ".tmp", Config.FFMPEG_ARCHIVE)
        t0 = time.time()
        self.assertFalse(EnvManager(self.log).check_all())
        self.assertLess(time.time() - t0, 15)
        for leftover in leftovers:
            self.assertFalse(os.path.exists(leftover), leftover)

    def _serve(self):
        """Local HTTP server: /full is complete, /short promises 10000 bytes but sends 3000."""
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                promised = 3000 if self.path == "/full" else 10000
                self.send_response(200)
                self.send_header("Content-Length", str(promised))
                self.end_headers()
                self.wfile.write(b"x" * 3000)   # then the connection is closed

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_truncated_download_is_rejected(self):
        url = self._serve()
        dest = os.path.join(self.base, "dl")
        EnvManager._fetch(url + "/full", dest)
        self.assertEqual(os.path.getsize(dest), 3000)
        with self.assertRaises(OSError):
            EnvManager._fetch(url + "/short", dest)

    def test_truncated_yt_dlp_is_not_installed(self):
        # 3000 bytes would pass the "> 1024 bytes" sanity check and be reused forever
        Config.YT_DLP_URL = self._serve() + "/short"
        self.assertFalse(EnvManager(self.log)._download_yt_dlp())
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE))
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE + ".tmp"))

    def test_update_never_raises(self):
        env = EnvManager(self.log)
        env.update_yt_dlp()                                     # Case 1: missing binary
        with open(Config.YT_DLP_EXE, "w") as f:
            f.write("not executable")
        os.chmod(Config.YT_DLP_EXE, 0o644)
        env.update_yt_dlp()                                     # Case 2: non-executable binary (catches PermissionError)
        with open(Config.YT_DLP_EXE, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(Config.YT_DLP_EXE, 0o755)
        env.update_yt_dlp()                                     # Case 3: execution failure (catches CalledProcessError)


class TestSystemFfmpegFallback(Base):
    """Without a downloadable ffmpeg (unsupported CPU, offline) every batch aborted although an ffmpeg was
    installed on the system, which is exactly what the error message told users to do."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        os.remove(Config.FFMPEG_EXE)
        bindir = os.path.join(self.base, "sysbin")
        os.makedirs(bindir)
        self.system_ffmpeg = os.path.join(bindir, "ffmpeg")
        with open(self.system_ffmpeg, "w") as f:
            f.write("#!/bin/sh\n" + "#" * 2048 + "\n")
        os.chmod(self.system_ffmpeg, 0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + os.environ["PATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_used_when_this_architecture_has_no_download(self):
        Config.FFMPEG_URL = ""
        self.assertTrue(EnvManager(self.log).check_all())
        self.assertEqual(Config.FFMPEG_EXE, self.system_ffmpeg)

    def test_used_when_the_download_fails(self):
        self.assertTrue(EnvManager(self.log).check_all())     # point_config_to() made the URL unreachable
        self.assertEqual(Config.FFMPEG_EXE, self.system_ffmpeg)

    def test_a_small_system_ffmpeg_is_not_downloaded_over(self):
        # A wrapper script (`exec docker run ... ffmpeg "$@"`) is far below 1 KiB. Taken for a damaged download, it was
        # fetched again by the next batch, and the new ffmpeg was written over the user's own file (measured: outside the
        # project folder, which stayed empty).
        wrapper = '#!/bin/sh\nexec docker run --rm -v "$PWD:/w" -w /w jrottenberg/ffmpeg "$@"\n'
        with open(self.system_ffmpeg, "w") as f:
            f.write(wrapper)
        self.assertTrue(EnvManager(self.log).check_all())     # the download fails: the system's ffmpeg is used
        self.assertEqual(Config.FFMPEG_EXE, self.system_ffmpeg)
        with mock.patch.object(EnvManager, "_download_ffmpeg") as fetch:
            self.assertTrue(EnvManager(self.log).check_all())     # the next batch
        self.assertFalse(fetch.called)
        with open(self.system_ffmpeg) as f:
            self.assertEqual(f.read(), wrapper)

    def test_yt_dlp_is_pointed_at_it(self):
        Config.FFMPEG_URL = ""
        EnvManager(self.log).check_all()
        cmd = DownloaderCore(self.log)._base_cmd("https://x.com/u/status/1", [])
        self.assertEqual(cmd[cmd.index("--ffmpeg-location") + 1], os.path.dirname(self.system_ffmpeg))

    def test_the_bundled_location_is_unchanged_otherwise(self):
        self.install_fake_tools()
        self.assertTrue(EnvManager(self.log).check_all())
        cmd = DownloaderCore(self.log)._base_cmd("https://x.com/u/status/1", [])
        self.assertEqual(cmd[cmd.index("--ffmpeg-location") + 1], Config.BASE_PATH)

    def test_still_fails_cleanly_without_any_ffmpeg(self):
        Config.FFMPEG_URL = ""
        with mock.patch("xdownloader.dependencies.shutil.which", return_value=None):
            self.assertFalse(EnvManager(self.log).check_all())


class TestProgramWithoutItsLauncher(Base):
    """Where the system cannot start a downloaded program itself (Alpine, NixOS), dependencies.py keeps it as
    <name>.bin and puts a launcher script under <name>. A leftover .bin without the script (script deleted, or a
    process killed between the two steps) counted as "installed": _ensure() then failed with "not executable: No such
    file" on every start and never fetched the program again."""

    def setUp(self):
        super().setUp()
        from xdownloader.dependencies import BIN_SUFFIX
        self.exe = os.path.join(self.base, "yt-dlp")
        with open(self.exe + BIN_SUFFIX, "wb") as f:
            f.write(b"x" * 4096)
        self.fetched = []

    def ensure(self):
        return EnvManager(self.log)._ensure(self.exe, "yt-dlp", lambda: self.fetched.append(1) or True)

    def test_the_program_without_its_launcher_is_fetched_again(self):
        self.assertTrue(self.ensure())
        self.assertEqual(self.fetched, [1])

    def test_the_program_with_its_launcher_is_accepted(self):
        with open(self.exe, "w") as f:
            f.write("#!/bin/sh\nexec true\n")                            # small, as the real launcher is
        os.chmod(self.exe, 0o755)
        self.assertTrue(self.ensure())
        self.assertEqual(self.fetched, [])


class TestDownloadUrlPerCpu(unittest.TestCase):
    """yt-dlp stopped publishing yt-dlp_linux_armv7l: on 32-bit ARM the first run ended with a 404, and the error
    sent the user to that same dead link. The architecture-independent build runs there instead."""

    def url_on(self, cpu: str) -> str:
        code = (f"import platform\nplatform.machine = lambda: {cpu!r}\n"
                "from xdownloader.config import Config\nprint(Config.YT_DLP_URL)\n")
        return subprocess.run([sys.executable, "-c", code], cwd=PROJECT, stdout=subprocess.PIPE, text=True,
                              check=True).stdout.strip()

    def test_32_bit_arm_gets_the_architecture_independent_build(self):
        for cpu in ("armv7l", "armv6l"):
            self.assertTrue(self.url_on(cpu).endswith("/download/yt-dlp"), cpu)


class TestFfmpegHintFitsEveryDistribution(Base):
    """Without a build for this CPU the program asks for a system ffmpeg, and `apt` only exists on some systems."""

    def test_the_message_names_no_package_manager(self):
        Config.FFMPEG_URL = ""
        with mock.patch("shutil.which", return_value=None), self.assertLogs(self.log, "ERROR") as logs:
            self.assertFalse(EnvManager(self.log)._download_ffmpeg())
        self.assertNotIn("apt", "\n".join(logs.output))


class TestDownloadedToolsMatchTheirChecksums(Base):
    """yt-dlp and ffmpeg were installed and started as soon as a download was complete: nothing compared them with the
    SHA-256 list both projects publish next to the download, so a corrupted or swapped file ran as it came."""

    PROGRAM = b"#!/bin/sh\necho 1.0\n" + b"#" * 2048 + b"\n"

    def serve(self, files: dict) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def checksums(name: str, data: bytes) -> bytes:
        """A list in the usual `sha256sum` format that gives *data*'s digest for *name*."""
        return f"{'0' * 64}  another-file\n{hashlib.sha256(data).hexdigest()}  {name}\n".encode()

    def yt_dlp_with(self, checksums) -> bool:
        files = {"/rel/yt-dlp_linux": self.PROGRAM}
        if checksums is not None:
            files["/rel/SHA2-256SUMS"] = checksums
        Config.YT_DLP_URL = self.serve(files) + "/rel/yt-dlp_linux"
        return EnvManager(self.log)._download_yt_dlp()

    def test_a_listed_download_is_installed(self):
        self.assertTrue(self.yt_dlp_with(self.checksums("yt-dlp_linux", self.PROGRAM)))
        with open(Config.YT_DLP_EXE, "rb") as f:
            self.assertEqual(f.read(), self.PROGRAM)

    def test_a_download_that_differs_from_the_list_is_not_installed(self):
        self.assertFalse(self.yt_dlp_with(self.checksums("yt-dlp_linux", b"another build")))
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE))
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE + ".tmp"))

    def test_a_download_the_list_does_not_name_is_not_installed(self):
        self.assertFalse(self.yt_dlp_with(self.checksums("yt-dlp_linux_aarch64", self.PROGRAM)))
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE))

    def test_without_the_list_nothing_is_installed(self):
        self.assertFalse(self.yt_dlp_with(None))
        self.assertFalse(os.path.exists(Config.YT_DLP_EXE))

    def test_ffmpeg_is_checked_against_its_own_list(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:xz") as tar:
            entry = tarfile.TarInfo("ffmpeg-master/bin/ffmpeg")
            entry.size = len(self.PROGRAM)
            tar.addfile(entry, io.BytesIO(self.PROGRAM))
        archive = buf.getvalue()
        name = "ffmpeg-master-latest-linux64-gpl.tar.xz"
        with mock.patch("xdownloader.dependencies.shutil.which", return_value=None):  # no system ffmpeg to fall back on
            for listed, installed in ((b"another build", False), (archive, True)):
                Config.FFMPEG_URL = self.serve({f"/latest/{name}": archive,
                                                "/latest/checksums.sha256": self.checksums(name, listed)}) + f"/latest/{name}"
                self.assertEqual(EnvManager(self.log)._download_ffmpeg(), installed)
                self.assertEqual(os.path.exists(Config.FFMPEG_EXE), installed)

    def test_ffmpeg_is_taken_out_without_unpacking_the_rest_of_the_archive(self):
        # The real archive (65 MB) unpacks to 560 MB: ffmpeg first, then ffplay, ffprobe and the documentation. Listing
        # every member unpacked all of it, and taking ffmpeg out then started over from the beginning (measured on the
        # real archive: 5.7 s instead of 2.5 s, the same file). Here what follows ffmpeg cannot even be read: cut off.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:xz") as tar:
            for member, data in (("ffmpeg-master/bin/ffmpeg", self.PROGRAM),
                                 ("ffmpeg-master/bin/ffplay", os.urandom(1 << 18))):
                entry = tarfile.TarInfo(member)
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
        archive = buf.getvalue()[:-(1 << 16)]
        name = "ffmpeg-master-latest-linux64-gpl.tar.xz"
        Config.FFMPEG_URL = self.serve({f"/latest/{name}": archive,
                                        "/latest/checksums.sha256": self.checksums(name, archive)}) + f"/latest/{name}"
        with mock.patch("xdownloader.dependencies.shutil.which", return_value=None):  # no system ffmpeg to fall back on
            self.assertTrue(EnvManager(self.log)._download_ffmpeg())
        with open(Config.FFMPEG_EXE, "rb") as f:
            self.assertEqual(f.read(), self.PROGRAM)


class TestDenoForOtherSites(Base):
    """yt-dlp needs a JavaScript runtime for YouTube (since 2025.11). Deno is fetched and checked like yt-dlp and ffmpeg,
    but only for a batch with a URL of another site, and a batch never waits for it: without it YouTube finds fewer
    formats, and everything else is the same."""
    NAME = "deno-x86_64-unknown-linux-gnu.zip"
    PROGRAM = TestDownloadedToolsMatchTheirChecksums.PROGRAM
    serve = TestDownloadedToolsMatchTheirChecksums.serve
    checksums = staticmethod(TestDownloadedToolsMatchTheirChecksums.checksums)

    def setUp(self):
        super().setUp()
        self.install_fake_tools()

    @classmethod
    def zipped(cls, member: str = "deno") -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(member, cls.PROGRAM)
        return buf.getvalue()

    def deno_from(self, archive: bytes, listed: bytes | None = None):
        """Deno's download and its own SHA-256 list (<name>.sha256sum) on a local server."""
        Config.DENO_URL = self.serve({
            f"/latest/download/{self.NAME}": archive,
            f"/latest/download/{self.NAME}.sha256sum": self.checksums(self.NAME, archive if listed is None else listed),
        }) + f"/latest/download/{self.NAME}"

    def leftovers(self):
        return [p for p in (Config.DENO_EXE + ".tmp", Config.DENO_ARCHIVE) if os.path.exists(p)]

    def test_it_is_installed_for_a_batch_with_another_site(self):
        self.deno_from(self.zipped())
        self.assertTrue(EnvManager(self.log).check_all(js_runtime=True))
        with open(Config.DENO_EXE, "rb") as f:
            self.assertEqual(f.read(), self.PROGRAM)
        self.assertTrue(os.access(Config.DENO_EXE, os.X_OK))
        self.assertEqual(self.leftovers(), [])

    def test_it_is_not_fetched_for_x_alone(self):
        self.deno_from(self.zipped())
        self.assertTrue(EnvManager(self.log).check_all())
        self.assertFalse(os.path.exists(Config.DENO_EXE))

    def test_without_it_the_batch_goes_on(self):
        for name, archive, listed in (("another build", self.zipped(), b"another build"),
                                      ("no deno in the zip", self.zipped("bin/deno"), None),
                                      ("not a zip", b"PK, but not a zip", None)):
            with self.subTest(name):
                self.deno_from(archive, listed)
                with self.assertLogs(self.log, "WARNING") as logs:
                    self.assertTrue(EnvManager(self.log).check_all(js_runtime=True))
                self.assertFalse(os.path.exists(Config.DENO_EXE))
                self.assertEqual(self.leftovers(), [])
                self.assertTrue(any("Deno download failed" in line for line in logs.output), logs.output)

    def test_a_cpu_without_a_build_is_only_reported(self):
        Config.DENO_URL = ""
        with self.assertLogs(self.log, "INFO") as logs:
            self.assertTrue(EnvManager(self.log).check_all(js_runtime=True))
        self.assertTrue(any("No Deno build" in line for line in logs.output), logs.output)
        self.assertEqual([line for line in logs.output if "Missing or corrupted" in line], [])

    def test_it_is_not_fetched_while_yt_dlp_is_missing(self):
        os.remove(Config.YT_DLP_EXE)                        # and YT_DLP_URL cannot be reached: it stays missing
        with mock.patch.object(EnvManager, "_download_deno") as fetch:
            self.assertFalse(EnvManager(self.log).check_all(js_runtime=True))
        self.assertFalse(fetch.called)

    def test_a_stop_while_it_is_fetched_is_a_stop(self):
        ProcessManager.cancel()                             # the Stop button, while the download runs
        self.addCleanup(ProcessManager.clear_cancel)
        self.deno_from(self.zipped())
        with self.assertRaises(ShutdownRequested):          # CancelRequested: not a failed download
            EnvManager(self.log)._download_deno()
        self.assertFalse(os.path.exists(Config.DENO_EXE))
        self.assertEqual(self.leftovers(), [])


class TestTheUpdateSaysWhatHappened(Base):
    """When the update to the nightly channel failed, a second `yt-dlp -U` ran, and if that worked the log said "update
    check complete (stable)". The program only installs nightly builds, whose -U stays on nightly (yt-dlp --help):
    it was the same update again, under a wrong name, and its first failure was never shown."""

    def test_a_failed_update_is_tried_once_and_reported(self):
        write_fake_ytdlp("""\
            echo "$@" >> "$(dirname "$0")/calls.log"
            case " $* " in *" nightly "*) echo "ERROR: Unable to check for updates: HTTP Error 403" >&2; exit 1 ;; esac
            exit 0""")
        with self.assertLogs(self.log, "INFO") as logs:
            EnvManager(self.log).update_yt_dlp()
        self.assertEqual(len(read_calls(self.base)), 1)
        self.assertEqual([line for line in logs.output if "stable" in line], [])
        self.assertTrue(any("update failed" in line and "HTTP Error 403" in line for line in logs.output), logs.output)


class TestStopWhileTheToolsAreFetched(Base):
    """The first batch fetches yt-dlp and ffmpeg (about 200 MB). Stop did nothing meanwhile: the download ran to its end,
    ffmpeg was fetched after it, and the log then said "yt-dlp download failed" although yt-dlp had been installed
    (measured: Stop at 1 s of an 8 s download took effect after 7 s). Stopped while the new program was tried, it was
    left installed without that try, which on Alpine and NixOS means without the script that lets it start at all."""
    PROGRAM = b"#!/bin/sh\necho 1.0\n" + b"#" * 4096 + b"\n"

    def setUp(self):
        super().setUp()
        ProcessManager.clear_cancel()
        self.addCleanup(ProcessManager.clear_cancel)

    def serve(self, program: bytes, seconds: float = 0.0) -> str:
        """yt-dlp_linux and its SHA2-256SUMS on a local server; the program takes *seconds* to arrive."""
        listing = f"{hashlib.sha256(program).hexdigest()}  yt-dlp_linux\n".encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = {"/rel/yt-dlp_linux": program, "/rel/SHA2-256SUMS": listing}.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                step = max(1, len(body) // 50)
                try:
                    for i in range(0, len(body), step):
                        self.wfile.write(body[i:i + step])
                        self.wfile.flush()
                        time.sleep(seconds / 50 if body is program else 0)
                except OSError:
                    pass                                    # the client went away

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/rel/yt-dlp_linux"

    def quiet_server(self, half_way: bool) -> str:
        """The address of a server that stops answering: as soon as it has the request, or (*half_way*) after the first
        bytes of the file. A dead Wi-Fi or a firewall that drops packets does that; only a timeout ends the wait."""
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if half_way:
                    self.send_response(200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                    self.wfile.write(b"x" * 4096)
                    self.wfile.flush()
                release.wait(30)

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def installed(self):
        """What the attempt left of yt-dlp in the project folder (program, launcher script, temp file)."""
        return sorted(n for n in os.listdir(self.base) if n.startswith("yt-dlp"))

    def test_stop_ends_the_first_batch_at_once(self):
        Config.YT_DLP_URL = self.serve(self.PROGRAM, seconds=10)
        urls = ["https://x.com/a/status/1", "https://x.com/b/status/2"]
        pending, done = [], threading.Event()
        thread = DownloadThread(urls, lambda p: (pending.extend(p), done.set()))
        self.addCleanup(thread.join, 15)
        with self.assertLogs("XDownloader", "DEBUG") as logs:
            thread.start()
            time.sleep(1)
            stopped = time.time()
            ProcessManager.cancel()                                 # the Stop button
            self.assertTrue(done.wait(5), "Stop was not honoured")
        self.assertLess(time.time() - stopped, 3)
        self.assertEqual(pending, urls)                             # the URLs stay in the list
        self.assertEqual(self.installed(), [])                      # nothing installed, nothing half written
        self.assertEqual([r.getMessage() for r in logs.records if r.levelno >= logging.ERROR], [])

    def test_stop_while_the_new_program_is_tried_installs_nothing(self):
        trying = os.path.join(self.base, "being tried")
        program = (f'#!/bin/sh\n[ "$1" = --version ] && echo > "{trying}" && exec sleep 30\n'.encode()
                   + b"#" * 4096 + b"\n")
        Config.YT_DLP_URL = self.serve(program)
        outcome = {}

        def work():
            try:
                outcome["r"] = EnvManager(self.log)._download_yt_dlp()
            except ShutdownRequested as e:
                outcome["r"] = type(e).__name__
        thread = threading.Thread(target=work)
        thread.start()
        deadline = time.time() + 15
        while not os.path.exists(trying) and time.time() < deadline:
            time.sleep(0.02)
        ProcessManager.cancel()
        thread.join(15)
        self.assertEqual(outcome, {"r": "CancelRequested"})         # a stop, not a failed download
        self.assertEqual(self.installed(), [])

    def test_stop_while_the_connection_is_quiet_is_a_stop(self):
        # Stop cannot reach a request that waits for bytes: only its timeout ends it. That timeout was logged as
        # "yt-dlp download failed ... Please download manually", and the batch then began to fetch ffmpeg although Stop
        # had been pressed (measured with a silent server: Stop at 1 s ended the batch after two timeouts, as a failure).
        for case, half_way in (("no answer at all", False), ("quiet half way through", True)):
            with self.subTest(case):
                base = self.quiet_server(half_way)
                Config.YT_DLP_URL, Config.FFMPEG_URL = f"{base}/yt-dlp_linux", f"{base}/ffmpeg.tar.xz"
                Config.HTTP_TIMEOUT = 2
                ProcessManager.clear_cancel()
                outcome = {}

                def work():
                    try:
                        outcome["r"] = EnvManager(self.log).check_all()
                    except ShutdownRequested as e:
                        outcome["r"] = type(e).__name__
                with self.assertLogs(self.log, "INFO") as logs:
                    thread = threading.Thread(target=work)
                    thread.start()
                    time.sleep(0.5)
                    ProcessManager.cancel()                         # the Stop button
                    thread.join(15)
                self.assertEqual(outcome, {"r": "CancelRequested"})     # a stop, not a failed download
                self.assertEqual([line for line in logs.output if line.startswith(("WARNING", "ERROR"))], [])
                self.assertEqual([line for line in logs.output if "ffmpeg" in line], [])  # the next one is not begun


if __name__ == "__main__":
    unittest.main()
