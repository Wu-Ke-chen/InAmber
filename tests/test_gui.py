"""
GUI integration tests: drive the real CustomTkinter App (needs a display).

Run from the project root:
    .runtime/$(uname -m)/bin/python -m unittest discover -s tests -v
Skipped automatically when no DISPLAY / WAYLAND_DISPLAY is available.
"""

import errno
import glob
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tkinter as tk
import unittest
import uuid
from typing import ClassVar
from unittest import mock

from common import (
    BY_HOST,
    PROJECT,
    SANDBOX,
    Base,
    Config,
    LockManager,
    ProcessManager,
    atomic_write_lines,
    close_app,
    force_close_app,
    install_fake_tools,
    point_config_to,
    process_alive,
    read_calls,
    read_lines,
    reset_shutdown,
    sites,
    write_fake_ytdlp,
)

from inamber import downloader
from inamber.downloader import Progress
from inamber.translations import t

HAS_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
if HAS_DISPLAY:
    from inamber import gui


def new_base():
    """Fresh isolated project directory with fake yt-dlp/ffmpeg and a clean app logger."""
    base = tempfile.mkdtemp(prefix="gui_", dir=SANDBOX)
    point_config_to(base)
    install_fake_tools()
    Config.RETRY_DELAY = 0
    lg = logging.getLogger("inamber")
    for h in list(lg.handlers):
        lg.removeHandler(h)
        h.close()
    reset_shutdown()
    return base


def pump(app, cond=lambda: False, timeout=5.0):
    """Runs the Tk event loop until cond() is true or the timeout expires."""
    end = time.time() + timeout
    while time.time() < end:
        app.update()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def no_dialog_show(self):
    """Replacement for CustomMessageBox.show(): answers 'Yes' without blocking."""
    self.destroy()
    return True


TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


# A real App in a sandbox (argv: base dir, tests dir, mode) that starts one download whose fake yt-dlp sleeps.
GUI_CHILD = textwrap.dedent("""\
    import os, signal, sys
    sys.path.insert(0, sys.argv[2])
    from common import Config, install_fake_tools, point_config_to
    base, mode = sys.argv[1], sys.argv[3]
    note = "# for later\\n" if mode == "note" else ""
    signal.signal(signal.SIGHUP, signal.SIG_DFL)         # inherited as ignored where the tests run under nohup
    if mode == "ignore-sigint":
        signal.signal(signal.SIGINT, signal.SIG_IGN)     # like a background job started by a script
    point_config_to(base)
    install_fake_tools()
    with open(Config.YT_DLP_EXE, "w") as f:
        f.write("#!/usr/bin/env bash\\n"
                "case \\" $* \\" in *\\" -U \\"*) exit 0 ;; esac\\n"
                "echo $$ > " + base + "/ytdlp.pid\\n"
                "exec sleep 60\\n# pad " + "x" * 2048 + "\\n")
    os.chmod(Config.YT_DLP_EXE, 0o755)
    from inamber import gui
    app = gui.App()
    print("SIGINT:", "ignored" if signal.getsignal(signal.SIGINT) is signal.SIG_IGN else "handled", flush=True)
    def start():
        if app._updating:
            app.after(50, start)
            return
        app._listbox.insert("1.0", "https://x.com/u/status/1\\n" + note)
        if mode == "hangup-idle":
            os.kill(os.getpid(), signal.SIGHUP)          # the terminal is closed right after pasting
        else:
            app._on_start_download()
    app.after(50, start)
    app.mainloop()
""")


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestGui(unittest.TestCase):
    app = None

    def tearDown(self):
        # make sure a failed test does not leave a window / lock behind
        if self.app is not None:
            force_close_app(self.app)
            self.app = None
        reset_shutdown()

    def check(self, cond, msg):
        with self.subTest(msg):
            self.assertTrue(cond, msg)

    def listbox_text(self):
        return self.app._listbox.get("1.0", "end-1c")

    # ------------------------------------------------------------------
    def test_startup_ui_and_download_run(self):
        base = new_base()
        atomic_write_lines(Config.PROCESSING_FILE, ["https://x.com/a/status/1", "https://x.com/b/status/2"])
        atomic_write_lines(Config.LIST_FILE, ["https://x.com/b/status/2", "https://x.com/c/status/3"])

        self.app = app = gui.App()
        self.check(
            pump(app, lambda: app._start_btn.cget("state") == "normal", 10),
            "startup update finishes and re-enables the Download button",
        )
        self.check(app._start_btn.cget("text") == "Download", "button label restored after update")
        self.check(
            self.listbox_text().split()
            == ["https://x.com/a/status/1", "https://x.com/b/status/2", "https://x.com/c/status/3"],
            "crash-resume queue merged with download_queue.txt (deduplicated)",
        )
        self.check(not os.path.exists(Config.PROCESSING_FILE), ".processing.list handed over (no stale resurrection)")
        self.check(
            read_lines(Config.LIST_FILE) == self.listbox_text().split(), "download_queue.txt persisted with merged list"
        )
        self.check("3 valid" in app._count_label.cget("text"), "count label shows 3")
        self.check(not LockManager(logging.getLogger("t")).acquire(), "lock held by running App")

        # context-menu paste: consecutive pastes stay on separate lines
        app._on_clear_list()
        app.clipboard_clear()
        app.clipboard_append("https://x.com/p/status/10")
        app._on_context_paste()
        app._on_context_paste()  # duplicate -> counted once
        app.clipboard_clear()
        app.clipboard_append("https://x.com/q/status/11")
        app._on_context_paste()
        pump(app, timeout=0.2)
        lines = [ln for ln in self.listbox_text().splitlines() if ln.strip()]
        self.check(
            lines == ["https://x.com/p/status/10", "https://x.com/p/status/10", "https://x.com/q/status/11"],
            f"pasted URLs on separate lines: {lines}",
        )
        self.check("2 valid" in app._count_label.cget("text"), "duplicates counted once")

        # log records emitted from a worker thread arrive through the main-loop queue
        threading.Thread(target=lambda: logging.getLogger("inamber").warning("from-worker-thread")).start()
        self.check(
            pump(app, lambda: "from-worker-thread" in app._log_box.get("1.0", "end"), 3),
            "worker-thread log shown in log box",
        )

        # expanded log window mirrors new records and detaches cleanly on close
        app._on_expand_log()
        pump(app, timeout=0.3)
        win = app._log_window
        self.check(win is not None and win.winfo_exists(), "expanded log window opened")
        logging.getLogger("inamber").info("mirrored-line")
        expanded = app._gui_handler.textboxes[-1]
        self.check(pump(app, lambda: "mirrored-line" in expanded.get("1.0", "end"), 3), "expanded window receives logs")
        app.tk.call(win.protocol("WM_DELETE_WINDOW"))
        pump(app, timeout=0.3)
        self.check(
            len(app._gui_handler.textboxes) == 1 and app._log_window is None, "expanded window detached on close"
        )

        # settings button and dialog test
        self.check(app._settings_btn.cget("text") == "Settings", "settings button exists and labeled Settings")
        app._on_settings()
        pump(app, timeout=0.3)
        dlg = app._settings_window
        self.check(dlg is not None and dlg.winfo_exists(), "settings dialog opened")
        test_dir = os.path.join(base, "new_downloads")
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, test_dir)
        dlg._on_save()
        pump(app, timeout=0.3)
        self.check(Config.DOWNLOAD_DIR == os.path.abspath(test_dir), "Config.DOWNLOAD_DIR updated via settings dialog")
        self.check(os.path.isdir(test_dir), "new download directory created")
        self.check(os.path.exists(Config.SETTINGS_FILE), "settings.json persisted")

        # Browse opens Tk's folder chooser over the settings window, at the current folder, and respects cancelling
        browsed_dir = os.path.join(base, "browsed_downloads")
        with mock.patch("inamber.gui.filedialog.askdirectory", return_value=browsed_dir) as m_ask:
            dlg._on_browse()
            self.check(
                m_ask.call_args.kwargs["parent"] is dlg
                and m_ask.call_args.kwargs["initialdir"] == os.path.abspath(test_dir),
                "browse opens the chooser over the settings window, at the current folder",
            )
            self.check(Config.DOWNLOAD_DIR == os.path.abspath(browsed_dir), "browsed directory applied")

            for cancelled in ("", ()):  # what Tk returns, depending on how it was closed
                m_ask.return_value = cancelled
                dlg._on_browse()
                self.check(
                    Config.DOWNLOAD_DIR == os.path.abspath(browsed_dir),
                    f"cancelled browse ({cancelled!r}) keeps existing path",
                )

        # test reset to default in settings dialog
        app._on_settings()
        pump(app, timeout=0.3)
        dlg = app._settings_window
        dlg._on_reset()
        self.check(dlg._dir_entry.get() == Config.BASE_PATH, "reset button sets path back to default")
        dlg.destroy()

        # full download run: one success, one non-retryable failure
        app._on_clear_list()
        app._listbox.insert("end", "https://x.com/ok/status/20\nhttps://x.com/gone/status/21\n")
        app._refresh_count()
        app._on_start_download()
        self.check(app._listbox.cget("state") == "disabled", "list disabled during download")
        self.check(app._settings_btn.cget("state") == "disabled", "settings disabled during download")
        self.check(pump(app, lambda: not app._is_downloading, 20), "download finished")
        self.check(app._listbox.cget("state") == "normal", "list re-enabled after download")
        self.check(self.listbox_text().strip() == "", "list cleared after successful batch")
        self.check(read_lines(Config.FAILED_FILE) == ["https://x.com/gone/status/21"], "failed URL recorded")
        self.check("Task complete" in app._log_box.get("1.0", "end"), "completion logged in GUI")

        # modal dialog: grab works (no "grab failed") and the result is returned
        def close_box():
            for w in app.winfo_children():
                if isinstance(w, gui.CustomMessageBox):
                    w._on_yes()

        app.after(400, close_box)
        res = gui.CustomMessageBox(app, "T", "msg", yes_no=True).show()
        self.check(res is True, "CustomMessageBox shows and returns result (no grab error)")

        # normal close saves the list and releases the lock
        app._listbox.insert("end", "https://x.com/keep/status/30\n")
        app._on_closing()
        self.check(read_lines(Config.LIST_FILE) == ["https://x.com/keep/status/30"], "list saved on close")
        holder = LockManager(logging.getLogger("t"))
        self.check(holder.acquire(), "lock released on close")
        holder.release()
        with self.assertRaises(tk.TclError, msg="window destroyed on close"):
            app.winfo_exists()

    # ------------------------------------------------------------------
    def test_force_close_mid_download(self):
        base = new_base()
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)
        app._listbox.insert("end", "https://x.com/slow/status/40\nhttps://x.com/z/status/41\n")
        app._on_start_download()
        self.assertTrue(
            pump(app, lambda: any("slow/status/40" in c for c in read_calls(base)), 10), "slow download did not start"
        )

        orig_show = gui.CustomMessageBox.show
        gui.CustomMessageBox.show = no_dialog_show  # auto-confirm the "really exit?" dialog
        try:
            t0 = time.time()
            app._on_closing()
        finally:
            gui.CustomMessageBox.show = orig_show
        self.check(time.time() - t0 < 3, "force close is immediate")
        time.sleep(0.5)
        self.check(
            read_lines(Config.PROCESSING_FILE) == ["https://x.com/slow/status/40", "https://x.com/z/status/41"],
            "resume queue kept after forced close",
        )
        self.check(not os.path.exists(Config.FAILED_FILE), "interrupted URL not marked failed")
        n_calls = len(read_calls(base))
        self.check(n_calls == 2, f"no yt-dlp spawned after close (calls={n_calls}: update + 1 download)")

    # ------------------------------------------------------------------
    def test_closing_mid_download_waits_until_the_leftovers_are_gone(self):
        # The download thread dies with the program, and what a segmented download leaves behind resumes into a broken
        # video: closing waits until that is deleted.
        base = new_base()
        write_fake_ytdlp("""\
            case " $* " in *" -U "*) exit 0 ;; esac
            cd "$(dirname "$0")"
            printf '[hlsnative] Total fragments: 60\\n[download] Destination: %s/v.mp4\\n' "$PWD"
            touch v.mp4.ytdl v.mp4.part
            exec sleep 30
            """)
        part = os.path.join(base, "v.mp4.part")
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)
        app._listbox.insert("end", "https://x.com/u/status/40\n")
        app._on_start_download()
        self.assertTrue(pump(app, lambda: os.path.exists(part), 10), "the download did not start")
        delete = downloader._remove_segmented_leftovers

        def slow_delete(*args):
            time.sleep(1)  # the window is gone long before that
            delete(*args)

        with (
            mock.patch.object(downloader, "_remove_segmented_leftovers", slow_delete),
            mock.patch.object(gui.CustomMessageBox, "show", no_dialog_show),
        ):
            app._on_closing()
        self.assertFalse(os.path.exists(part))

    # ------------------------------------------------------------------
    def test_second_instance_refused(self):
        new_base()
        holder = LockManager(logging.getLogger("t"))
        self.assertTrue(holder.acquire())
        orig_show = gui.CustomMessageBox.show
        gui.CustomMessageBox.show = no_dialog_show
        try:
            with self.assertRaises(SystemExit) as cm:
                gui.App()
            self.assertEqual(cm.exception.code, 1)
        finally:
            gui.CustomMessageBox.show = orig_show
            holder.release()

    def test_log_handler_limits_history(self):
        new_base()
        self.app = app = gui.App()
        handler = app._gui_handler
        for i in range(handler.MAX_LINES + 300):
            logging.getLogger("inamber").info("line-%d", i)
        pump(app, lambda: f"line-{handler.MAX_LINES + 299}" in app._log_box.get("1.0", "end"), 10)
        n_lines = int(float(app._log_box.index("end-1c")))
        self.check(n_lines <= handler.MAX_LINES, f"log box capped ({n_lines} lines)")
        self.check(len(handler._history) <= handler.MAX_LINES, f"kept records capped ({len(handler._history)})")
        self.check(
            f"line-{handler.MAX_LINES + 299}" in app._log_box.get("1.0", "end"), "newest line kept after trimming"
        )
        handler._write_items(app._log_box, [("x", "INFO")] * (handler.MAX_LINES + 1), replace=True)
        n_lines = int(float(app._log_box.index("end-1c")))
        self.check(n_lines == handler.KEEP_LINES, f"trimmed to KEEP_LINES lines ({n_lines})")

    def test_a_log_record_that_cannot_be_formatted_does_not_stop_the_window(self):
        class Unprintable:
            def __str__(self):
                raise RuntimeError("broken __str__")

        new_base()
        self.app = app = gui.App()
        logger = logging.getLogger("inamber")
        bad = (
            ("an argument that cannot be printed", "bad: %s", (Unprintable(),)),
            ("fewer arguments than the message needs", "bad: %s %s", ("one",)),
        )
        with mock.patch.object(logging.Handler, "handleError") as reported:  # logging's own report of such a record
            for n, (case, message, args) in enumerate(bad):
                logger.info(message, *args)
                marker = f"still-working-{n}"
                logger.info(marker)
                self.check(
                    pump(app, lambda marker=marker: marker in app._log_box.get("1.0", "end")),
                    f"the lines after {case} are still shown",
                )
        self.check(reported.called, "the records were reported the way logging reports them")

    def test_language_switch_and_persistence_across_restart(self):
        base = new_base()
        self.app = app = gui.App()
        self.check(pump(app, lambda: app._start_btn.cget("state") == "normal", 10), "startup update finishes")

        # 1. Default UI is English
        self.check(Config.LANGUAGE == "en", "default language is en")
        self.check(app._start_btn.cget("text") == "Download", "default start button in English")
        self.check(app._settings_btn.cget("text") == "Settings", "default settings button in English")
        self.check("InAmber GUI started." in app._log_box.get("1.0", "end"), "default startup log in English")

        # 2. Open Settings, adjust directory, retries, format, and switch language to Chinese
        app._on_settings()
        pump(app, timeout=0.3)
        dlg = app._settings_window
        self.check(dlg._lang_opt.get() == "English", "language selector initially shows English")

        custom_dir = os.path.join(base, "persistent_dl")
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, custom_dir)
        # Switch language to Chinese (also commits pending directory)
        dlg._on_language_change("繁體中文")
        pump(app, timeout=0.3)

        self.check(Config.LANGUAGE == "zh_TW", "Config.LANGUAGE updated to zh_TW")
        self.check(Config.DOWNLOAD_DIR == os.path.abspath(custom_dir), "pending directory committed on language change")
        self.check(dlg.title() == "設定", "settings dialog title in Chinese")
        self.check(dlg._nav_buttons["General"].cget("text") == "一般", "sidebar General tab in Chinese")
        self.check(dlg._nav_buttons["Advanced"].cget("text") == "進階", "sidebar Advanced tab in Chinese")
        self.check(dlg._nav_buttons["About"].cget("text") == "關於", "sidebar About tab in Chinese")
        self.check(app._start_btn.cget("text") == "開始下載", "main start button updated to Chinese")
        self.check(app._settings_btn.cget("text") == "設定", "main settings button updated to Chinese")
        self.check(app._clear_btn.cget("text") == "清空清單", "main clear button updated to Chinese")
        self.check("下載佇列" in app._count_label.cget("text"), "queue count label in Chinese")

        # 3. Execution log re-rendered existing logs & shows new logs in Chinese
        log_text = app._log_box.get("1.0", "end")
        self.check("InAmber GUI 已啟動。" in log_text, "existing startup log translated to Chinese")
        self.check("介面語言已設定為：繁體中文" in log_text, "language change logged in Chinese")

        # Check About tab: verify subtitles are removed and row titles & badges are aligned
        dlg._show_tab("About")
        pump(app, timeout=0.2)
        card = [w for w in dlg._content_container.winfo_children() if isinstance(w, gui.ctk.CTkFrame)][-1]
        about_rows = [w for w in card.winfo_children() if isinstance(w, gui.ctk.CTkFrame) and w.cget("height") != 1]
        self.check(len(about_rows) == 4, "About tab has 4 rows")
        expected_about = [
            ("版本", gui.__version__),
            ("yt-dlp 引擎", "已就緒"),
            ("FFmpeg 轉檔器", "已就緒"),
            ("執行環境", "Linux"),
        ]
        for idx, (exp_title, exp_badge) in enumerate(expected_about):
            r = about_rows[idx]
            left_frame, badge_label = r.winfo_children()[0], r.winfo_children()[1]
            title_label = left_frame.winfo_children()[0]
            self.check(len(left_frame.winfo_children()) == 1, f"row {idx} has no subtitle label")
            self.check(title_label.cget("text") == exp_title, f"row {idx} title is {exp_title}")
            self.check(badge_label.cget("text") == exp_badge, f"row {idx} badge is {exp_badge}")
            self.check(
                title_label.winfo_rooty() == badge_label.winfo_rooty(), f"row {idx} title and badge vertically aligned"
            )

        # Also change Advanced settings and close Settings
        dlg._show_tab("Advanced")
        dlg._on_retry_change("5")
        dlg._on_format_change("mkv")
        dlg._on_close()
        pump(app, timeout=0.2)

        # Run a download in Chinese mode and check Chinese execution logs
        app._listbox.insert("end", "https://x.com/ok/status/88\n")
        app._refresh_count()
        app._on_start_download()
        self.check(pump(app, lambda: not app._is_downloading, 20), "download finished in Chinese mode")
        log_text_after = app._log_box.get("1.0", "end")
        self.check("開始執行下載任務" in log_text_after, "batch start logged in Chinese")
        self.check("下載成功" in log_text_after, "download success logged in Chinese")
        self.check("任務完成" in log_text_after, "task completion logged in Chinese")

        # 4. Close GUI, tamper with in-memory Config, and reopen GUI -> settings must persist
        app._on_closing()
        self.app = None
        reset_shutdown()

        Config.LANGUAGE = "en"
        Config.DOWNLOAD_DIR = base
        Config.MAX_RETRIES = 1
        Config.MERGE_FORMAT = "mp4"

        self.app = app2 = gui.App()
        self.check(
            pump(app2, lambda: app2._start_btn.cget("state") == "normal", 10), "reopened app startup update finishes"
        )
        self.check(Config.LANGUAGE == "zh_TW", "language setting persisted after restart")
        self.check(Config.DOWNLOAD_DIR == os.path.abspath(custom_dir), "download_dir persisted after restart")
        self.check(Config.MAX_RETRIES == 5, "max_retries persisted after restart")
        self.check(Config.MERGE_FORMAT == "mkv", "merge_format persisted after restart")
        self.check(app2._start_btn.cget("text") == "開始下載", "reopened app button remains in Chinese")
        self.check(
            "InAmber GUI 已啟動。" in app2._log_box.get("1.0", "end"), "reopened app execution log starts in Chinese"
        )
        app2._on_closing()
        self.app = None

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_list_file_that_cannot_be_read_is_reported_and_the_app_still_starts(self):
        new_base()
        atomic_write_lines(Config.LIST_FILE, ["https://x.com/a/status/1"])
        os.chmod(Config.LIST_FILE, 0)
        with self.assertLogs("inamber", "ERROR") as logs:
            self.app = gui.App()
        self.assertTrue(any("Failed to load initial list" in line for line in logs.output), logs.output)
        self.assertEqual(self.listbox_text(), "")
        # Closing wrote the empty box over the file: its URL was gone for good.
        self.app._on_closing(confirm=False)
        [kept] = glob.glob(Config.LIST_FILE + ".*.unreadable")
        os.chmod(kept, 0o600)
        self.assertEqual(read_lines(kept), ["https://x.com/a/status/1"])

    def test_the_fonts_stay_as_they_are_when_tk_cannot_list_them(self):
        # resolve_fonts() names the errors it takes: TclError (the display) and RuntimeError (no root window yet).
        for error in (tk.TclError("no display"), RuntimeError("no default root window")):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(gui.Theme, "family", "kept"),
                mock.patch("tkinter.font.families", side_effect=error),
            ):
                gui.Theme.resolve_fonts()
                self.assertEqual(gui.Theme.family, "kept")


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestOneLineLog(unittest.TestCase):
    """The log of the main window is one line high, beside the start button; a double click opens all of it."""

    def setUp(self):
        new_base()
        self.app = gui.App()
        self.addCleanup(reset_shutdown)
        self.addCleanup(force_close_app, self.app)
        self.assertTrue(pump(self.app, lambda: not self.app._updating, 10), "the startup update never finished")
        self.box = self.app._log_box
        self.text, self.rim = self.box._textbox, self.box._canvas

    def log(self, *messages):
        for message in messages:
            logging.getLogger("inamber").info(message)
        last = messages[-1]
        self.assertTrue(pump(self.app, lambda: last in self.box.get("1.0", "end")), f"{last!r} never shown")
        pump(self.app, timeout=0.1)

    def shown(self):
        """The lines of the log that can be seen, also in part."""
        first, last = (int(self.text.index(f"@0,{y}").split(".")[0]) for y in (0, self.text.winfo_height()))
        return [self.box.get(f"{n}.0", f"{n}.0 lineend") for n in range(first, last + 1)]

    def press(self, widget, times):
        for _ in range(times):
            widget.event_generate("<Button-1>", x=3, y=3)
            widget.event_generate("<ButtonRelease-1>", x=3, y=3)
        pump(self.app, timeout=0.2)

    def test_it_is_level_with_the_start_button(self):
        for language in Config.SUPPORTED_LANGUAGES:
            Config.LANGUAGE = language
            self.app.refresh_language()
            pump(self.app, timeout=0.1)
            button = self.app._start_btn
            self.assertEqual(
                (self.box.winfo_rooty(), self.box.winfo_height()),
                (button.winfo_rooty(), button.winfo_height()),
                language,
            )
            self.assertLess(self.box.winfo_rootx() + self.box.winfo_width(), button.winfo_rootx(), language)

    def test_it_shows_the_newest_record_and_nothing_else(self):
        self.log("first", "second")
        self.assertEqual(self.shown(), ["second"])
        self.log("what happened\n  a detail\n  another one")  # like a traceback: its first line says what happened
        self.assertEqual(self.shown(), ["what happened"])
        self.log("long " * 200)
        self.assertEqual(self.text.xview()[0], 0.0)  # from its start, not scrolled to its end
        self.log("after the long one")
        self.assertEqual(self.shown(), ["after the long one"])

    def test_the_line_is_in_the_middle(self):
        self.log("a line")
        _, y, _, height, _ = self.text.dlineinfo("end - 1 lines")
        above = self.text.winfo_y() + y
        self.assertLessEqual(abs(above - (self.box.winfo_height() - above - height)), 1)

    def test_the_wheel_moves_by_whole_lines(self):
        self.log("one", "two", "three")
        for button, expected in ((4, "two"), (4, "one"), (5, "two"), (5, "three"), (5, "three")):
            self.text.event_generate(f"<Button-{button}>", x=3, y=3)
            pump(self.app, timeout=0.05)
            self.assertEqual(self.shown(), [expected])

    def test_a_double_click_opens_all_of_it(self):
        self.log("one", "two")
        for widget in (self.text, self.rim):
            with self.subTest(widget=widget.winfo_class()):
                self.press(widget, 1)
                self.assertIsNone(self.app._log_window)  # one click is not enough
                pump(self.app, timeout=0.6)  # longer than Tk waits for the second one
                self.press(widget, 2)
                window = self.app._log_window
                self.assertTrue(gui._alive(window))
                self.assertIn("one\ntwo", self.app._gui_handler.textboxes[-1].get("1.0", "end"))
                self.assertFalse(self.text.tag_ranges("sel"))  # Tk's own double click selects a word
                pump(self.app, timeout=0.6)
                self.press(widget, 2)
                self.assertIs(self.app._log_window, window)  # still the same one
                self.app.tk.call(window.protocol("WM_DELETE_WINDOW"))
                pump(self.app, timeout=0.6)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestHeaderButtons(unittest.TestCase):
    """Clear List and Settings: one size, side by side at one height, ending where the queue box ends."""

    def setUp(self):
        new_base()
        self.app = gui.App()
        self.addCleanup(reset_shutdown)
        self.addCleanup(force_close_app, self.app)
        self.assertTrue(pump(self.app, lambda: not self.app._updating, 10), "the startup update never finished")

    def test_they_are_one_size_and_in_line(self):
        app, clear, settings, box = self.app, self.app._clear_btn, self.app._settings_btn, self.app._listbox
        for language in Config.SUPPORTED_LANGUAGES:
            for width in (880, 680, 1400):  # 680 is as narrow as the window gets
                with self.subTest(language=language, width=width):
                    Config.LANGUAGE = language
                    app.refresh_language()
                    app.geometry(f"{width}x700")
                    self.assertTrue(pump(app, lambda width=width: app.winfo_width() == width, 3))
                    pump(app, timeout=0.2)
                    size = lambda b: (b.winfo_width(), b.winfo_height())
                    right = lambda b: b.winfo_rootx() + b.winfo_width()
                    self.assertEqual(size(clear), size(settings))
                    self.assertEqual(clear.winfo_rooty(), settings.winfo_rooty())
                    self.assertEqual(settings.winfo_rootx() - right(clear), 8)
                    self.assertEqual(right(settings), right(box))
                    # Their lettering sits at one height, and both texts fit with room to spare.
                    self.assertEqual(clear._text_label.winfo_rooty(), settings._text_label.winfo_rooty())
                    for button in (clear, settings):
                        text = gui.font_info(button._text_label, "measure", button.cget("text"))
                        self.assertLessEqual(text + 16, button.winfo_width(), button.cget("text"))


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestColoursThatSaySomething(unittest.TestCase):
    """Red is for failures, amber for the button that can be pressed, the faint hint for an empty queue box."""

    def setUp(self):
        new_base()
        Config.MAX_RETRIES = 1
        self.app = gui.App()
        self.addCleanup(reset_shutdown)
        self.addCleanup(force_close_app, self.app)

    def ready(self):
        self.assertTrue(pump(self.app, lambda: not self.app._updating, 10), "the startup update never finished")

    def log_colour(self, text):
        """The colour of the newest line of the log, once that line holds *text*."""
        box = self.app._log_box
        self.assertTrue(pump(self.app, lambda: text in box.get("end - 1 lines", "end")), f"{text!r} never shown")
        return box.tag_cget(box.tag_names("end - 1 lines")[0], "foreground")

    def test_only_a_failure_is_red(self):
        self.ready()
        log = logging.getLogger("inamber")
        for write, colour in (
            (log.info, gui.Theme.MUTED),
            (log.warning, gui.Theme.MUTED),
            (log.error, gui.Theme.ERROR),
            (log.info, gui.Theme.MUTED),
        ):
            marker = uuid.uuid4().hex
            write(marker)
            self.assertEqual(self.log_colour(marker), gui.Theme.now(colour))
        self.app._listbox.insert("end", "https://x.com/gone/status/1\n")
        self.app._on_start_download()
        self.assertEqual(self.log_colour("Some URLs failed"), gui.Theme.now(gui.Theme.ERROR))  # shown from then on

    def test_the_start_button_is_amber_only_when_it_can_be_pressed(self):
        button = self.app._start_btn
        self.assertEqual((button.cget("state"), button.cget("fg_color")), ("disabled", gui.Theme.BOX_BG))
        self.ready()
        self.assertEqual((button.cget("state"), button.cget("fg_color")), ("normal", gui.Theme.ACCENT))

    def test_the_hint_shows_while_the_queue_box_is_empty_and_lets_clicks_through(self):
        self.ready()
        app, hint = self.app, self.app._placeholder
        pump(app, timeout=0.1)
        self.assertTrue(hint.winfo_ismapped())
        hint._label.event_generate("<Button-1>", x=5, y=5)
        pump(app, timeout=0.1)
        self.assertEqual(app.focus_get(), app._listbox._textbox)
        app.clipboard_clear()
        app.clipboard_append("https://x.com/a/status/1")
        app._on_context_paste()
        pump(app, timeout=0.1)
        self.assertFalse(hint.winfo_ismapped())
        app._on_clear_list()
        pump(app, timeout=0.1)
        self.assertTrue(hint.winfo_ismapped())


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestDownloadProgress(unittest.TestCase):
    """While a video downloads, its progress lies over the one-line log."""

    def setUp(self):
        self.base = new_base()
        self.app = gui.App()
        self.addCleanup(reset_shutdown)
        self.addCleanup(force_close_app, self.app)
        self.assertTrue(pump(self.app, lambda: not self.app._updating, 10), "the startup update never finished")
        self.line = self.app._download_line

    def visible(self):
        """The log or the progress, whichever is seen in the middle of the box."""
        box = self.app._log_box
        widget = self.app.winfo_containing(
            box.winfo_rootx() + box.winfo_width() // 2, box.winfo_rooty() + box.winfo_height() // 2
        )
        return "progress" if str(widget).startswith(str(self.line)) else "log"

    def report(self, done, total, title="A title", number=1, count=1):
        self.app._on_download_progress(Progress(title, done, total), number, count)
        self.assertTrue(pump(self.app, lambda: self.app._shown_progress == self.app._progress))

    def texts(self):
        return self.line._label.cget("text"), self.line._amount.cget("text")

    def settled(self, fraction):
        return pump(self.app, lambda: abs(self.line._bar.get() - fraction) < 0.005, 3)

    def start_batch(self, then: str, urls: str):
        """Starts a download whose fake yt-dlp reports 45% and then runs the shell command *then*."""
        fields = json.dumps([45, 100, 1, 0, 0, "", "The video"])
        write_fake_ytdlp(f"""\
            case " $* " in *" -U "*) exit 0 ;; esac
            echo '{downloader._PROGRESS_MARK}{fields}'
            {then}""")
        self.assertEqual(self.visible(), "log")
        self.app._listbox.insert("end", urls)
        self.app._on_start_download()
        self.assertTrue(pump(self.app, lambda: self.visible() == "progress", 10), "the progress never showed")

    def test_a_batch_from_start_to_end(self):
        go_on = os.path.join(self.base, "go-on")
        self.start_batch(
            f'for i in $(seq 200); do [ -e "{go_on}" ] && break; sleep 0.05; done',
            "https://x.com/a/status/1\nhttps://x.com/b/status/2\n",
        )
        self.assertEqual(self.texts(), ("Downloading (1/2): The video", "45%"))
        self.assertTrue(self.settled(0.45), self.line._bar.get())
        with open(go_on, "w"):
            pass
        self.assertTrue(pump(self.app, lambda: not self.app._is_downloading, 20))
        self.assertTrue(pump(self.app, lambda: self.visible() == "log", 2), "the progress stayed over the log")
        self.assertNotIn(downloader._PROGRESS_MARK.strip(), self.app._log_box.get("1.0", "end"))

    def test_stop_gives_the_log_back(self):
        self.start_batch("exec sleep 30", "https://x.com/a/status/1\n")
        self.assertEqual(self.texts()[0], "Downloading: The video")  # one URL: nothing to count
        self.app._on_start_download()  # the same button: Stop
        self.assertTrue(pump(self.app, lambda: not self.app._is_downloading, 10))
        self.assertTrue(pump(self.app, lambda: self.visible() == "log", 2), "the progress stayed over the log")
        self.assertEqual(self.app._listbox.get("1.0", "end").split(), ["https://x.com/a/status/1"])

    def test_it_takes_exactly_the_place_of_the_log(self):
        self.report(1, 2)
        pump(self.app, timeout=0.1)
        box = self.app._log_box
        place = [(w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()) for w in (self.line, box)]
        self.assertEqual(place[0], place[1])
        log_text = box._textbox.winfo_rootx() + box._textbox.bbox("end - 1 lines linestart")[0]
        self.assertEqual(self.line._label._label.winfo_rootx(), log_text)  # its text starts where the log's does

    def test_what_it_shows(self):
        for language, one, batch in (
            ("en", "Downloading: T", "Downloading (2/3): T"),
            ("zh_TW", "正在下載：T", "正在下載（2/3）：T"),
        ):
            Config.LANGUAGE = language
            self.report(999, 1000, "T")
            self.assertEqual(self.texts(), (one, "99%"))
            self.report(1000, 1000, "T", 2, 3)
            self.assertEqual(self.texts(), (batch, "100%"))
        self.report(1100, 1000)  # more than yt-dlp had estimated
        self.assertEqual(self.texts()[1], "100%")
        self.report(12_340_000, 0)  # a live stream: nobody knows how long it gets
        self.assertEqual((self.texts()[1], self.line._bar.get()), ("12.3 MB", 0))

    def test_the_bar_moves_up_smoothly_and_starts_again_at_once(self):
        self.report(10, 100)
        self.assertTrue(self.settled(0.1), self.line._bar.get())
        seen = []
        self.app._on_download_progress(Progress("A title", 90, 100), 1, 1)
        pump(self.app, lambda: seen.append(self.line._bar.get()) or seen[-1] > 0.89, 3)
        self.assertEqual(seen, sorted(seen))
        self.assertGreater(len({at for at in seen if 0.15 < at < 0.85}), 3, "the bar jumped")
        self.report(88, 100)  # yt-dlp corrected its estimate
        self.assertGreater(self.line._bar.get(), 0.85)
        self.assertTrue(self.settled(0.88), self.line._bar.get())
        self.report(5, 100, "The next video")
        self.assertLessEqual(self.line._bar.get(), 0.05)

    def test_a_long_title_ends_before_the_amount(self):
        title = "一個很長的標題 that goes on and on " * 10
        self.report(1, 2, title)
        for width in (1200, 700):
            self.app.geometry(f"{width}x600")
            self.assertTrue(pump(self.app, lambda width=width: self.app.winfo_width() == width, 3))
            pump(self.app, timeout=0.2)
            shown, label = self.texts()[0], self.line._label._label
            self.assertTrue(shown.endswith("…") and f"Downloading: {title}".startswith(shown[:-1]), shown)
            self.assertEqual(label.winfo_width(), label.winfo_reqwidth(), "the text is wider than its place")
            gap = self.line._amount.winfo_rootx() - label.winfo_rootx() - label.winfo_width()
            self.assertTrue(self.line._GAP <= gap < 40, f"{gap} px at a width of {width}")
        self.report(1, 2, "short")
        self.assertEqual(self.texts()[0], "Downloading: short")

    def test_any_title_can_be_shown(self):
        for title in (
            "",
            "\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f1f9\U0001f1fc \U00020bb7",  # emoji, 𠮷
            "\u0627\u0644\u0639\u0631\u0628\u064a\u0629 \u0e44\u0e17\u0e22",
            "a\x07b\u202ec\uffff\ue000",
            "{braces} %s [list] $x \\",
            "e" + "\u0301" * 150,
            "漢" * 200,
        ):
            with self.subTest(title=ascii(title)):
                self.report(1, 2, title)
                self.assertEqual(self.line._text, f"Downloading: {title}")
        self.report(1, 2, "still alive")
        self.assertEqual(self.texts()[0], "Downloading: still alive")

    def test_a_double_click_opens_the_log_here_too(self):
        self.report(1, 2)
        for part in (self.line._label._label, self.line._bar._canvas, self.line._canvas):
            for _ in range(2):
                part.event_generate("<Button-1>", x=1, y=1)
                part.event_generate("<ButtonRelease-1>", x=1, y=1)
            pump(self.app, timeout=0.1)
            window = self.app._log_window
            self.assertTrue(gui._alive(window), part)
            self.app.tk.call(window.protocol("WM_DELETE_WINDOW"))
            pump(self.app, timeout=0.6)  # longer than Tk waits for a second click

    def test_a_failure_while_showing_the_progress_does_not_stop_the_window(self):
        # _poll_ui() carries everything the worker thread has to say, among it that a batch is over: a loop that ends at
        # one exception leaves the window on "Stop" for good.
        carried = []
        with (
            mock.patch.object(self.app, "_show_progress", side_effect=RuntimeError("broken")),
            self.assertLogs("inamber", "ERROR") as logs,
        ):
            for n in (1, 2):
                self.app._call_in_ui(carried.append, n)
                self.assertTrue(pump(self.app, lambda n=n: carried[-1:] == [n], 3), f"call {n} was never carried out")
        self.assertTrue(any("UI callback failed" in line for line in logs.output), logs.output)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestTerminationSignals(unittest.TestCase):
    """kill / pkill / shutdown (SIGTERM) and Ctrl+C ended the GUI at once while yt-dlp, in its own session,
    kept downloading; the next launch then resumed the same URL next to that orphan."""

    def start_app(self, mode="default"):
        base = tempfile.mkdtemp(prefix="signal_", dir=SANDBOX)
        child = subprocess.Popen(
            [sys.executable, "-c", GUI_CHILD, base, TESTS_DIR, mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())
        pidfile = os.path.join(base, "ytdlp.pid")
        deadline = time.time() + 30
        while not os.path.exists(pidfile) and time.time() < deadline and child.poll() is None:
            time.sleep(0.1)
        time.sleep(0.3)
        if not os.path.exists(pidfile):
            self.fail(f"the download never started: {child.communicate(timeout=5)[1][-2000:]}")
        with open(pidfile) as f:
            ytdlp = int(f.read())
        self.addCleanup(lambda: process_alive(ytdlp) and os.kill(ytdlp, signal.SIGKILL))
        return base, child, ytdlp

    def assert_closed_cleanly(self, base, child, ytdlp):
        _, err = child.communicate(timeout=20)
        self.assertEqual(child.returncode, 0, err[-2000:])
        deadline = time.time() + 3
        while process_alive(ytdlp) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(process_alive(ytdlp), "yt-dlp kept running as an orphan")
        self.assertTrue(os.path.exists(os.path.join(base, ".processing.list")))  # resumed on the next launch

    def test_a_note_survives_a_crash_during_a_download(self):
        base, child, _ = self.start_app("note")
        child.kill()  # SIGKILL: nothing of a shutdown runs, as in a crash
        child.communicate(timeout=20)
        point_config_to(base)
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()  # the next launch
        self.addCleanup(reset_shutdown)
        self.addCleanup(force_close_app, app)
        lines = app._listbox.get("1.0", "end-1c").split("\n")
        self.assertEqual(lines[:2], ["https://x.com/u/status/1", "# for later"])

    def test_sigterm_ctrl_c_and_a_closed_terminal_stop_the_download(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                base, child, ytdlp = self.start_app()
                child.send_signal(sig)
                self.assert_closed_cleanly(base, child, ytdlp)

    def test_a_closed_terminal_saves_the_list(self):
        base = tempfile.mkdtemp(prefix="signal_", dir=SANDBOX)
        child = subprocess.run(
            [sys.executable, "-c", GUI_CHILD, base, TESTS_DIR, "hangup-idle"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertEqual(read_lines(os.path.join(base, "download_queue.txt")), ["https://x.com/u/status/1"])

    def test_an_ignored_sigint_stays_ignored(self):
        # start.sh starts the app in the background, where SIGINT is ignored: keep it that way.
        base, child, ytdlp = self.start_app("ignore-sigint")
        self.assertEqual(child.stdout.readline().strip(), "SIGINT: ignored")
        child.send_signal(signal.SIGTERM)
        self.assert_closed_cleanly(base, child, ytdlp)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestTheListIsSavedAsItChanges(Base):
    """The list reached download_queue.txt on Download and on [X] only: a log-out, where the X server may end before the
    program, lost every URL pasted since."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        delay = mock.patch.object(gui.App, "_AUTOSAVE_MS", 300)
        delay.start()
        self.addCleanup(delay.stop)

    def start(self):
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(force_close_app, app)
        self.assertTrue(pump(app, lambda: not app._updating, 10), "the startup update never finished")
        return app

    def test_a_change_reaches_the_file_without_download_or_close(self):
        app = self.start()
        app._listbox.insert("end", "https://x.com/a/status/1\n")
        app._refresh_count()
        self.assertTrue(pump(app, lambda: read_lines(Config.LIST_FILE) == ["https://x.com/a/status/1"]))
        app._on_clear_list()
        self.assertTrue(pump(app, lambda: read_lines(Config.LIST_FILE) == []))

    def test_what_could_not_be_written_is_once_there_is_room_again(self):
        app = self.start()
        full = OSError(errno.ENOSPC, "No space left on device")
        for saved in (1, 2):  # a later failure is logged again
            with (
                mock.patch.object(gui, "atomic_write_lines", side_effect=full) as write,
                self.assertLogs("inamber", "ERROR") as logs,
            ):
                app._listbox.insert("end", f"https://x.com/a/status/{saved}\n")
                app._refresh_count()
                self.assertTrue(pump(app, lambda: write.call_count >= 3))
            self.assertEqual(len(logs.output), 1, logs.output)  # not a line for each try
            self.assertTrue(pump(app, lambda n=saved: len(read_lines(Config.LIST_FILE)) == n))

    def test_nothing_is_written_during_a_download(self):
        # Written then, the batch's URLs counted as added by another program and came back after it, downloaded or not.
        write_fake_ytdlp("sleep 1")
        app = self.start()
        app._listbox.insert("end", "https://x.com/a/status/1\nhttps://x.com/b/status/2\n")
        app._refresh_count()  # an autosave is due
        app._on_start_download()
        self.assertTrue(pump(app, lambda: not app._is_downloading, 30))
        self.assertEqual(app._box_lines(), [])
        self.assertEqual(read_lines(Config.LIST_FILE), [])

    def test_a_second_instance_leaves_the_file_alone(self):
        atomic_write_lines(Config.LIST_FILE, ["https://x.com/a/status/1"])  # of the instance that runs
        holder = LockManager(self.log)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)

        def read_the_message(box):
            pump(box, timeout=1)  # longer than the autosave delay
            box.destroy()
            return True

        with mock.patch.object(gui.CustomMessageBox, "show", read_the_message), self.assertRaises(SystemExit):
            gui.App()
        self.assertEqual(read_lines(Config.LIST_FILE), ["https://x.com/a/status/1"])


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestStaleTempFilesOfTheOtherFiles(Base):
    """Only settings.json had the leftovers of a killed write (temp file written, rename not done) cleaned up. Those of
    download_queue.txt, .processing.list, failed_urls.txt and the cookies file piled up next to the program for
    good; the last one holds a session token."""

    def temp_file(self, name, age=3600.0):
        path = os.path.join(self.base, f"{name}.{uuid.uuid4().hex}.tmp")
        with open(path, "w") as f:
            f.write("x")
        mtime = time.time() - age
        os.utime(path, (mtime, mtime))
        return path

    def test_the_app_removes_them_at_startup_and_nothing_else(self):
        from inamber import gui

        self.install_fake_tools()
        # The earlier names too: the app renames those files, so nothing else would remove what is left of them.
        names = (
            "download_queue.txt",
            ".processing.list",
            "failed_urls.txt",
            sites.X.cookies_name,
            "list.txt",
            "failed_list.txt",
            "download_failed.txt",
        )
        stale = [self.temp_file(name) for name in names]
        kept = [
            self.temp_file("download_queue.txt", age=0),  # a write that is running right now
            self.temp_file("notes.txt"),
            self.temp_file("download.log"),
        ]  # not files of ours
        app = gui.App()
        self.addCleanup(close_app, app)
        self.assertEqual([p for p in stale if os.path.exists(p)], [])
        self.assertEqual([p for p in kept if not os.path.exists(p)], [])


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestAnUpdatedProjectKeepsItsQueue(Base):
    """Data files of earlier versions have new names: the app has to take them over before it loads the queue, and only
    once it holds the lock (an earlier version that is still running owns those files)."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        self.old_queue = os.path.join(self.base, "list.txt")
        atomic_write_lines(self.old_queue, ["https://x.com/a/status/1"])

    def test_the_old_queue_is_in_the_window_after_the_update(self):
        from inamber import gui

        old_failed = os.path.join(self.base, "failed_list.txt")
        atomic_write_lines(old_failed, ["https://x.com/b/status/2"])
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(close_app, app)
        self.assertEqual(app._listbox.get("1.0", "end-1c").split(), ["https://x.com/a/status/1"])
        self.assertEqual(read_lines(Config.FAILED_FILE), ["https://x.com/b/status/2"])
        self.assertFalse(os.path.exists(self.old_queue) or os.path.exists(old_failed))

    def test_nothing_is_renamed_while_another_instance_runs(self):
        from inamber import gui

        holder = LockManager(self.log)  # an earlier version uses the same lock file
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        with mock.patch.object(gui.CustomMessageBox, "show", no_dialog_show), self.assertRaises(SystemExit):
            gui.App()
        self.assertEqual(read_lines(self.old_queue), ["https://x.com/a/status/1"])
        self.assertFalse(os.path.exists(Config.LIST_FILE))


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestAListThatCannotBeLoadedWhole(Base):
    """One of the two list files that could not be read, or a full disk at the start, left the queue box empty. Closing
    then saved that empty box over download_queue.txt, and a download wrote .processing.list anew."""

    QUEUE: ClassVar[list[str]] = ["https://x.com/a/status/1", "# for later"]
    UNFINISHED: ClassVar[list[str]] = ["https://x.com/b/status/2"]

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        atomic_write_lines(Config.LIST_FILE, self.QUEUE)
        atomic_write_lines(Config.PROCESSING_FILE, self.UNFINISHED)

    def start(self):
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(force_close_app, app)
        return app

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_the_other_file_is_still_loaded_and_the_unreadable_one_kept(self):
        os.chmod(Config.PROCESSING_FILE, 0)
        said = []

        def read_the_message(box):
            said.extend(w.cget("text") for w in box.winfo_children() if isinstance(w, gui.ctk.CTkLabel))
            box.destroy()

        with mock.patch.object(gui.CustomMessageBox, "show", read_the_message):
            app = self.start()
            self.assertEqual(app._box_lines(), self.QUEUE)
            self.assertTrue(pump(app, lambda: said))
        app._on_start_download()  # writes .processing.list, then removes it: not the one that could not be read
        self.assertTrue(pump(app, lambda: not app._is_downloading, 20))
        [kept] = glob.glob(Config.PROCESSING_FILE + ".*.unreadable")
        self.assertEqual(said, [t("msg_list_unreadable", files=kept)])
        os.chmod(kept, 0o600)
        self.assertEqual(read_lines(kept), self.UNFINISHED)

    def test_a_disk_that_is_full_at_the_start_hides_nothing(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(gui, "atomic_write_lines", side_effect=full):
            app = self.start()
            self.assertEqual(app._box_lines(), self.UNFINISHED + self.QUEUE)
            app._on_closing(confirm=False)
        self.assertEqual(read_lines(Config.PROCESSING_FILE), self.UNFINISHED)
        self.assertEqual(read_lines(Config.LIST_FILE), self.QUEUE)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestMessageBoxFitsItsText(Base):
    """The message box was fixed at 400x200: a message of six lines or more (a long folder path in an error) pushed its
    buttons out of the window. The height now follows the text and stays 200 for a short one."""

    LONG_PATH = "/srv/media/archive/" + "/".join(["Videos-from-the-twitter-archive-2026"] * 4)

    def setUp(self):
        super().setUp()
        import customtkinter as ctk

        from inamber import gui

        self.ctk, self.gui = ctk, gui
        self.install_fake_tools()
        self.app = gui.App()
        self.addCleanup(close_app, self.app)

    def box(self, message):
        box = self.gui.CustomMessageBox(self.app, "T", message, yes_no=True)
        self.addCleanup(box.destroy)
        for _ in range(10):
            box.update()
        return box

    def test_the_buttons_stay_inside_the_window_for_a_long_message(self):
        from inamber.translations import t

        box = self.box(t("msg_dir_bad_name", path=self.LONG_PATH))
        buttons = next(w for w in box.winfo_children() if isinstance(w, self.ctk.CTkFrame))
        self.assertGreaterEqual(buttons.winfo_height(), buttons.winfo_reqheight())  # not cut off
        self.assertLessEqual(buttons.winfo_rooty() + buttons.winfo_height(), box.winfo_rooty() + box.winfo_height())
        self.assertGreater(box.winfo_height(), 200)  # the window grew

    def test_a_short_message_keeps_the_usual_size(self):
        box = self.box("Done.")
        self.assertEqual((box.winfo_width(), box.winfo_height()), (400, 200))

    def test_a_message_taller_than_the_screen_keeps_its_buttons_on_it(self):
        # A folder path of thousands of characters (typed or pasted, longer than Linux allows) made the error box 1850 px
        # tall, its buttons below the bottom of a 1080 px screen. Such a message now scrolls in a box that fits.
        from inamber.translations import t

        path = "/" + "/".join(["a-folder-name-that-is-rather-long"] * 150)  # about 5000 characters
        message = t("msg_dir_create_failed", error=OSError(36, "File name too long", path))
        box = self.box(message)
        screen = box.winfo_screenheight()
        buttons = next(w for w in box.winfo_children() if isinstance(w, self.ctk.CTkFrame))
        self.assertGreaterEqual(box.winfo_rooty(), 0)
        self.assertLessEqual(box.winfo_rooty() + box.winfo_height(), screen)
        self.assertLessEqual(buttons.winfo_rooty() + buttons.winfo_height(), screen)
        shown = [w for w in box.winfo_children() if isinstance(w, self.ctk.CTkTextbox)]
        self.assertEqual([w.get("1.0", "end-1c") for w in shown], [message])  # all of it, to scroll

    def test_a_message_of_100_kb_does_not_end_the_program(self):
        # The URL list pasted into the folder field by mistake: the error quoted it all, and a window that tall made X
        # refuse it ("BadAlloc"), which ended the program.
        from inamber.translations import t

        message = t("msg_dir_create_failed", error=OSError(36, "File name too long", "x" * 100_000))
        box = self.box(message)
        self.assertLessEqual(box.winfo_rooty() + box.winfo_height(), box.winfo_screenheight())


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestClosingWhenTheListCannotBeSaved(Base):
    """With a full disk or a read-only folder the window closed at once: the URLs just pasted were gone, and the line in
    the log about it usually could not be written either."""

    URL = "https://x.com/a/status/1"

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            self.app = gui.App()
        self.addCleanup(force_close_app, self.app)
        self.app._listbox.insert("end", self.URL + "\n")
        full = mock.patch.object(gui, "atomic_write_lines", side_effect=OSError(28, "No space left on device"))
        full.start()
        self.addCleanup(full.stop)
        self.asked = []  # the messages of the dialogs that were shown

    def answer(self, reply, meanwhile=lambda: None):
        def show(box):
            self.asked += [w.cget("text") for w in box.winfo_children() if isinstance(w, gui.ctk.CTkLabel)]
            meanwhile()  # what happens while the dialog is open
            box.destroy()
            return reply

        return mock.patch.object(gui.CustomMessageBox, "show", show)

    def test_no_keeps_the_window_and_the_list(self):
        with self.answer(False):
            self.app._on_closing()
        self.assertEqual(self.asked, [t("msg_close_unsaved")])
        self.assertFalse(self.app._closing)
        self.assertEqual(self.app._box_lines(), [self.URL])
        self.assertFalse(LockManager(self.log).acquire())  # still the running instance

    def test_yes_closes(self):
        with self.answer(True):
            self.app._on_closing()
        self.assertTrue(self.app._closing)
        self.assertEqual(len(self.asked), 1)

    def test_a_second_x_does_not_ask_again_and_a_signal_never_asks(self):
        with self.answer(False, meanwhile=self.app._on_closing):
            self.app._on_closing()
        self.assertEqual((len(self.asked), self.app._closing), (1, False))
        with self.answer(False):
            self.app._on_closing(confirm=False)
        self.assertEqual((len(self.asked), self.app._closing), (1, True))

    def test_nothing_to_ask_when_the_file_already_holds_the_list(self):
        atomic_write_lines(Config.LIST_FILE, [self.URL])
        with self.answer(False):
            self.app._on_closing()
        self.assertEqual((self.asked, self.app._closing), ([], True))


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestStopButton(Base):
    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        write_fake_ytdlp(BY_HOST)
        ProcessManager.clear_cancel()
        self.addCleanup(ProcessManager.clear_cancel)
        from inamber import gui

        self.gui = gui

    def pump(self, app, cond, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            app.update()
            if cond():
                return True
            time.sleep(0.02)
        return cond()

    def test_download_button_turns_into_stop(self):
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = self.gui.App()
        try:
            self.assertTrue(self.pump(app, lambda: not app._updating))
            urls = ["https://x.com/slow/status/1", "https://x.com/ok/status/2"]
            app._listbox.insert("1.0", "\n".join(urls) + "\n")
            app._on_start_download()
            self.assertEqual(app._start_btn.cget("text"), "Stop")
            self.assertEqual(app._start_btn.cget("state"), "normal")
            self.assertEqual(app._listbox.cget("state"), "disabled")
            self.assertTrue(self.pump(app, lambda: len(self.calls()) >= 1))

            app._start_btn.invoke()  # the same button now stops the download
            self.assertTrue(self.pump(app, lambda: not app._is_downloading), "download did not stop")
            self.assertEqual(app._get_valid_urls(), urls)  # both URLs are back in the list
            self.assertEqual(app._start_btn.cget("text"), "Download")
            self.assertEqual(app._start_btn.cget("state"), "normal")
            self.assertFalse(os.path.exists(Config.FAILED_FILE))
        finally:
            app._on_closing(confirm=False)
            app.update()

    def test_a_download_that_cannot_start_leaves_the_window_usable(self):
        # The button went on saying Stop, and the window could not be closed: it waited for a thread that never ran.
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = self.gui.App()
        self.addCleanup(force_close_app, app)
        self.assertTrue(self.pump(app, lambda: not app._updating))
        app._listbox.insert("1.0", "https://x.com/ok/status/1\n")
        no_room = mock.patch.object(
            self.gui.DownloadThread, "start", side_effect=RuntimeError("can't start new thread")
        )
        with no_room, self.assertLogs("inamber", "ERROR") as logs:
            app._on_start_download()
        self.assertIn("can't start new thread", logs.output[0])
        self.assertEqual((app._start_btn.cget("text"), app._listbox.cget("state")), ("Download", "normal"))
        self.assertEqual(app._box_lines(), ["https://x.com/ok/status/1"])
        self.assertFalse(app._is_downloading)  # before closing: it would wait in a dialog if not
        app._on_closing()
        self.assertTrue(app._closing)


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestLinesThatAreNotUrlsStayInTheList(Base):
    """A note in the queue box ("# for later") or an X page that is not a post vanished without a word: after a batch
    the box held only the URLs still to do, and closing saved only the valid URLs to download_queue.txt."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        from inamber import gui

        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            self.app = gui.App()
        self.addCleanup(close_app, self.app, confirm=False)
        self.pump(lambda: not self.app._updating)

    def pump(self, cond, timeout=15):
        end = time.time() + timeout
        while not cond() and time.time() < end:
            self.app.update()
            time.sleep(0.02)
        return cond()

    def lines(self):
        return [line for line in self.app._listbox.get("1.0", "end-1c").splitlines() if line.strip()]

    def test_a_batch_leaves_them_in_the_list(self):
        self.app._listbox.insert("end", "# for later\nhttps://x.com/ok/status/1\nhttps://x.com/someone\n")
        self.app._on_start_download()
        self.assertTrue(self.pump(lambda: not self.app._is_downloading))
        self.assertEqual(len(self.calls()), 1)  # only the post was downloaded
        self.assertEqual(self.lines(), ["# for later", "https://x.com/someone"])
        self.assertEqual(read_lines(Config.LIST_FILE), self.lines())  # on disk too, without the window being closed

    def test_a_line_starting_with_a_hash_is_a_note(self):
        # How a URL is kept for later (yt-dlp's batch files have the same rule): it is neither counted nor downloaded.
        self.app._listbox.insert("end", "# https://x.com/ok/status/9 for later\nhttps://x.com/ok/status/1\n")
        self.app._refresh_count()
        self.assertIn("1 valid", self.app._count_label.cget("text"))
        self.app._on_start_download()
        self.assertTrue(self.pump(lambda: not self.app._is_downloading))
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.lines(), ["# https://x.com/ok/status/9 for later"])

    def test_closing_saves_the_list_as_it_is_shown(self):
        self.app._listbox.insert("end", "# for later\nhttps://x.com/a/status/1 the one with the cat\n")
        self.app._on_closing(confirm=False)
        self.assertEqual(read_lines(Config.LIST_FILE), ["# for later", "https://x.com/a/status/1 the one with the cat"])


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestUrlsOfOtherSites(Base):
    """Only X URLs counted and were downloaded: a link of any other site stayed in the box as a note."""

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        from inamber import gui

        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            self.app = gui.App()
        self.addCleanup(close_app, self.app, confirm=False)
        deadline = time.time() + 15
        while self.app._updating and time.time() < deadline:
            self.app.update()
            time.sleep(0.02)

    def test_they_are_counted_and_downloaded(self):
        self.app._listbox.insert("end", "https://www.youtube.com/watch?v=AbC123xyz\nhttps://video.example/v/1\n")
        self.app._refresh_count()
        self.assertIn("2 valid", self.app._count_label.cget("text"))
        self.app._on_start_download()
        deadline = time.time() + 15
        while self.app._is_downloading and time.time() < deadline:
            self.app.update()
            time.sleep(0.02)
        self.assertFalse(self.app._is_downloading)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.app._box_lines(), [])


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestPastingOverTheQueue(Base):
    """Tk on X11 pastes next to the selected text instead of over it, and makes Ctrl+A an Emacs key (go to the start of
    the line): selecting the list and pasting a new one kept both, and the old URLs were downloaded again."""

    OLD: ClassVar[list[str]] = ["https://x.com/old/status/1", "https://x.com/old/status/2"]
    NEW = "https://x.com/new/status/3"

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        from inamber import gui

        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            self.app = gui.App()
        self.addCleanup(close_app, self.app, confirm=False)
        self.box = self.app._listbox
        self.box.insert("end", "\n".join(self.OLD) + "\n")
        self.app.clipboard_clear()
        self.app.clipboard_append(self.NEW)

    def press(self, *keys):
        self.box.focus_force()
        self.app.update()
        for key in keys:
            self.app.focus_get().event_generate(f"<{key}>")
        self.app.update()

    def select_all(self):
        self.box.tag_add("sel", "1.0", "end")

    def test_ctrl_a_selects_the_whole_list(self):
        for keys in ("Control-a", "Control-Lock-Key-A"):  # also with Caps Lock on
            with self.subTest(keys=keys):
                self.box.tag_remove("sel", "1.0", "end")
                self.press(keys)
                self.assertEqual(self.box.get("sel.first", "sel.last").split(), self.OLD)

    def test_ctrl_v_replaces_the_selected_text(self):
        self.select_all()
        self.press("Control-v")
        self.assertEqual(self.app._box_lines(), [self.NEW])
        self.assertIn("1 valid", self.app._count_label.cget("text"))

    def test_the_paste_menu_replaces_it_too(self):
        self.select_all()
        self.app._on_context_paste()
        self.assertEqual(self.app._box_lines(), [self.NEW])

    def test_with_nothing_to_paste_the_selected_text_stays(self):
        self.app.clipboard_clear()
        self.select_all()
        self.press("Control-v")
        self.app._on_context_paste()
        self.assertEqual(self.app._box_lines(), self.OLD)


# Another program that holds the mouse selection, as a browser with a URL selected does.
SELECTION_OWNER = textwrap.dedent("""\
    import sys, tkinter as tk
    root = tk.Tk()
    entry = tk.Entry(root)
    entry.insert(0, sys.argv[1])
    entry.selection_range(0, "end")
    entry.selection_own()
    root.update()
    print("ready", flush=True)
    root.mainloop()
""")


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestTheCountFollowsTheText(Base):
    """A middle-click paste brings its text when the program that owns the selection answers: after the recount that
    followed the click, so the header still said "0 valid" and the hint lay over the pasted URL."""

    URL = "https://x.com/a/status/1"

    def setUp(self):
        super().setUp()
        self.install_fake_tools()
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            self.app = gui.App()
        self.addCleanup(force_close_app, self.app)
        self.text = self.app._listbox._textbox

    def counted(self, count):
        """Whether the header says *count* and the hint shows just when the box is empty."""
        return pump(
            self.app,
            lambda: (
                f"{count} valid" in self.app._count_label.cget("text")
                and self.app._placeholder.winfo_ismapped() == (self.app._box_lines() == [])
            ),
            2,
        )

    def test_a_middle_click_paste_from_another_program(self):
        owner = subprocess.Popen([sys.executable, "-c", SELECTION_OWNER, self.URL], stdout=subprocess.PIPE, text=True)
        self.addCleanup(owner.communicate)
        self.addCleanup(owner.kill)  # runs before the line above
        self.assertEqual(owner.stdout.readline(), "ready\n")
        for n in range(10):  # the old recount came too early in most pastes, not in all of them
            self.app._on_clear_list()
            self.assertTrue(self.counted(0))
            self.text.event_generate("<ButtonPress-2>", x=20, y=10)
            self.text.event_generate("<ButtonRelease-2>", x=20, y=10)
            self.assertTrue(pump(self.app, lambda: self.app._box_lines() == [self.URL], 5), "the paste never came")
            self.assertTrue(self.counted(1), f"paste {n}: {self.app._count_label.cget('text')}")

    def test_typed_deleted_and_inserted_text(self):
        self.app._listbox.insert("end", "https://x.com/a/status/")
        self.assertTrue(self.counted(0))
        self.text.focus_force()
        self.app.update()
        self.text.event_generate("<KeyPress-1>")
        self.assertTrue(self.counted(1))
        self.text.event_generate("<KeyPress-BackSpace>")
        self.assertTrue(self.counted(0))
        self.app._listbox.delete("1.0", "end")
        self.assertTrue(self.counted(0))


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheMenuOfTheQueueBox(Base):
    """Right-click: Paste URL, Clear List. Near the edge of the window its round corners stood on a square of the
    colour of the queue box."""

    def test_it_stays_in_the_window_and_is_round_there_too(self):
        self.install_fake_tools()
        app = gui.App()
        self.addCleanup(force_close_app, app)
        self.assertTrue(pump(app, lambda: app._start_btn.cget("state") == "normal", 10))
        app._listbox.insert("end", "https://x.com/a/status/1\n")
        text = app._listbox._textbox
        text.event_generate("<ButtonRelease-3>", x=text.winfo_width() - 3, y=text.winfo_height() - 3)
        pump(app, timeout=0.05)
        menu = app._custom_menu
        self.assertEqual(
            (menu.winfo_x() + menu.winfo_width(), menu.cget("corner_radius")),
            (app.winfo_width() - 8, gui.Theme.CORNER_RADIUS),
        )
        self.assertLessEqual(menu.winfo_y() + menu.winfo_height(), app.winfo_height() - 8)
        corners = menu.cget("background_corner_colors")
        self.assertEqual((corners[0], corners[1]), (gui.Theme.BOX_BG, gui.Theme.BG))  # in the box, and beside it
        [item for item in menu.winfo_children() if isinstance(item, gui.ctk.CTkButton)][1].invoke()  # Clear List
        self.assertEqual((app._listbox.get("1.0", "end-1c"), gui._alive(menu)), ("", False))


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheStartupLogCountsOnlyUrls(Base):
    """ "Loaded N unfinished URL(s)" counted every line of the saved list: two URLs and a note were reported as 3, while
    the header above the box said 2."""

    def start_with(self, *saved):
        """An app that starts with *saved* as the lines of its list, and the "Loaded" lines of its log panel."""
        from inamber import gui

        self.install_fake_tools()
        atomic_write_lines(Config.LIST_FILE, list(saved))
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(close_app, app)
        app._gui_handler.drain()  # what the start logged is in the panel now
        return app, [line for line in app._log_box.get("1.0", "end").splitlines() if line.startswith("Loaded ")]

    def test_a_note_and_a_second_spelling_of_a_url_are_not_counted(self):
        saved = ["https://x.com/a/status/1", "# for later", "https://x.com/b/status/2", "https://x.com/a/status/1?s=20"]
        app, loaded = self.start_with(*saved)
        self.assertEqual(len(loaded), 1, loaded)
        self.assertTrue(loaded[0].startswith("Loaded 2 unfinished URL(s) from "), loaded)
        self.assertIn("2 valid", app._count_label.cget("text"))  # the same number as the header
        self.assertEqual(app._box_lines(), saved)  # all shown, only not all counted

    def test_a_list_without_a_url_reports_none_and_stays_shown(self):
        saved = ["# for later", "# https://example.com/v/1"]
        app, loaded = self.start_with(*saved)
        self.assertEqual(loaded, [])
        self.assertEqual(app._box_lines(), saved)


class TestWindowDuringTheStartupUpdate(Base):
    """The window stays usable while yt-dlp is checked for updates at startup, and switching the language then refreshes
    the Download button."""

    def setUp(self):
        super().setUp()
        if not os.environ.get("DISPLAY"):
            self.skipTest("No DISPLAY available for GUI testing.")
        import customtkinter as ctk

        from inamber import gui

        self.ctk = ctk
        self.gui = gui

    def test_gui_controls_usable_during_startup_update(self):
        """Verify listbox and other controls remain fully usable while update is in progress."""
        self.install_fake_tools()

        # Make update_yt_dlp block temporarily so we can interact during update
        update_started = threading.Event()
        release_update = threading.Event()

        def mock_update(self_env):
            update_started.set()
            release_update.wait(timeout=5)

        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp", side_effect=mock_update, autospec=True):
            app = self.gui.App()
            try:
                # Wait for update thread to enter mock_update
                update_started.wait(timeout=2)
                self.assertTrue(app._updating)
                self.assertEqual(app._start_btn.cget("state"), "disabled")

                # 1. Listbox MUST be normal and editable
                self.assertEqual(app._listbox.cget("state"), "normal")
                app._listbox.insert("1.0", "https://x.com/user/status/123\n")
                app._refresh_count()
                app.update()
                self.assertEqual(app._get_valid_urls(), ["https://x.com/user/status/123"])

                # 2. Clear button MUST be normal
                self.assertEqual(app._clear_btn.cget("state"), "normal")
                app._on_clear_list()
                app.update()
                self.assertEqual(len(app._get_valid_urls()), 0)

                # 3. Settings button MUST be normal
                self.assertEqual(app._settings_btn.cget("state"), "normal")

                # 4. Starting download MUST be safely blocked while updating
                app._listbox.insert("1.0", "https://x.com/user/status/123\n")
                app._on_start_download()
                self.assertFalse(app._is_downloading)

            finally:
                release_update.set()
                # Wait for update to complete
                end = time.time() + 5
                while app._updating and time.time() < end:
                    app.update()
                    time.sleep(0.05)

                self.assertFalse(app._updating)
                self.assertEqual(app._start_btn.cget("state"), "normal")
                self.assertEqual(app._start_btn.cget("text"), "Download")
                app._on_closing()
                app.update()

    def test_gui_language_refresh_during_and_after_update(self):
        """Verify language switch works smoothly and refreshes start button properly."""
        self.install_fake_tools()
        app = self.gui.App()
        try:
            # Complete startup update
            end = time.time() + 5
            while app._updating and time.time() < end:
                app.update()
                time.sleep(0.05)

            # Switch language to zh_TW
            Config.LANGUAGE = "zh_TW"
            app.refresh_language()
            app.update()
            self.assertEqual(app._start_btn.cget("text"), "開始下載")

            # Switch back to en
            Config.LANGUAGE = "en"
            app.refresh_language()
            app.update()
            self.assertEqual(app._start_btn.cget("text"), "Download")
        finally:
            app._on_closing()
            app.update()


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestAnotherCustomTkinterAndErrorsInCallbacks(Base):
    """Without a bundled runtime CustomTkinter is the system's, whose private parts may differ."""

    def start(self):
        self.install_fake_tools()
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(force_close_app, app)
        return app

    def test_the_program_loads_without_the_dict_of_window_scalings(self):
        code = (
            "import customtkinter as ctk\n"
            "del ctk.ScalingTracker.window_dpi_scaling_dict\n"
            "from inamber import gui\n"
            "print(gui._HAS_SCALING_DICT)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "False"), result.stderr)

    def test_that_is_logged_at_the_start(self):
        with mock.patch.object(gui, "_HAS_SCALING_DICT", False), self.assertLogs("inamber", "WARNING") as logs:
            self.start()
        self.assertTrue(any("window_dpi_scaling_dict" in line for line in logs.output), logs.output)

    def test_an_error_in_a_callback_reaches_the_log(self):
        app = self.start()
        with self.assertLogs("inamber", "ERROR") as logs:
            app.after(0, lambda: {}["missing"])
            self.assertTrue(pump(app, lambda: logs.records))
        self.assertIn("UI callback failed", logs.output[0])
        self.assertIn("KeyError: 'missing'", logs.output[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
