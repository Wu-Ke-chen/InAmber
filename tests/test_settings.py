"""
The settings: the Settings window (SettingsDialog) and Config persistence in settings.json.
The first two classes run every feature repeatedly across edge cases, rapid switches and corrupted inputs; the
others cover a save that fails and the temp files a killed save leaves behind.
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from unittest import mock

from common import (
    PROJECT,
    SANDBOX,
    Base,
    Config,
    close_app,
    force_close_app,
    install_fake_tools,
    point_config_to,
    read_calls,
    reset_shutdown,
)

HAS_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
if HAS_DISPLAY:
    from inamber import gui


def new_base():
    base = tempfile.mkdtemp(prefix="settings_test_", dir=SANDBOX)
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
    end = time.time() + timeout
    while time.time() < end:
        app.update()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class TestSettingsBackendReliability(unittest.TestCase):
    """Stress tests on Config.load_settings and Config.save_settings without GUI."""

    def setUp(self):
        self.base = new_base()

    def tearDown(self):
        reset_shutdown()
        if os.path.exists(self.base):
            shutil.rmtree(self.base, ignore_errors=True)

    def test_rapid_save_and_load_cycles(self):
        """Repeatedly save and reload permutations of settings."""
        retries_options = [1, 2, 3, 5]
        format_options = list(Config.SUPPORTED_FORMATS)
        lang_options = ["en", "zh_TW"]

        iteration = 0
        for r in retries_options:
            for fmt in format_options:
                for lang in lang_options:
                    iteration += 1
                    target_dir = os.path.join(self.base, f"dir_{iteration}")
                    os.makedirs(target_dir, exist_ok=True)

                    Config.DOWNLOAD_DIR = target_dir
                    Config.MAX_RETRIES = r
                    Config.MERGE_FORMAT = fmt
                    Config.LANGUAGE = lang
                    Config.save_settings()

                    # Tamper in-memory values
                    Config.DOWNLOAD_DIR = self.base
                    Config.MAX_RETRIES = 99
                    Config.MERGE_FORMAT = "invalid"
                    Config.LANGUAGE = "unknown"

                    Config.load_settings()
                    self.assertEqual(Config.DOWNLOAD_DIR, os.path.abspath(target_dir))
                    self.assertEqual(Config.MAX_RETRIES, r)
                    self.assertEqual(Config.MERGE_FORMAT, fmt)
                    self.assertEqual(Config.LANGUAGE, lang)

    def test_corruption_and_edge_case_inputs(self):
        """Verify load_settings never crashes on any malformed or boundary inputs."""
        bad_payloads = [
            "",  # empty file
            "{",  # broken JSON
            "null",  # null
            "[]",  # array instead of dict
            "12345",  # integer
            json.dumps({"download_dir": None, "max_retries": None, "merge_format": None, "language": None}),
            json.dumps({"download_dir": 12345, "max_retries": "3", "merge_format": 456, "language": ["en"]}),
            json.dumps({"max_retries": True}),  # bool is an instance of int in Python
            json.dumps({"max_retries": False}),
            json.dumps({"max_retries": 0}),  # the lowest valid value is 1
            json.dumps({"max_retries": -5}),
            json.dumps({"max_retries": 100}),
            json.dumps({"merge_format": "avi"}),
            json.dumps({"merge_format": "webm"}),
            json.dumps({"language": "fr_FR"}),
            json.dumps({"download_dir": "/non/existent/path/xyz"}),
            json.dumps({"download_dir": "   \n\t  "}),
        ]

        valid_dir = os.path.join(self.base, "valid_dir")
        os.makedirs(valid_dir, exist_ok=True)

        for payload in bad_payloads:
            with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
                f.write(payload)

            # Pre-set known good values
            Config.DOWNLOAD_DIR = valid_dir
            Config.MAX_RETRIES = 2
            Config.MERGE_FORMAT = "mp4"
            Config.LANGUAGE = "en"

            # Must not raise an exception; every payload is unusable, so every value stays as it was
            Config.load_settings()
            self.assertEqual(Config.DOWNLOAD_DIR, valid_dir, payload)
            self.assertEqual((Config.MAX_RETRIES, Config.MERGE_FORMAT, Config.LANGUAGE), (2, "mp4", "en"), payload)

    def test_a_file_that_ends_in_an_unusual_error_does_not_stop_the_start(self):
        """Not every unusable file ends in a JSONDecodeError. load_settings() names the errors it takes, so each of
        these, which is none of the obvious ones, must be among them."""
        payloads = {
            "nested deeper than the stack": b"[" * 60000,  # RecursionError, under the 64 KiB limit
            "not UTF-8": b"\xff\xfe{}",  # UnicodeDecodeError
            "an integer of 5000 digits": b'{"max_retries": ' + b"9" * 5000 + b"}",  # ValueError
            # UnicodeEncodeError, from expanduser() looking up the user name
            "a user name that cannot be looked up": json.dumps({"download_dir": "~\ud800x"}).encode("ascii"),
        }
        for name, payload in payloads.items():
            with self.subTest(name):
                with open(Config.SETTINGS_FILE, "wb") as f:
                    f.write(payload)
                Config.MAX_RETRIES = 2
                Config.load_settings()
                self.assertEqual(Config.MAX_RETRIES, 2)

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_file_that_cannot_be_read_does_not_stop_the_start(self):
        with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
            f.write('{"max_retries": 7}')
        os.chmod(Config.SETTINGS_FILE, 0)
        Config.MAX_RETRIES = 2
        Config.load_settings()
        self.assertEqual(Config.MAX_RETRIES, 2)


class TestTheBrowserForOtherSites(unittest.TestCase):
    """Settings → Advanced: the browser whose login the sites without one of their own get ("": none, a guest)."""

    def setUp(self):
        self.base = new_base()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def test_it_is_saved_and_loaded(self):
        for browser in ("firefox", "", *Config.SUPPORTED_BROWSERS):
            with self.subTest(browser=browser):
                Config.OTHER_SITES_BROWSER = browser
                self.assertTrue(Config.save_settings())
                Config.OTHER_SITES_BROWSER = "unknown"
                Config.load_settings()
                self.assertEqual(Config.OTHER_SITES_BROWSER, browser)

    def test_a_value_it_cannot_use_is_left_alone(self):
        for value in (None, 12, ["firefox"], "netscape", "Firefox", " firefox"):
            with self.subTest(value=value):
                with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
                    json.dump({"other_sites_browser": value}, f)
                Config.OTHER_SITES_BROWSER = "chrome"
                Config.load_settings()
                self.assertEqual(Config.OTHER_SITES_BROWSER, "chrome")

    @unittest.skipUnless(HAS_DISPLAY, "no display available")
    def test_it_is_chosen_in_the_window_and_not_during_a_download(self):
        app = gui.App()
        self.addCleanup(force_close_app, app)
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)
        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window
        dlg._show_tab("Advanced")
        pump(app, timeout=0.1)
        self.assertEqual(dlg._browser_opt.get(), "Off")
        self.assertEqual(list(dlg._browser_opt.cget("values")), ["Off", *Config.SUPPORTED_BROWSERS])
        for value, saved in (("chrome", "chrome"), ("Off", ""), ("firefox", "firefox")):
            dlg._on_other_sites_browser_change(value)
            self.assertEqual(Config.OTHER_SITES_BROWSER, saved)
            with open(Config.SETTINGS_FILE, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["other_sites_browser"], saved)

        app._is_downloading = True
        with mock.patch(
            "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
        ) as m_box:
            dlg._browser_opt.set("Off")
            dlg._on_other_sites_browser_change("Off")
            self.assertTrue(m_box.called)
        self.assertEqual(Config.OTHER_SITES_BROWSER, "firefox")
        self.assertEqual(dlg._browser_opt.get(), "firefox")
        app._is_downloading = False


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestInterfaceStyle(unittest.TestCase):
    """Settings → General: the look of all windows. "default" goes with the desktop."""

    def setUp(self):
        self.base = new_base()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def test_it_is_saved_and_loaded(self):
        for style in Config.SUPPORTED_STYLES:
            with self.subTest(style=style):
                Config.STYLE = style
                self.assertTrue(Config.save_settings())
                Config.STYLE = "unknown"
                Config.load_settings()
                self.assertEqual(Config.STYLE, style)
        for value in (None, 1, ["dark"], "neon", "Dark"):
            with self.subTest(value=value):
                with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
                    json.dump({"style": value}, f)
                Config.STYLE = "light"
                Config.load_settings()
                self.assertEqual(Config.STYLE, "light")

    @unittest.skipUnless(HAS_DISPLAY, "no display available")
    def test_only_the_default_asks_the_desktop(self):
        for style, desktop_is_light, look in (
            ("default", True, "light"),
            ("default", False, "dark"),
            ("light", False, "light"),
            ("dark", True, "dark"),
        ):
            with (
                self.subTest(style=style, desktop_is_light=desktop_is_light),
                mock.patch.object(gui, "desktop_prefers_light", return_value=desktop_is_light) as ask,
            ):
                Config.STYLE = style
                self.assertEqual(gui.appearance_mode(), look)
                self.assertEqual(ask.called, style == "default")

    @unittest.skipUnless(HAS_DISPLAY, "no display available")
    def test_a_click_changes_all_windows_and_lasts(self):
        app = gui.App()
        self.addCleanup(force_close_app, app)
        self.assertTrue(pump(app, lambda: not app._updating, 10))
        app._on_expand_log()
        app._on_settings()
        pump(app, timeout=0.2)
        dlg, theme = app._settings_window, gui.Theme
        switch, language = dlg._style_switch, dlg._lang_opt.master
        self.assertEqual(
            [getattr(switch, f"winfo_{what}")() for what in ("rootx", "width", "height")],
            [getattr(language, f"winfo_{what}")() for what in ("rootx", "width", "height")],
        )
        for style, n in (("light", 0), ("dark", 1), ("light", 0)):
            with self.subTest(style=style):
                switch._fields[style][1].event_generate("<Button-1>")
                pump(app, timeout=0.1)
                self.assertEqual((Config.STYLE, gui.ctk.get_appearance_mode().lower()), (style, style))
                self.assertEqual(
                    [s for s, (field, _) in switch._fields.items() if field.cget("fg_color") == theme.HOVER], [style]
                )
                # What CustomTkinter does not recolour by itself: the selection, and the lines of the log by level.
                for box in (app._listbox, dlg._dir_entry, *app._gui_handler.textboxes):
                    self.assertEqual(
                        [
                            box._textbox.cget(option)
                            for option in (
                                "background",
                                "selectbackground",
                                "inactiveselectbackground",
                                "selectforeground",
                            )
                        ],
                        [theme.BOX_BG[n], theme.SELECTION[n], theme.SELECTION[n], theme.TEXT[n]],
                    )
                for box in app._gui_handler.textboxes:
                    self.assertEqual(box.tag_cget("ERROR", "foreground"), theme.ERROR[n])
        app._on_closing(confirm=False)
        reset_shutdown()
        Config.STYLE = "default"
        again = gui.App()
        self.addCleanup(force_close_app, again)
        self.assertEqual((Config.STYLE, gui.ctk.get_appearance_mode()), ("light", "Light"))


class OpenSettings(unittest.TestCase):
    """With the Settings window open."""

    def setUp(self):
        self.base = new_base()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.app = gui.App()
        self.addCleanup(force_close_app, self.app)
        self.app._on_settings()
        self.dlg = self.app._settings_window
        self.assertTrue(pump(self.app, self.dlg.winfo_viewable))

    def walk(self, widget):
        yield widget
        for child in widget.winfo_children():
            yield from self.walk(child)

    def popups(self):
        return [w for w in self.dlg.winfo_children() if isinstance(w, gui.Popup)]

    def assert_round_and_inside_the_window(self, popup):
        self.assertEqual((popup.cget("corner_radius"), popup.cget("border_width")), (gui.Theme.CORNER_RADIUS, 1))
        x, y = popup.winfo_rootx() - self.dlg.winfo_rootx(), popup.winfo_rooty() - self.dlg.winfo_rooty()
        self.assertTrue(0 <= x <= self.dlg.winfo_width() - popup.winfo_width(), x)
        self.assertTrue(0 <= y <= self.dlg.winfo_height() - popup.winfo_height(), y)


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheListOfAnOptionMenu(OpenSettings):
    """It was a tk.Menu, a window of its own with square corners. Now it is a box in the Settings window, as round as
    everything else there, and does what the menu did."""

    MENUS = (
        ("General", "_lang_opt"),
        ("Advanced", "_retry_opt"),
        ("Advanced", "_fmt_opt"),
        ("Advanced", "_browser_opt"),
    )

    def open(self, name, tab="Advanced"):
        """A click on the option menu *name*; returns it and its list, which has the keyboard."""
        self.dlg._show_tab(tab)
        pump(self.app, timeout=0.05)
        menu = getattr(self.dlg, name)
        for event in ("<Button-1>", "<ButtonRelease-1>"):
            menu._text_label.event_generate(event, x=3, y=3)
        pump(self.app, timeout=0.05)
        menu._list.focus_force()
        pump(self.app, lambda: self.app.focus_get() is menu._list)
        return menu, menu._list

    def press(self, *keys):
        for key in keys:
            self.app.focus_get().event_generate(f"<{key}>")
            self.app.update()

    def test_every_one_is_round_and_shows_the_values_beside_its_menu(self):
        for tab, name in self.MENUS:
            with self.subTest(name):
                menu, popup = self.open(name, tab)
                self.assert_round_and_inside_the_window(popup)
                self.assertEqual([row.cget("text") for row in popup._rows], menu.cget("values"))
                self.assertEqual(
                    [row.cget("fg_color") == gui.Theme.HOVER for row in popup._rows],
                    [value == menu.get() for value in menu.cget("values")],
                )  # the one in use
                box = menu.master
                self.assertEqual((popup.winfo_rootx(), popup.winfo_width()), (box.winfo_rootx(), box.winfo_width()))
                self.assertEqual(popup.winfo_rooty(), box.winfo_rooty() + box.winfo_height() + 4)  # below it
                self.assertFalse(menu._dropdown_menu.winfo_viewable())  # CustomTkinter's square one
                self.press("Escape")
                self.assertEqual(self.popups(), [])

    def resize(self, height: int):
        """The window at its usual width or its smallest one, *height* high."""
        width = 720 if height == 440 else 820
        self.dlg.geometry(f"{width}x{height}")
        self.assertTrue(pump(self.app, lambda: (self.dlg.winfo_width(), self.dlg.winfo_height()) == (width, height)))

    def scroll_down(self, tab: str):
        """The page of *tab*, as far down as it goes: its lowest menu is in sight."""
        self.dlg._show_tab(tab)
        pump(self.app, timeout=0.05)
        self.dlg._page_area._parent_canvas.yview_moveto(1)
        pump(self.app, timeout=0.05)

    def test_it_comes_up_below_its_menu_in_a_small_window_too(self):
        """The list of the browsers is taller than what was left below its menu: it came up above. The window is now
        high enough for it, and a smaller one scrolls the page while the list is open."""
        page = self.dlg._page_area
        canvas = page._parent_canvas
        self.assertEqual(self.dlg.winfo_height(), 680)
        for height in (680, 440):
            self.resize(height)
            for tab, name in self.MENUS:
                with self.subTest(height=height, menu=name):
                    self.scroll_down(tab)
                    before = canvas.canvasy(0), page.winfo_height()
                    menu, popup = self.open(name, tab)
                    box = menu.master
                    self.assertEqual(popup.winfo_rooty(), box.winfo_rooty() + box.winfo_height() + 4)
                    self.assert_round_and_inside_the_window(popup)
                    self.assertEqual(popup.winfo_height(), 26 * len(menu.cget("values")) + 6)  # every row
                    if height == 680:
                        self.assertEqual(canvas.canvasy(0), before[0])
                    elif name == "_browser_opt":
                        self.assertGreater(canvas.canvasy(0), before[0])
                    self.press("Escape")
                    pump(self.app, timeout=0.05)
                    self.assertEqual((canvas.canvasy(0), page.winfo_height()), before)  # the page is back
                    self.assertEqual(page.grid_slaves(row=1), [])
        errors = []
        with mock.patch.object(gui.App, "report_callback_exception", lambda app, *error: errors.append(error)):
            self.scroll_down("Advanced")
            self.open("_browser_opt")
            self.dlg._on_close()  # with the page scrolled and the list open
            pump(self.app, timeout=0.05)
        self.assertEqual(errors, [])

    def test_the_click_that_opens_a_scrolled_list_chooses_nothing(self):
        """Scrolled into view, a list can come up under the pointer: letting go of the button must not choose."""
        self.resize(440)
        self.scroll_down("Advanced")
        _, popup = self.open("_browser_opt")  # where its fourth row comes up
        x, y = popup._rows[3].winfo_rootx() + 5, popup._rows[3].winfo_rooty() + 5
        self.press("Escape")
        pump(self.app, timeout=0.05)
        self.dlg.event_generate("<Motion>", warp=True, x=x - self.dlg.winfo_rootx(), y=y - self.dlg.winfo_rooty())
        pump(self.app, timeout=0.05)
        menu, popup = self.open("_browser_opt")
        row = popup._rows[3]._label
        row.event_generate("<ButtonRelease-1>", x=5, y=5, rootx=x, rooty=y)
        pump(self.app, timeout=0.05)
        self.assertEqual((self.popups(), menu.get()), ([popup], "Off"))
        row.event_generate("<ButtonRelease-1>", x=25, y=5, rootx=x + 20, rooty=y)  # the pointer has moved since
        pump(self.app, timeout=0.05)
        self.assertEqual((self.popups(), menu.get()), ([], "chromium"))

    def test_a_value_is_taken_with_the_keys_or_the_pointer(self):
        def up_up_return(popup):
            self.press("Up", "Up", "Return")

        def click_the_last_row(popup):
            for event in ("<Enter>", "<Button-1>", "<ButtonRelease-1>"):
                popup._rows[-1]._label.event_generate(event, x=2, y=2)

        def drag_from_the_last_row_to_the_second(popup):
            last, second = popup._rows[-1]._label, popup._rows[1]
            last.event_generate("<Button-1>", x=2, y=2)
            for event in ("<B1-Motion>", "<ButtonRelease-1>"):  # all of them go to the row that was pressed
                last.event_generate(event, x=2, y=second.winfo_rooty() - last.winfo_rooty() + 5)

        for take, value in (
            (up_up_return, "1"),
            (click_the_last_row, "5"),
            (drag_from_the_last_row_to_the_second, "2"),
        ):
            with self.subTest(take.__name__):
                menu, popup = self.open("_retry_opt")
                take(popup)
                pump(self.app, timeout=0.05)
                self.assertEqual((menu.get(), str(Config.MAX_RETRIES)), (value, value))
                self.assertEqual(self.popups(), [])
        _, popup = self.open("_lang_opt", "General")  # the command builds the page anew
        self.press("Down", "Return")
        self.assertEqual((Config.LANGUAGE, self.dlg._lang_opt.get(), self.popups()), ("zh_TW", "繁體中文", []))

    def test_a_row_let_go_of_beside_the_list_is_not_taken(self):
        _, popup = self.open("_retry_opt")
        for event, x in (("<Button-1>", 2), ("<ButtonRelease-1>", -50)):
            popup._rows[0]._label.event_generate(event, x=x, y=2)
        self.assertEqual((self.popups(), Config.MAX_RETRIES), ([popup], 3))

    def test_a_click_beside_it_closes_it_and_nothing_else(self):
        """Closed as soon as the button went down, the release went to what was under the pointer: the other page."""
        self.open("_retry_opt")
        button = self.dlg._nav_buttons["About"]
        button._on_enter()  # the pointer is there
        for event in ("<Button-1>", "<ButtonRelease-1>"):
            button._canvas.event_generate(event, x=3, y=3)
            pump(self.app, timeout=0.05)
        self.assertEqual((self.popups(), self.dlg._active_tab, Config.MAX_RETRIES), ([], "Advanced", 3))

    def test_it_closes_with_the_focus_its_page_and_its_window(self):
        self.open("_retry_opt")
        self.app.focus_force()
        self.assertTrue(pump(self.app, lambda: not self.popups()))
        self.open("_retry_opt")
        self.dlg._show_tab("About")
        self.assertEqual(self.popups(), [])
        self.open("_retry_opt")
        errors = []
        with mock.patch.object(gui.App, "report_callback_exception", lambda app, *error: errors.append(error)):
            self.dlg._on_close()
            pump(self.app, timeout=0.05)
        self.assertEqual((errors, self.app.grab_current()), ([], None))

    def test_its_corners_show_what_is_behind_them(self):
        # A small one over the lower right corner of the queue box: only its first corner is still in there.
        popup, box = gui.Popup(self.app), self.app._listbox
        gui.ctk.CTkLabel(popup, text="", width=11, height=11).pack()
        popup.show(box.winfo_width() - 5, box.winfo_height() - 5, box)
        self.assertEqual([popup.winfo_width() % 2, popup.winfo_height() % 2], [0, 0])  # see Popup.needed_size()
        self.assertEqual(popup.cget("background_corner_colors"), [gui.Theme.BOX_BG] + [gui.Theme.BG] * 3)


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheGeneralPage(OpenSettings):
    """Settings → General has no explanations: the buttons of the interface styles say their names under the pointer."""

    def test_its_labels(self):
        for language, labels in (
            ("繁體中文", ["一般", "儲存", "儲存位置", "✓ 已自動儲存", "介面", "介面語言", "介面風格"]),
            ("English", ["General", "Storage", "Save Location", "✓ Auto-saved", "Interface", "Language", "Appearance"]),
        ):
            with self.subTest(language):
                self.dlg._on_language_change(language)
                self.assertEqual(self.labels(self.dlg._content_container), labels)
                self.dlg._apply_dir(tempfile.mkdtemp(dir=self.base))  # nor does it say more after a change
                self.assertEqual(self.labels(self.dlg._content_container), labels)

    def test_the_storage_buttons_are_one_size_and_their_text_is_level_with_the_title(self):
        def line(part):  # where the letters stand
            ascent = gui.font_info(part, "metrics", "-ascent")
            return part.winfo_rooty() + part.winfo_pixels(part.cget("borderwidth")) + ascent

        for language in ("繁體中文", "English"):
            with self.subTest(language):
                self.dlg._on_language_change(language)
                pump(self.app, timeout=0.05)
                (title,) = [
                    w
                    for w in self.walk(self.dlg._content_container)
                    if isinstance(w, gui.ctk.CTkLabel) and w.cget("text") == gui.t("label_download_dir")
                ]
                buttons = [w for w in self.walk(self.dlg._content_container) if isinstance(w, gui.ctk.CTkButton)]
                self.assertEqual(
                    [b.cget("text") for b in buttons], [gui.t("btn_browse"), gui.t("btn_open"), gui.t("btn_default")]
                )
                self.assertEqual({(b.winfo_width(), b.winfo_height()) for b in buttons}, {(72, 30)})
                self.assertEqual({line(b._text_label) for b in buttons}, {line(title._label)})

    def test_the_titles_of_the_interface_settings_are_level_with_their_controls(self):
        def line(part, row):  # where the letters stand, from the top of their row
            ascent = gui.font_info(part, "metrics", "-ascent")
            return part.winfo_rooty() - row.winfo_rooty() + part.winfo_pixels(part.cget("borderwidth")) + ascent

        for language in ("繁體中文", "English"):
            with self.subTest(language):
                self.dlg._on_language_change(language)
                pump(self.app, timeout=0.05)
                labels = [w for w in self.walk(self.dlg._content_container) if isinstance(w, gui.ctk.CTkLabel)]
                (of_language,), (of_style,) = (
                    [w for w in labels if w.cget("text") == gui.t(key)] for key in ("label_language", "label_style")
                )
                language_row, style_row = of_language.master.master, of_style.master.master
                value = line(self.dlg._lang_opt._text_label, language_row)
                self.assertEqual(
                    (line(of_language._label, language_row), line(of_style._label, style_row)), (value, value)
                )  # the icons of the styles: their title moves alike
                self.assertEqual(language_row.winfo_height(), style_row.winfo_height())

    def labels(self, widget):
        own = [widget.cget("text")] if isinstance(widget, gui.ctk.CTkLabel) else []
        return own + [text for child in widget.winfo_children() for text in self.labels(child)]

    def test_the_names_of_the_styles_come_up_under_the_pointer(self):
        for language, names in (
            ("繁體中文", ("系統預設", "淺色", "深色")),
            ("English", ("System Default", "Light", "Dark")),
        ):
            self.dlg._on_language_change(language)
            pump(self.app, timeout=0.05)
            switch = self.dlg._style_switch
            for style, name in zip(Config.SUPPORTED_STYLES, names):
                with self.subTest(name):
                    field, icon = switch._fields[style]
                    icon.event_generate("<Enter>")
                    self.assertTrue(pump(self.app, lambda switch=switch, style=style: switch._tip_style == style))
                    (tip,) = self.popups()  # the one before it is gone
                    self.assertEqual(self.labels(tip), [name])
                    self.assert_round_and_inside_the_window(tip)
                    self.assertLessEqual(tip.winfo_rooty() + tip.winfo_height(), switch.winfo_rooty())
                    icon.event_generate("<Leave>")  # to the field around the icon: it stays
                    field._canvas.event_generate("<Enter>")
                    pump(self.app, timeout=0.05)
                    self.assertEqual(self.popups(), [tip])
            field._canvas.event_generate("<Leave>")
            self.assertTrue(pump(self.app, lambda: not self.popups()))

    def test_no_name_is_left_over_or_comes_late(self):
        for shown in (True, False):  # before and after the name came up
            with self.subTest(shown=shown):
                self.dlg._show_tab("General")
                switch = self.dlg._style_switch
                switch._fields["dark"][1].event_generate("<Enter>")
                if shown:
                    self.assertTrue(pump(self.app, self.popups))
                self.dlg._show_tab("About")
                pump(self.app, timeout=switch._TIP_DELAY / 1000 + 0.1)
                self.assertEqual(self.popups(), [])
                self.assertNotIn(switch, switch.master.children.values())  # tkinter has let go of it


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheAdvancedAndAboutPages(OpenSettings):
    """Settings → Advanced and About: explanations beside menus, values beside titles."""

    NOTES = ("desc_max_retries", "desc_container_format", "desc_other_sites_browser")

    def rows(self):
        return [w for w in self.walk(self.dlg._content_container) if hasattr(w, "title_label")]

    def test_about_says_missing_for_an_ffmpeg_outside_the_project_folder(self):
        os.remove(Config.FFMPEG_EXE)
        system = os.path.join(tempfile.mkdtemp(prefix="sysbin_", dir=SANDBOX), "ffmpeg")
        open(system, "w").close()
        with mock.patch.object(Config, "FFMPEG_EXE", system):  # where dependencies.py points it then
            self.dlg._show_tab("About")
            values = [row.grid_slaves(row=0, column=1)[0].cget("text") for row in self.rows()]
        self.assertEqual(values[2], gui.t("badge_missing"))

    def test_the_values_of_about_are_on_the_line_of_their_titles(self):
        def line(part):  # where the letters stand
            ascent = gui.font_info(part, "metrics", "-ascent")
            return part.winfo_rooty() + part.winfo_pixels(part.cget("borderwidth")) + ascent

        for language in ("繁體中文", "English"):
            with self.subTest(language):
                self.dlg._on_language_change(language)
                self.dlg._show_tab("About")
                pump(self.app, timeout=0.05)
                self.assertEqual(len(self.rows()), 4)
                for row in self.rows():
                    (value,) = row.grid_slaves(row=0, column=1)
                    self.assertEqual(line(value._label), line(row.title_label._label))

    def test_no_explanation_is_cut_off_in_a_narrow_window(self):
        """One that did not fit beside its menu ran under it."""
        self.dlg._show_tab("Advanced")
        for language in ("繁體中文", "English"):
            self.dlg._on_language_change(language)
            for width in (820, 720, 820):  # and on one line again
                with self.subTest(language, width=width):
                    self.dlg.geometry(f"{width}x680")
                    self.assertTrue(pump(self.app, lambda width=width: self.dlg.winfo_width() == width))
                    pump(self.app, timeout=0.2)
                    notes = [row.title_label.master.winfo_children()[1] for row in self.rows()]
                    for row, note, key in zip(self.rows(), notes, self.NOTES, strict=True):
                        (control,) = row.grid_slaves(row=0, column=1)
                        self.assertLessEqual(note._label.winfo_reqwidth(), note.winfo_width())  # whole
                        self.assertLessEqual(note.winfo_rootx() + note.winfo_width(), control.winfo_rootx())
                        self.assertEqual("".join(note.cget("text").split()), "".join(gui.t(key).split()))
                    if width == 720 or language == "繁體中文":  # the longest: on two lines only where it must be
                        self.assertEqual("\n" in notes[-1].cget("text"), width == 720)

    def test_where_an_explanation_breaks(self):
        label = gui.tk.Label(self.dlg, font=(gui.Theme.family, -11))
        for language in ("繁體中文", "English"):
            self.dlg._on_language_change(language)
            for key in self.NOTES:
                for width in range(120, 460, 5):
                    with self.subTest(key, language=language, width=width):
                        lines = gui.break_lines(gui.t(key), label, width).split("\n")
                        for line in lines:
                            self.assertLessEqual(gui.font_info(label, "measure", line), width, line)
                            self.assertNotIn(line[0], "，。、；：？！）」』】》", lines)
                            self.assertNotIn(line[-1], "（「『【《", lines)
                        self.assertNotEqual(lines[0], "X")  # Tk's own wrapping left it alone there
                        if language == "English":  # no word is taken apart
                            self.assertEqual(" ".join(lines).split(), gui.t(key).split())


class TestSettingsGuiComprehensive(unittest.TestCase):
    """Exhaustive GUI validation: tab navigation, language, directory inputs, and dialogs."""

    def setUp(self):
        self.base = new_base()
        self.app = None

    def tearDown(self):
        if self.app is not None:
            force_close_app(self.app)
            self.app = None
        reset_shutdown()
        if os.path.exists(self.base):
            shutil.rmtree(self.base, ignore_errors=True)

    def test_repeated_tab_navigation(self):
        """Repeatedly cycle between General, Advanced, About tabs 30 times."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window
        self.assertIsNotNone(dlg)

        tabs = ["General", "Advanced", "About"]
        for _ in range(10):
            for t_name in tabs:
                dlg._show_tab(t_name)
                pump(app, timeout=0.02)
                self.assertEqual(dlg._active_tab, t_name)
                # Verify active button styling
                for btn_key, btn in dlg._nav_buttons.items():
                    if btn_key == t_name:
                        self.assertEqual(btn.cget("fg_color"), gui.Theme.HOVER)
                    else:
                        self.assertEqual(btn.cget("fg_color"), "transparent")
        dlg.destroy()

    def test_a_click_on_the_tab_on_display_leaves_it_as_it_is(self):
        """The page was taken down and built anew on each click: for a quarter of a second it was seen half built, and
        the buttons blinked."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)
        app._on_settings()
        dlg = app._settings_window
        for key in ("General", "Advanced", "About", "General"):
            dlg._nav_buttons[key].invoke()
            pump(app, timeout=0.05)
            page = dlg._content_container
            built = page.winfo_children()
            self.assertEqual(dlg._page_area.winfo_children(), [page])  # the page before it is gone
            dlg._nav_buttons[key].invoke()
            pump(app, timeout=0.05)
            self.assertIs(dlg._content_container, page)
            self.assertEqual(page.winfo_children(), built)
        # A folder typed into it is applied by that click, as before, and another language does build the page anew.
        typed = os.path.join(self.base, "typed")
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, typed)
        dlg._nav_buttons["General"].invoke()
        self.assertEqual((Config.DOWNLOAD_DIR, dlg._content_container), (typed, page))
        dlg._on_language_change("繁體中文")
        self.assertEqual(dlg._content_container.winfo_children()[0].cget("text"), "一般")
        self.assertEqual(dlg._page_area.winfo_children(), [dlg._content_container])

    def test_directory_operations_repeated(self):
        """Test directory manual entry, Enter/FocusOut, Reset, and pending commit on close."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window

        # 1. Multiple valid custom directory paths entered manually
        for i in range(5):
            custom_path = os.path.join(self.base, f"custom_folder_{i}")
            dlg._dir_entry.delete(0, "end")
            dlg._dir_entry.insert(0, custom_path)
            dlg._on_save()
            pump(app, timeout=0.05)
            self.assertEqual(Config.DOWNLOAD_DIR, os.path.abspath(custom_path))
            self.assertTrue(os.path.isdir(custom_path))
            with open(Config.SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["download_dir"], os.path.abspath(custom_path))

        # 2. Reset button restores Config.BASE_PATH
        dlg._on_reset()
        pump(app, timeout=0.05)
        self.assertEqual(Config.DOWNLOAD_DIR, os.path.abspath(Config.BASE_PATH))
        self.assertEqual(dlg._dir_entry.get(), os.path.abspath(Config.BASE_PATH))

        # 3. Pending uncommitted text in entry is saved when closing window
        pending_path = os.path.join(self.base, "pending_saved_on_close")
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, pending_path)
        # Note: we do NOT call _on_save(), directly trigger _on_close()
        dlg._on_close()
        pump(app, timeout=0.1)
        self.assertEqual(Config.DOWNLOAD_DIR, os.path.abspath(pending_path))
        self.assertTrue(os.path.isdir(pending_path))

        # 4. Busy guard: cannot change download dir while downloading
        app._on_settings()
        pump(app, timeout=0.2)
        dlg2 = app._settings_window
        app._is_downloading = True

        blocked_path = os.path.join(self.base, "should_be_blocked")
        with mock.patch(
            "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
        ) as m_box:
            dlg2._apply_dir(blocked_path)
            self.assertTrue(m_box.called)
            self.assertEqual(Config.DOWNLOAD_DIR, os.path.abspath(pending_path))

        app._is_downloading = False
        dlg2.destroy()

    def test_language_repeated_toggle_and_live_update(self):
        """Repeatedly toggle language 20 times and verify all widgets update immediately."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window

        languages = ["繁體中文", "English"]
        for _ in range(10):
            for opt_text in languages:
                dlg._on_language_change(opt_text)
                pump(app, timeout=0.05)

                expected_code = "zh_TW" if opt_text == "繁體中文" else "en"
                self.assertEqual(Config.LANGUAGE, expected_code)

                # Verify window and button labels in both windows
                if expected_code == "zh_TW":
                    self.assertEqual(dlg.title(), "設定")
                    self.assertEqual(dlg._sidebar_header_lbl.cget("text"), "設定")
                    self.assertEqual(dlg._nav_buttons["General"].cget("text"), "一般")
                    self.assertEqual(app._start_btn.cget("text"), "開始下載")
                    self.assertEqual(app._clear_btn.cget("text"), "清空清單")
                else:
                    self.assertEqual(dlg.title(), "Settings")
                    self.assertEqual(dlg._sidebar_header_lbl.cget("text"), "SETTINGS")
                    self.assertEqual(dlg._nav_buttons["General"].cget("text"), "General")
                    self.assertEqual(app._start_btn.cget("text"), "Download")
                    self.assertEqual(app._clear_btn.cget("text"), "Clear List")

        dlg.destroy()

    def test_retries_and_format_rapid_changes(self):
        """Test repeated option menu changes for max retries and container format."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window
        dlg._show_tab("Advanced")
        pump(app, timeout=0.1)

        # Verify in-memory config and settings.json persist correctly under repeated retry count changes
        for val in ["1", "2", "3", "5", "2", "1", "5"]:
            dlg._on_retry_change(val)
            self.assertEqual(Config.MAX_RETRIES, int(val))
            with open(Config.SETTINGS_FILE, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["max_retries"], int(val))

        # Verify format setting and persistence under repeated container format changes
        self.assertEqual(list(dlg._fmt_opt.cget("values")), list(Config.SUPPORTED_FORMATS))
        for fmt in ["mp4", "mkv", "mp4", "mkv"]:
            dlg._on_format_change(fmt)
            self.assertEqual(Config.MERGE_FORMAT, fmt)
            with open(Config.SETTINGS_FILE, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["merge_format"], fmt)

        # Busy protection during download (also restores option menu displayed values)
        app._is_downloading = True
        with mock.patch(
            "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
        ) as m_box:
            dlg._retry_opt.set("3")
            dlg._on_retry_change("3")
            self.assertTrue(m_box.called)
            self.assertEqual(Config.MAX_RETRIES, 5)
            self.assertEqual(dlg._retry_opt.get(), "5")

            dlg._fmt_opt.set("mp4")
            dlg._on_format_change("mp4")
            self.assertTrue(m_box.called)
            self.assertEqual(Config.MERGE_FORMAT, "mkv")
            self.assertEqual(dlg._fmt_opt.get(), "mkv")

        # Also check General tab _dir_entry restoration on busy rejection and no duplicate popup on close
        dlg._show_tab("General")
        pump(app, timeout=0.05)
        with mock.patch(
            "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
        ) as m_box2:
            dlg._dir_entry.delete(0, "end")
            dlg._dir_entry.insert(0, os.path.join(self.base, "dirty_while_busy"))
            dlg._on_save()
            self.assertEqual(m_box2.call_count, 1)
            self.assertEqual(dlg._dir_entry.get(), Config.DOWNLOAD_DIR)
            # Closing while downloading must not trigger another popup
            dlg._on_close()
            self.assertEqual(m_box2.call_count, 1)

        app._is_downloading = False

    def test_storage_buttons_focus_out_and_error_recovery(self):
        """Test Open button, relative paths, FocusOut no-op vs save, and error recovery without duplicate popups."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window

        # 1. Relative path resolves inside Config.BASE_PATH (never leaks into process cwd).
        #    Losing focus alone must not create the folder (see tests/test_download_folder.py); Enter does.
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, "rel_subfolder/videos")
        dlg._on_focus_out()
        expected_rel = os.path.join(self.base, "rel_subfolder", "videos")
        self.assertFalse(os.path.exists(expected_rel))
        dlg._on_save()
        self.assertEqual(Config.DOWNLOAD_DIR, expected_rel)
        self.assertTrue(os.path.isdir(expected_rel))
        self.assertEqual(dlg._dir_entry.get(), expected_rel)

        # 2. FocusOut when path is unchanged (or only padded with spaces) does not spam or error
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, f"   {expected_rel}   ")
        app._is_downloading = True
        with mock.patch("inamber.gui.CustomMessageBox.show", autospec=True) as m_busy:
            dlg._on_focus_out()
            self.assertFalse(m_busy.called)
            self.assertEqual(dlg._dir_entry.get(), expected_rel)
        app._is_downloading = False

        # 3. Uncreatable path (e.g., file exists at path) shows error once and reverts entry to valid DOWNLOAD_DIR
        blocker_file = os.path.join(self.base, "blocker_file")
        with open(blocker_file, "w", encoding="utf-8") as f:
            f.write("not a dir")
        impossible_dir = os.path.join(blocker_file, "sub")

        with mock.patch(
            "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
        ) as m_err:
            dlg._dir_entry.delete(0, "end")
            dlg._dir_entry.insert(0, impossible_dir)
            dlg._on_save()
            self.assertEqual(m_err.call_count, 1)
            self.assertEqual(Config.DOWNLOAD_DIR, expected_rel)
            self.assertEqual(dlg._dir_entry.get(), expected_rel)
            # Subsequent FocusOut or tab switch must NOT re-trigger the error dialog
            dlg._on_focus_out()
            dlg._show_tab("Advanced")
            dlg._show_tab("General")
            self.assertEqual(m_err.call_count, 1)

        # 4. Open folder button commits pending directory and invokes xdg-open
        open_target = os.path.join(self.base, "open_btn_dir")
        dlg._dir_entry.delete(0, "end")
        dlg._dir_entry.insert(0, open_target)
        with mock.patch("inamber.gui.subprocess.Popen") as m_popen:
            m_popen.return_value.wait.return_value = 0  # it opened: the thread that waits for it has nothing to say
            dlg._on_open_folder()
            self.assertEqual(Config.DOWNLOAD_DIR, open_target)
            self.assertTrue(os.path.isdir(open_target))
            self.assertTrue(m_popen.called)
            self.assertEqual(m_popen.call_args[0][0], ["xdg-open", open_target])

        # 5. Browse button while downloading is rejected immediately without opening chooser
        app._is_downloading = True
        with (
            mock.patch(
                "inamber.gui.CustomMessageBox.show", autospec=True, side_effect=lambda s: (s.destroy(), True)[1]
            ) as m_busy2,
            mock.patch("inamber.gui.filedialog.askdirectory") as m_ask,
        ):
            dlg._on_browse()
            self.assertEqual(m_busy2.call_count, 1)
            self.assertFalse(m_ask.called)
        app._is_downloading = False
        dlg.destroy()

    def test_all_options_end_to_end_with_downloads(self):
        """End-to-end test: verify every Max Retries (1, 2, 3, 5), Format (mp4, mkv), and Save Location in real download runs."""
        self.app = app = gui.App()
        pump(app, lambda: app._start_btn.cget("state") == "normal", 10)

        app._on_settings()
        pump(app, timeout=0.2)
        dlg = app._settings_window

        # Test each retry count (1, 2, 3, 5) with a flaky URL -> verify exact number of yt-dlp attempts
        dlg._show_tab("Advanced")
        pump(app, timeout=0.1)
        for retry_str in ["1", "2", "3", "5"]:
            dlg._on_retry_change(retry_str)
            before_calls = len(read_calls(self.base))
            app._on_clear_list()
            app._listbox.insert("end", f"https://x.com/flaky/status/{retry_str}00\n")
            app._refresh_count()
            app._on_start_download()
            self.assertTrue(pump(app, lambda: not app._is_downloading, 15))
            after_calls = read_calls(self.base)[before_calls:]
            self.assertEqual(len(after_calls), int(retry_str), f"Expected {retry_str} attempts, got {len(after_calls)}")

        # Test each container format (mp4, mkv) + uncommitted pending dir in Settings committed on Download start
        for n, fmt in enumerate(Config.SUPPORTED_FORMATS):
            dlg._show_tab("Advanced")
            pump(app, timeout=0.05)
            dlg._on_format_change(fmt)

            dlg._show_tab("General")
            pump(app, timeout=0.05)
            fmt_dir = os.path.join(self.base, f"out_{fmt}")
            dlg._dir_entry.delete(0, "end")
            dlg._dir_entry.insert(0, fmt_dir)
            # Do NOT press Enter in Settings; click Start Download directly on main window
            before_calls = len(read_calls(self.base))
            app._on_clear_list()
            app._listbox.insert("end", f"https://x.com/ok/status/99{n}\n")  # a post id is digits only
            app._refresh_count()
            app._on_start_download()
            self.assertTrue(pump(app, lambda: not app._is_downloading, 15))

            self.assertEqual(Config.DOWNLOAD_DIR, fmt_dir)
            new_calls = read_calls(self.base)[before_calls:]
            self.assertEqual(len(new_calls), 1)
            args = new_calls[0].split()
            self.assertEqual(args[args.index("--merge-output-format") + 1], fmt)
            self.assertEqual(args[args.index("--remux-video") + 1], fmt)
            self.assertEqual(args[args.index("-P") + 1], fmt_dir)

        dlg.destroy()


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestAClosedSettingsWindowIsFreed(unittest.TestCase):
    """CustomTkinter binds handlers to every widget (bind_all) and never removes them: a click handler for each window,
    wheel and Shift handlers for each scrollable frame. Every Settings window that was closed stayed in memory (about
    80 KB each), and every click or wheel step ran the handlers of all of them (10 ms per wheel step after 450)."""

    GLOBAL = (
        "<Button-1>",
        "<Button-4>",
        "<Button-5>",
        "<KeyPress-Shift_L>",
        "<KeyPress-Shift_R>",
        "<KeyRelease-Shift_L>",
        "<KeyRelease-Shift_R>",
    )

    def setUp(self):
        self.base = new_base()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.app = gui.App()
        self.addCleanup(force_close_app, self.app)

    def handlers(self):
        return {seq: len([line for line in self.app.bind_all(seq).split("\n") if line.strip()]) for seq in self.GLOBAL}

    def test_closing_it_removes_its_handlers_and_frees_it(self):
        import gc
        import weakref

        at_start = self.handlers()
        windows = []
        for _ in range(3):
            self.app._on_settings()
            pump(self.app, timeout=0.05)
            windows.append(weakref.ref(self.app._settings_window))
            self.assertEqual(self.handlers(), {seq: n + 1 for seq, n in at_start.items()})  # its own, still bound
            self.app._settings_window._on_close()
            pump(self.app, timeout=0.05)
            self.assertEqual(self.handlers(), at_start)
        gc.collect()
        self.assertEqual([window() for window in windows[:-1]], [None, None])  # the last one: App._settings_window

    def test_closing_the_app_with_the_window_open_raises_nothing(self):
        # Closing the app destroys the open window first: what the window takes back must not be deleted twice (that
        # stopped the root's destroy half way, and tkinter went on using the dead window as its default).
        import customtkinter as ctk

        self.app._on_settings()
        pump(self.app, timeout=0.05)
        errors, real = [], ctk.CTk.destroy

        def destroy(window):
            try:
                real(window)
            except Exception as e:
                errors.append(e)
                raise

        with mock.patch.object(ctk.CTk, "destroy", destroy):
            self.app._on_closing(confirm=False)
        self.assertEqual(errors, [])

    def test_a_closed_message_box_or_log_window_is_freed_too(self):
        # CustomTkinter also kept every window it made in its DPI table, for good, and left each one's click handler.
        import gc
        import weakref

        at_start = self.handlers()
        box = gui.CustomMessageBox(self.app, "T", "A message.")
        pump(self.app, timeout=0.05)
        closed = [weakref.ref(box)]
        box._on_yes()
        del box
        self.app._on_expand_log()
        pump(self.app, timeout=0.05)
        closed.append(weakref.ref(self.app._log_window))
        self.app.tk.eval(self.app._log_window.protocol("WM_DELETE_WINDOW"))  # its [X]
        pump(self.app, timeout=0.05)
        gc.collect()
        self.assertEqual([window() for window in closed], [None, None])
        self.assertEqual(self.handlers(), at_start)  # their click handlers too


class TestSettingsSaveFailure(Base):
    """settings.json could fail to save silently while the settings dialog still said "✓ Auto-saved"."""

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_save_settings_reports_a_failure(self):
        self.assertTrue(Config.save_settings())
        os.chmod(self.base, 0o555)  # read-only project folder
        self.addCleanup(os.chmod, self.base, 0o755)
        self.assertFalse(Config.save_settings())

    @unittest.skipUnless(HAS_DISPLAY, "needs a display")
    def test_the_settings_dialog_shows_it(self):
        from inamber import gui
        from inamber.translations import t

        self.install_fake_tools()
        app = gui.App()
        self.addCleanup(close_app, app)
        app._on_settings()
        dialog = app._settings_window
        target = tempfile.mkdtemp(prefix="target_", dir=SANDBOX)
        with (
            mock.patch.object(Config, "save_settings", return_value=False),
            self.assertLogs("inamber", "ERROR") as logs,
        ):
            dialog._apply_dir(target)
        self.assertEqual(dialog._status_lbl.cget("text"), t("status_save_failed"))
        self.assertIn("Cannot save", logs.output[0])
        self.assertEqual(Config.DOWNLOAD_DIR, target)  # still used until the app is closed

    @unittest.skipUnless(HAS_DISPLAY, "needs a display")
    def test_the_failure_stays_on_the_general_tab_until_a_save_works(self):
        from inamber import gui
        from inamber.translations import t

        self.install_fake_tools()
        app = gui.App()
        self.addCleanup(close_app, app)
        app._on_settings()
        dialog = app._settings_window

        def status():
            return dialog._status_lbl.cget("text")

        with mock.patch.object(Config, "save_settings", return_value=False):
            dialog._show_tab("Advanced")
            dialog._on_format_change("mkv")  # fails while the line is not there
            dialog._show_tab("General")
            self.assertEqual(status(), t("status_save_failed"))
            dialog._on_language_change("zh_TW")  # builds the page again
            self.assertEqual(status(), t("status_save_failed"))
        dialog._show_tab("Advanced")
        dialog._show_tab("General")
        self.assertEqual(status(), t("status_save_failed"))  # nothing has been saved since
        dialog._on_style_change("light")
        self.assertEqual(status(), t("status_autosaved"))


class TestSettingsFileThatCannotBeUsed(Base):
    """load_settings() kept the defaults without a word, and the next change overwrote the file."""

    def write(self, content: str):
        with open(Config.SETTINGS_FILE, "w") as f:
            f.write(content)

    def test_the_reason_is_kept_until_a_file_can_be_used(self):
        cases = (("{", "JSONDecodeError"), ("x" * 65537, "larger than 64 KiB"), ("[]", "not a JSON object"))
        for content, reason in cases:
            with self.subTest(reason):
                self.write(content)
                Config.load_settings()
                self.assertIn(reason, Config.SETTINGS_PROBLEM)
        self.write("{}")
        Config.load_settings()
        self.assertIsNone(Config.SETTINGS_PROBLEM)

    @unittest.skipUnless(HAS_DISPLAY, "needs a display")
    def test_the_app_starts_and_logs_it(self):
        self.install_fake_tools()
        self.write("{")
        no_update = mock.patch("inamber.dependencies.EnvManager.update_yt_dlp")
        with no_update, self.assertLogs("inamber", "WARNING") as logs:
            app = gui.App()
        self.addCleanup(force_close_app, app)
        self.assertTrue(any("JSONDecodeError" in line for line in logs.output), logs.output)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestOpenFolderFailuresAreLogged(Base):
    """The "Open" button did nothing, without a word, when the folder could not be made or opened."""

    def open(self, **popen):
        window = mock.Mock()  # _on_open_folder() uses the logger of the window and nothing else of it
        with mock.patch.object(gui.subprocess, "Popen", **popen):
            gui.SettingsDialog._on_open_folder(window)
        return window._logger

    def test_xdg_open_cannot_be_started(self):
        logger = self.open(side_effect=FileNotFoundError("no xdg-open"))
        self.assertIn("no xdg-open", str(logger.error.call_args))

    def test_xdg_open_fails(self):
        process = mock.Mock()
        process.wait.return_value = 3
        logger = self.open(return_value=process)
        end = time.time() + 5
        while not logger.warning.called and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(logger.warning.call_args.args[1:], (Config.DOWNLOAD_DIR, 3))

    def test_the_folder_cannot_be_made(self):
        blocker = os.path.join(self.base, "a file")
        open(blocker, "w").close()
        Config.DOWNLOAD_DIR = os.path.join(blocker, "sub")
        popen = mock.Mock()
        logger = self.open(new=popen)
        self.assertEqual(logger.error.call_args.args[1], Config.DOWNLOAD_DIR)
        popen.assert_not_called()


class TestStaleSettingsTempFiles(Base):
    """A save that was killed between writing its temp file and renaming it left settings.json.<hex>.tmp
    behind for good: nothing ever removed it, so one piled up next to the program per killed save."""

    def temp_file(self, name=None, age=3600.0, folder=None):
        path = os.path.join(folder or self.base, name or f"settings.json.{uuid.uuid4().hex}.tmp")
        with open(path, "w") as f:
            f.write("{")
        mtime = time.time() - age
        os.utime(path, (mtime, mtime))
        return path

    def test_a_save_killed_before_the_rename_is_cleaned_up_at_the_next_start(self):
        # The real thing: SIGKILL arrives right before the temp file would replace settings.json.
        child = textwrap.dedent(f"""\
            import os, signal, sys
            sys.path.insert(0, {PROJECT!r})
            from inamber import file_utils
            from inamber.config import Config
            Config.SETTINGS_FILE = {Config.SETTINGS_FILE!r}
            file_utils.os.replace = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
            Config.save_settings()
        """)
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child], capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        leftovers = [n for n in os.listdir(self.base) if n.endswith(".tmp")]
        self.assertEqual(len(leftovers), 1, leftovers)  # the premise: a killed save does leave one
        self.assertFalse(os.path.exists(Config.SETTINGS_FILE))
        old = time.time() - 3600  # ... and the next start comes later
        os.utime(os.path.join(self.base, leftovers[0]), (old, old))
        Config.load_settings()
        self.assertEqual([n for n in os.listdir(self.base) if n.endswith(".tmp")], [])

    def test_settings_still_load_and_the_leftovers_go(self):
        Config.MAX_RETRIES = 5
        self.assertTrue(Config.save_settings())
        stale = [self.temp_file() for _ in range(3)]
        Config.MAX_RETRIES = 1
        Config.load_settings()
        self.assertEqual(Config.MAX_RETRIES, 5)
        self.assertEqual([p for p in stale if os.path.exists(p)], [])
        self.assertTrue(os.path.exists(Config.SETTINGS_FILE))

    def test_a_save_that_is_running_right_now_is_left_alone(self):
        fresh = self.temp_file(age=0)  # e.g. a second instance starts mid-save
        Config.load_settings()
        self.assertTrue(os.path.exists(fresh))

    def test_only_the_temp_files_of_settings_json_are_removed(self):
        elsewhere = os.path.join(self.base, "precious.txt")
        with open(elsewhere, "w") as f:
            f.write("keep me")
        link = self.temp_file()  # replaced by a symlink with the same name
        os.remove(link)
        os.symlink(elsewhere, link)
        folder = os.path.join(self.base, f"settings.json.{uuid.uuid4().hex}.tmp")
        os.mkdir(folder)
        others = [
            self.temp_file("settings.json.bak"),
            self.temp_file("settings.json.tmp"),  # no id
            self.temp_file(f"settings.json.{'g' * 32}.tmp"),  # not hex
            self.temp_file(f"settings.json.{uuid.uuid4().hex}.tmp.old"),  # not ours
            self.temp_file(f"xsettings.json.{uuid.uuid4().hex}.tmp"),  # another file
            self.temp_file(f"download_queue.txt.{uuid.uuid4().hex}.tmp"),  # another file's temp file
        ]
        Config.load_settings()
        for path in others + [folder, elsewhere]:
            self.assertTrue(os.path.exists(path), path)
        self.assertTrue(os.path.islink(link))
        with open(elsewhere) as f:
            self.assertEqual(f.read(), "keep me")

    def test_a_symlinked_settings_file_is_handled_where_it_really_lives(self):
        real = os.path.join(self.base, "real")
        os.mkdir(real)
        Config.SETTINGS_FILE = os.path.join(self.base, "settings.json")
        os.symlink(os.path.join(real, "settings.json"), Config.SETTINGS_FILE)
        self.assertTrue(Config.save_settings())  # temp files are created next to the target
        stale = self.temp_file(folder=real)
        Config.load_settings()
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.islink(Config.SETTINGS_FILE))

    def test_a_missing_folder_is_not_an_error(self):
        Config.SETTINGS_FILE = os.path.join(self.base, "no-such-folder", "settings.json")
        Config.load_settings()


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TestMaxAttemptsSavedByHand(Base):
    """settings.json takes any Max Attempts from 1 to 10, the menu offered 1, 2, 3 and 5: a value set by hand (4) was
    shown, but was not in the list, and once another one was chosen it could not be chosen again."""

    def test_the_saved_value_is_one_of_the_choices(self):
        with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"max_retries": 4}, f)
        self.install_fake_tools()
        with mock.patch("inamber.dependencies.EnvManager.update_yt_dlp"):
            app = gui.App()
        self.addCleanup(lambda: app._on_closing(confirm=False))
        app._on_settings()
        dialog = app._settings_window
        dialog._show_tab("Advanced")
        self.assertEqual(dialog._retry_opt.get(), "4")
        self.assertEqual(list(dialog._retry_opt.cget("values")), ["1", "2", "3", "4", "5"])


class TestTheProjectFolderIsNotSavedAsAPath(Base):
    """Saving any setting (the language, say) wrote the default download folder, the project folder, as an absolute
    path. A copy of the project then downloaded into the original's folder without a word, and a renamed or moved one
    warned "drive not connected?" at every start and kept that dead path in settings.json (both measured)."""

    def saved_dir(self, base=None):
        with open(os.path.join(base or self.base, "settings.json"), encoding="utf-8") as f:
            return json.load(f)["download_dir"]

    def move_to(self, new_base, keep_old=True):
        """The project folder copied (or moved) to *new_base*, then started there."""
        (shutil.copytree if keep_old else shutil.move)(self.base, new_base)
        point_config_to(new_base)
        Config.load_settings()

    def test_the_project_folder_is_saved_as_the_default(self):
        Config.LANGUAGE = "zh_TW"
        self.assertTrue(Config.save_settings())
        self.assertEqual(self.saved_dir(), "")

    def test_a_copy_of_the_project_downloads_into_its_own_folder(self):
        Config.save_settings()
        copy = self.base + "-copy"
        self.move_to(copy)
        self.assertEqual(Config.DOWNLOAD_DIR, copy)

    def test_a_renamed_project_finds_its_folder(self):
        Config.save_settings()
        renamed = self.base + "-renamed"
        self.move_to(renamed, keep_old=False)
        self.assertEqual(Config.DOWNLOAD_DIR, renamed)
        self.assertIsNone(Config.MISSING_DOWNLOAD_DIR)  # no "drive not connected?" warning

    def test_a_settings_file_that_stored_the_project_folder_is_brought_up_to_date(self):
        with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"download_dir": self.base}, f)  # what earlier versions wrote
        Config.load_settings()
        Config.save_settings()
        self.assertEqual(self.saved_dir(), "")

    def test_another_folder_is_still_saved_as_it_is(self):
        videos = os.path.join(self.base, "videos")
        os.mkdir(videos)
        Config.DOWNLOAD_DIR = videos
        Config.save_settings()
        self.assertEqual(self.saved_dir(), videos)
        point_config_to(self.base)
        Config.load_settings()
        self.assertEqual(Config.DOWNLOAD_DIR, videos)


if __name__ == "__main__":
    unittest.main(verbosity=2)
