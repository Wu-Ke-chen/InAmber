"""InAmber installed with pip (pyproject.toml): no project folder around it, so its files go to the user's folders, an
ffmpeg / deno on PATH comes first while yt-dlp is its own (the one on PATH only serves when that cannot be fetched), and a
failed download says where to put the program by hand."""
import json
import logging
import os
import stat
import time
import unittest
from unittest import mock

from common import Base, Config, EnvManager, ProcessManager, force_close_app, point_config_to, reset_shutdown
from inamber import config

HAS_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def installed_layout(root):
    """Config as a pip install sets it up, with *root* in place of the home folder. None of its folders exists yet."""
    point_config_to(os.path.join(root, ".local", "share", "inamber"))
    Config.INSTALLED = True
    Config.CONFIG_PATH = os.path.join(root, ".config", "inamber")
    Config.SETTINGS_FILE = os.path.join(Config.CONFIG_PATH, "settings.json")
    Config.DEFAULT_DOWNLOAD_DIR = Config.DOWNLOAD_DIR = os.path.join(root, "Downloads")


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class TestWhereTheFilesGo(Base):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home)
        environ = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        patcher = mock.patch.dict(os.environ, {**environ, "HOME": self.home}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_project_folder_keeps_everything_in_itself(self):
        open(os.path.join(self.base, "start.sh"), "w").close()
        self.assertEqual(config.program_folders(self.base), (False, self.base, self.base, self.base))

    def test_installed_it_uses_the_folders_of_the_user(self):
        # site-packages: no start.sh next to inamber/
        self.assertEqual(config.program_folders(self.base), (
            True, os.path.join(self.home, ".local", "share", "inamber"), os.path.join(self.home, ".config", "inamber"),
            os.path.join(self.home, "Downloads")))

    def test_the_xdg_variables_are_followed(self):
        os.environ.update(XDG_DATA_HOME="/data", XDG_CONFIG_HOME="/conf")
        self.assertEqual(config.program_folders(self.base)[1:3], ("/data/inamber", "/conf/inamber"))
        os.environ.update(XDG_DATA_HOME="relative", XDG_CONFIG_HOME="")         # the spec ignores these
        self.assertEqual(config.program_folders(self.base)[1:3], (
            os.path.join(self.home, ".local", "share", "inamber"), os.path.join(self.home, ".config", "inamber")))

    def test_the_downloads_folder_is_the_one_the_desktop_names(self):
        conf = os.path.join(self.home, ".config")
        os.makedirs(conf)
        downloads = os.path.join(self.home, "Downloads")
        cases = {
            'XDG_DOWNLOAD_DIR="$HOME/下載"\n': os.path.join(self.home, "下載"),       # a desktop in Chinese
            'XDG_DOWNLOAD_DIR="/mnt/videos"\n': "/mnt/videos",
            'XDG_DOWNLOAD_DIR="$HOME/"\n': downloads,                                # the desktop has none
            "XDG_DOWNLOAD_DIR=$HOME/x\n": downloads,                                  # no quotes: not valid
            '# XDG_DOWNLOAD_DIR="/mnt/old"\nXDG_MUSIC_DIR="$HOME/Music"\n': downloads,
            b'XDG_DOWNLOAD_DIR="$HOME/\xff"\n': downloads,                            # not UTF-8
        }
        for text, expected in cases.items():
            with self.subTest(text):
                with open(os.path.join(conf, "user-dirs.dirs"), "wb") as f:
                    f.write(text if isinstance(text, bytes) else text.encode())
                self.assertEqual(config.downloads_folder(conf), expected)


class TestInstalled(Base):
    def setUp(self):
        super().setUp()
        installed_layout(self.base)
        self.bin = os.path.join(self.base, "bin")
        os.makedirs(self.bin)

    def on_path(self, *names):
        """shutil.which() as if *names* were the only programs on PATH, in self.bin."""
        found = {name: os.path.join(self.bin, name) for name in names}
        return mock.patch("inamber.config.shutil.which", side_effect=found.get)

    def write_program(self, name, script):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)
        return path

    def install_own_yt_dlp(self):
        """The program's own yt-dlp in BASE_PATH (past the 1 KiB check of a real one); -U succeeds."""
        os.makedirs(Config.BASE_PATH, exist_ok=True)
        with open(Config.YT_DLP_EXE, "w") as f:
            f.write("#!/bin/sh\necho 2026.12.15\n# " + "x" * 2048 + "\n")
        os.chmod(Config.YT_DLP_EXE, 0o755)

    def test_an_ffmpeg_or_deno_on_path_comes_first_but_yt_dlp_is_our_own(self):
        # A distribution's yt-dlp is often too old for X and YouTube; ours is fetched and kept up to date.
        with self.on_path("yt-dlp", "ffmpeg"):
            Config.find_programs()
        self.assertEqual(Config.FFMPEG_EXE, os.path.join(self.bin, "ffmpeg"))
        self.assertFalse(Config.is_own(Config.FFMPEG_EXE))
        self.assertEqual(Config.YT_DLP_EXE, os.path.join(Config.BASE_PATH, "yt-dlp"))
        self.assertEqual(Config.DENO_EXE, os.path.join(Config.BASE_PATH, "deno"))     # none on PATH: our own

    def test_our_own_yt_dlp_comes_first_even_with_one_on_path(self):
        self.install_own_yt_dlp()
        for name in ("yt-dlp", "ffmpeg"):
            self.write_program(name, "echo 2024.04.09")
        with self.on_path("yt-dlp", "ffmpeg"), self.assertLogs(self.log, "INFO") as logs:
            self.assertTrue(EnvManager(self.log).check_all())
        self.assertEqual(Config.YT_DLP_EXE, os.path.join(Config.BASE_PATH, "yt-dlp"))
        self.assertNotIn("Missing or corrupted yt-dlp", "\n".join(logs.output))

    def test_the_one_on_path_serves_only_when_ours_cannot_be_fetched(self):
        on_path = self.write_program("yt-dlp", "echo 2024.04.09")
        self.write_program("ffmpeg", "exit 0")
        with self.on_path("yt-dlp", "ffmpeg"), self.assertLogs(self.log, "INFO") as logs:
            self.assertTrue(EnvManager(self.log).check_all())     # ours cannot be fetched (an unreachable address)
            self.assertEqual(Config.YT_DLP_EXE, on_path)
            self.assertTrue(EnvManager(self.log).check_all())     # the next batch tries to fetch ours again first
        text = "\n".join(logs.output)
        self.assertIn(f"Using the yt-dlp on PATH: {on_path} (version 2024.04.09). InAmber does not update it", text)
        self.assertEqual(text.count("Missing or corrupted yt-dlp detected"), 2)

    def test_a_fetched_yt_dlp_says_which_it_is_and_its_version(self):
        os.makedirs(Config.BASE_PATH)
        self.write_program("ffmpeg", "exit 0")

        def fetch(url, dest, checksums=None):       # what the nightly build would be, past the 1 KiB check
            with open(dest, "w") as f:
                f.write("#!/bin/sh\necho 2026.12.15\n# " + "x" * 2048 + "\n")

        with self.on_path("ffmpeg"), mock.patch.object(EnvManager, "_fetch", side_effect=fetch), \
                self.assertLogs(self.log, "INFO") as logs:
            self.assertTrue(EnvManager(self.log).check_all())
        own = os.path.join(Config.BASE_PATH, "yt-dlp")
        self.assertEqual(Config.YT_DLP_EXE, own)
        self.assertIn(f"Using InAmber's own yt-dlp: {own} (version 2026.12.15)", "\n".join(logs.output))

    def test_the_start_says_which_yt_dlp_and_its_version_when_installed(self):
        self.install_own_yt_dlp()
        for installed in (True, False):                 # False: started by start.sh, which logs what it did before
            with self.subTest(installed=installed):
                Config.INSTALLED = installed
                with self.assertLogs(self.log, "INFO") as logs:
                    EnvManager(self.log).update_yt_dlp()
                text = "\n".join(logs.output)
                self.assertIn("✅ yt-dlp update check complete", text)
                self.assertEqual(f"Using InAmber's own yt-dlp: {Config.YT_DLP_EXE} (version 2026.12.15)" in text,
                                 installed)

    def test_a_project_folder_uses_its_own_whatever_is_on_path(self):
        Config.INSTALLED = False
        with self.on_path("yt-dlp", "ffmpeg", "deno"):
            Config.find_programs()
        self.assertEqual([Config.YT_DLP_EXE, Config.FFMPEG_EXE, Config.DENO_EXE],
                         [os.path.join(Config.BASE_PATH, name) for name in ("yt-dlp", "ffmpeg", "deno")])

    def test_a_yt_dlp_on_path_is_not_updated(self):
        # A package manager's copy refuses -U, and -U would move a copy of the user's own to the nightly builds.
        Config.YT_DLP_EXE = self.write_program("yt-dlp", f'echo "$*" >> {self.base}/calls.log\necho 2024.04.09')
        with self.assertLogs(self.log, "INFO") as logs:
            EnvManager(self.log).update_yt_dlp()
        self.assertEqual(self.calls(), ["--ignore-config --version"])
        self.assertIn(f"Using the yt-dlp on PATH: {Config.YT_DLP_EXE} (version 2024.04.09)", "\n".join(logs.output))

    def test_a_failed_download_says_where_the_program_goes(self):
        # Nothing on PATH, and the downloads fail (point_config_to: unreachable addresses).
        with self.on_path(), self.assertLogs(self.log, "INFO") as logs:
            self.assertFalse(EnvManager(self.log).check_all())
        text = "\n".join(logs.output)
        own = os.path.join(Config.BASE_PATH, "yt-dlp")
        self.assertIn(f"Save {Config.YT_DLP_URL} as {own} and make it executable (chmod +x), or install yt-dlp", text)
        self.assertIn(f"or save an ffmpeg program as {os.path.join(Config.BASE_PATH, 'ffmpeg')}.", text)
        self.assertNotIn("Please download manually", text)

    def test_a_failed_deno_download_says_where_deno_goes(self):
        for name in ("yt-dlp", "ffmpeg"):           # both on PATH (scripts of a few lines): only Deno is fetched
            self.write_program(name, "exit 0")
        with self.on_path("yt-dlp", "ffmpeg"), self.assertLogs(self.log, "INFO") as logs:
            self.assertTrue(EnvManager(self.log).check_all(js_runtime=True))
        self.assertIn(f"or unpack the deno program from {Config.DENO_URL} and save it as "
                      f"{os.path.join(Config.BASE_PATH, 'deno')}.", "\n".join(logs.output))

    def test_a_program_installed_after_the_hint_counts_at_the_next_batch(self):
        with self.on_path():
            self.assertFalse(EnvManager(self.log).check_all())
        for name in ("yt-dlp", "ffmpeg"):
            self.write_program(name, "exit 0")
        with self.on_path("yt-dlp", "ffmpeg"):
            self.assertTrue(EnvManager(self.log).check_all())

    def test_settings_go_to_their_own_folder_for_the_owner_only(self):
        Config.LANGUAGE = "zh_TW"
        self.assertTrue(Config.save_settings())
        self.assertEqual(mode_of(Config.CONFIG_PATH), 0o700)
        with open(Config.SETTINGS_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["download_dir"], "")              # the default: the Downloads folder
        Config.LANGUAGE, Config.DOWNLOAD_DIR = "en", self.base
        Config.load_settings()
        self.assertEqual((Config.LANGUAGE, Config.DOWNLOAD_DIR), ("zh_TW", Config.DEFAULT_DOWNLOAD_DIR))

    def test_a_relative_download_folder_is_in_the_home_folder(self):
        # BASE_PATH is a hidden folder: "Videos" there would be hard to find.
        self.assertEqual(Config.resolve_path("Videos"), os.path.join(os.path.expanduser("~"), "Videos"))
        self.assertEqual(Config.resolve_path(" "), Config.DEFAULT_DOWNLOAD_DIR)

    def test_the_base_folder_is_made_for_its_owner_only(self):
        Config.make_base_folder()                   # cookies.txt goes in there
        self.assertEqual(mode_of(Config.BASE_PATH), 0o700)


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheWindowInstalled(Base):
    app = None

    def tearDown(self):
        if self.app is not None:
            force_close_app(self.app)
        reset_shutdown()

    def start_app(self):
        from inamber import gui
        installed_layout(self.base)
        logger = logging.getLogger("inamber")       # an earlier App's log handler still writes into its own folder
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        self.app = gui.App()
        return self.app

    def test_the_start_also_ends_our_orphans_of_the_yt_dlp_on_path(self):
        # A batch of the run before may have fallen back to the yt-dlp on PATH, which other programs may run too.
        on_path = os.path.join(self.base, "bin", "yt-dlp")
        with mock.patch.object(ProcessManager, "kill_orphans", return_value=0) as sweep, \
                mock.patch("inamber.config.shutil.which", side_effect={"yt-dlp": on_path}.get):
            self.start_app()
        own = Config.YT_DLP_EXE
        self.assertEqual(sweep.call_args_list, [mock.call(own, own + ".bin"), mock.call(on_path, by_tmpdir=True)])

    def test_it_starts_with_its_files_in_the_folders_of_the_user(self):
        app = self.start_app()
        deadline = time.time() + 5
        while "Download folder" not in app._log_box.get("1.0", "end") and time.time() < deadline:
            app.update()
            time.sleep(0.02)
        self.assertEqual(mode_of(Config.BASE_PATH), 0o700)
        self.assertTrue(os.path.isfile(os.path.join(Config.BASE_PATH, "download.log")))
        self.assertTrue(os.path.isfile(os.path.join(Config.BASE_PATH, "downloader.lock")))
        self.assertIn(f"Download folder: {Config.DEFAULT_DOWNLOAD_DIR}", app._log_box.get("1.0", "end"))


if __name__ == "__main__":
    unittest.main()
