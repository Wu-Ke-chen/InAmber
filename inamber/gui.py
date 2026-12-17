"""InAmber GUI: a dark-themed desktop application built with CustomTkinter."""
import logging
import os
import platform
import queue
import signal
import subprocess
import sys
import threading
import tkinter as tk
import weakref
from tkinter import filedialog
from typing import ClassVar

import customtkinter as ctk

from . import __version__
from .config import Config
from .dependencies import BIN_SUFFIX, EnvManager
from .downloader import DownloadThread
from .file_utils import folder_name_problem, folder_problem, remove_stale_temp_files
from .sites import SITES, extract_urls
from .system import (
    LockManager,
    ProcessManager,
    QueueManager,
    atomic_write_lines,
    host_env,
    merge_unique,
    read_lines,
    rename_old_data_files,
    setup_logger,
)
from .translations import LANGUAGE_LABELS, LANGUAGE_OPTIONS, format_log_entry, t

# CustomTkinter keeps every window it made in this dict (window -> DPI) and never removes one: each closed Settings
# window, message box or log window stayed in memory with all its widgets. Weak keys let a closed window go.
ctk.ScalingTracker.window_dpi_scaling_dict = weakref.WeakKeyDictionary(ctk.ScalingTracker.window_dpi_scaling_dict)


# --- Theme & widget helpers (change the look in one place) ---
class Theme:
    BG = "#000000"
    BOX_BG = "#16181C"
    TEXT = "#FFFFFF"
    BORDER = "#2F3336"
    BTN_BG = "#16181C"
    BTN_HOVER = "#272C30"
    ACCENT = "#FFFFFF"
    ACCENT_HOVER = "#D9D9D9"
    ON_ACCENT = "#000000"           # text on the white accent button
    SIDEBAR_BG = "#0D0E10"          # settings sidebar and folder entry: darker than BOX_BG
    NAV_TEXT = "#A0A5AB"            # inactive item of the settings sidebar
    NAV_HOVER = "#1F2226"
    MUTED = "#888888"               # small grey text under a setting
    HINT = "#555555"                # the faint status line under the folder entry
    CORNER_RADIUS = 8

    FONT_CANDIDATES = (
        "Noto Sans CJK TC",
        "Noto Sans CJK SC",
        "Noto Sans CJK JP",
        "Source Han Sans TW",
        "Source Han Sans TC",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
        "Droid Sans Fallback",
    )
    family = "TkDefaultFont"

    @classmethod
    def resolve_fonts(cls):
        try:
            import tkinter.font as tkfont
            available = set(tkfont.families())
        except (tk.TclError, RuntimeError):         # the display, or no root window yet: Tk's default font stays
            return
        cls.family = next((f for f in cls.FONT_CANDIDATES if f in available), "TkDefaultFont")

    @classmethod
    def font(cls, size: int = 13, bold: bool = False) -> tuple:
        return (cls.family, size, "bold") if bold else (cls.family, size)


def outline_button(parent, text, command, width, height, size=13) -> ctk.CTkButton:
    return ctk.CTkButton(
        parent, text=text, width=width, height=height, font=Theme.font(size),
        fg_color=Theme.BTN_BG, hover_color=Theme.BTN_HOVER,
        border_color=Theme.BORDER, border_width=1, text_color=Theme.TEXT,
        corner_radius=Theme.CORNER_RADIUS,
        command=command,
    )


def option_menu(parent, values: list[str], current: str, command, width: int = 90) -> ctk.CTkOptionMenu:
    menu = ctk.CTkOptionMenu(
        parent, values=values, width=width, height=30,
        font=Theme.font(12), fg_color=Theme.BTN_BG, button_color=Theme.BORDER,
        button_hover_color=Theme.BTN_HOVER, dropdown_fg_color=Theme.BOX_BG,
        corner_radius=Theme.CORNER_RADIUS,
        command=command,
    )
    menu.set(current)
    return menu


def text_box(parent, **kwargs) -> ctk.CTkTextbox:
    return ctk.CTkTextbox(
        parent, font=Theme.font(),
        fg_color=Theme.BOX_BG, text_color=Theme.TEXT,
        border_color=Theme.BORDER, border_width=1,
        corner_radius=Theme.CORNER_RADIUS,
        activate_scrollbars=True, **kwargs,
    )


class ForgetsGlobalBindings:
    """Mixed into a CustomTkinter widget: destroyed, it takes back the handlers it bound to every widget (bind_all).

    CustomTkinter never does: each window binds one for clicks, each scrollable frame six for the wheel and Shift. So
    every closed Settings window stayed in memory (about 80 KB each), and every click or wheel step ran the handlers of
    all of them (a wheel step took 10 ms after 450 windows).
    """

    def bind_all(self, sequence=None, func=None, add=None):
        funcid = super().bind_all(sequence, func, add)
        if func is not None:
            # In __dict__ directly: CustomTkinter binds in its __init__, before a subclass could set an attribute.
            self.__dict__.setdefault("_bound_all", []).append((sequence, funcid))
        return funcid

    def destroy(self):
        for sequence, funcid in self.__dict__.pop("_bound_all", []):
            # Only this widget's handler, as tkinter 3.13's unbind(sequence, funcid) does: unbind_all() drops them all.
            prefix = f'if {{"[{funcid} '
            lines = str(self.tk.call("bind", "all", sequence)).split("\n")
            keep = "\n".join(line for line in lines if not line.startswith(prefix))
            self.tk.call("bind", "all", sequence, keep if keep.strip() else "")
            try:
                # On the root: since Python 3.13 bind_all() lists the command there, and closing the app would delete
                # it a second time and fail half way.
                self._root().deletecommand(funcid)
            except (tk.TclError, AttributeError):   # already deleted; an older tkinter lists none (None)
                pass
        super().destroy()


class ScrollableFrame(ForgetsGlobalBindings, ctk.CTkScrollableFrame):
    """CTkScrollableFrame that takes back its wheel and Shift handlers when it is destroyed."""


class ChildWindow(ForgetsGlobalBindings, ctk.CTkToplevel):
    """CTkToplevel that takes back its click handler when it is closed."""


def paste_over_selection(event, one_line: bool = False):
    """<<Paste>> of a tk.Text as on other desktops: the clipboard replaces the selected text (Tk on X11 pastes next to
    it). one_line: line breaks around the pasted text are dropped (a path copied from a terminal ends in one)."""
    widget = event.widget
    try:
        text = widget.clipboard_get()
    except tk.TclError:
        return "break"                      # nothing to paste: the selected text stays
    if one_line:
        text = text.strip("\r\n")
    if widget.tag_ranges("sel"):
        widget.delete("sel.first", "sel.last")
    widget.insert("insert", text)
    widget.see("insert")
    return "break"                          # Tk's own paste would insert it a second time


class PathEntry(ctk.CTkTextbox):
    """The one-line folder field: a tk.Text whose get() / insert() / delete() take tk.Entry's indices (0, "end").

    Tk 8.6's Entry counts a character outside the BMP (an emoji, 𠮷) as two and splits it when it is edited: one
    Backspace behind "😀" left garbage in the field, which Enter then created as a folder, and corrupted memory, which
    crashed the program a moment later. tk.Text keeps such a character whole.
    """

    def __init__(self, master, **kwargs):
        super().__init__(master, wrap="none", activate_scrollbars=False, **kwargs)
        # Keys that type a tab or a line break in tk.Text: in an Entry, Tab moves the focus and the others do nothing.
        self.bind("<Tab>", lambda e: self._textbox.event_generate("<<NextWindow>>") or "break")
        self.bind("<Control-i>", lambda e: "break")
        self.bind("<Control-o>", lambda e: "break")
        self.bind("<<Paste>>", lambda e: paste_over_selection(e, one_line=True))

    @staticmethod
    def _index(index) -> str:
        if index == "end":
            return "end-1c"                 # tk.Text always ends in a line break that is not part of the field
        return f"1.0+{index}c" if isinstance(index, int) else index

    def get(self, index1=0, index2="end") -> str:
        return super().get(self._index(index1), self._index(index2))

    def insert(self, index, text, tags=None):
        return super().insert(self._index(index), text, tags)

    def delete(self, index1, index2=None):
        return super().delete(self._index(index1), None if index2 is None else self._index(index2))

    def destroy(self):
        # CustomTkinter's text box reschedules a scrollbar check with after() for as long as it lives. Left pending, it
        # ran after the field was gone and called whatever command had taken its name (tkinter names them after object
        # ids, which Python reuses): in a stress test, a lambda of the next Settings window.
        mine = set(self._tclCommands or ())
        for after_id in self.tk.splitlist(self.tk.call("after", "info")):
            if str(self.tk.call("after", "info", after_id)[0]) in mine:
                self.tk.call("after", "cancel", after_id)
        super().destroy()


def _alive(widget) -> bool:
    """True if *widget* exists and was not destroyed (None counts as gone)."""
    return widget is not None and widget.winfo_exists()


# --- Log Handler for UI ---
class GUILogHandler(logging.Handler):
    """Intercepts logger records and colors them by level.

    Tk is not thread-safe: emit() may be called from any thread, so records are only
    queued here and written to the textboxes by drain(), which runs in the Tk main loop.
    """
    MAX_LINES = 1000
    KEEP_LINES = 900
    LEVEL_COLORS: ClassVar[dict[str, str]] = {
        "INFO": "#FFFFFF",
        "WARNING": "#FFD6A5",
        "ERROR": "#FFADAD",
        "CRITICAL": "#FFADAD",
        "DEBUG": "#9CA3AF",
    }

    def __init__(self, textbox: ctk.CTkTextbox):
        super().__init__()
        self.textboxes = [textbox]
        self._records: queue.SimpleQueue = queue.SimpleQueue()
        self._history: list[tuple] = []
        self._setup_tags(textbox)

    def _setup_tags(self, textbox: ctk.CTkTextbox):
        for level, color in self.LEVEL_COLORS.items():
            textbox.tag_config(level, foreground=color)

    def add_textbox(self, textbox: ctk.CTkTextbox):
        self._setup_tags(textbox)
        self.textboxes.append(textbox)
        self._write_items(textbox, self._render(self._history), replace=True)

    def remove_textbox(self, textbox: ctk.CTkTextbox):
        if textbox in self.textboxes:
            self.textboxes.remove(textbox)

    def emit(self, record):
        try:
            # A message that does not fit its arguments, or an argument that cannot be printed, fails here, in the
            # thread that logged it, reported the way logging does (handleError). Queued, it would fail in drain(), in
            # the Tk loop, and end that loop (_poll_ui).
            record.getMessage()
            exc_text = record.exc_text
            if not exc_text and record.exc_info:
                fmt = self.formatter or logging.Formatter()
                exc_text = fmt.formatException(record.exc_info)
            self._records.put((record.msg, record.args, exc_text, record.levelname))
        except Exception:  # noqa: BLE001 - logging's contract: a failure here goes to handleError(), not out of emit()
            self.handleError(record)

    @staticmethod
    def _render(records) -> list[tuple[str, str]]:
        """(text, level) lines for raw (msg, args, exc_text, level) records, in the active language."""
        return [(format_log_entry(msg, args, exc_text), level) for msg, args, exc_text, level in records]

    def _write_items(self, tb: ctk.CTkTextbox, items: list[tuple[str, str]], replace: bool = False):
        try:
            if not tb.winfo_exists():
                self.remove_textbox(tb)
                return
            tb.configure(state="normal")
            if replace:
                tb.delete("1.0", "end")
            for msg, level in items:
                tb.insert("end", msg + "\n", level)

            # Memory leak prevention: limit max lines (keep latest KEEP_LINES lines)
            # .index("end-1c") returns a string like "1005.0"
            current_lines = int(float(tb.index("end-1c")))
            if current_lines > self.MAX_LINES:
                tb.delete("1.0", f"{current_lines - self.KEEP_LINES}.0")

            tb.configure(state="disabled")
            tb.see("end")
        except tk.TclError:
            self.remove_textbox(tb)

    def drain(self, max_items: int = 500):
        """Must be called from the Tk main thread."""
        raw_items = []
        while len(raw_items) < max_items:
            try:
                raw_items.append(self._records.get_nowait())
            except queue.Empty:
                break
        if not raw_items:
            return

        self._history.extend(raw_items)
        if len(self._history) > self.MAX_LINES:
            self._history = self._history[-self.KEEP_LINES:]

        formatted = self._render(raw_items)
        for tb in list(self.textboxes):
            self._write_items(tb, formatted, replace=False)

    def refresh_language(self):
        """Re-renders all stored log records in the active language."""
        self.drain()
        formatted = self._render(self._history)
        for tb in list(self.textboxes):
            self._write_items(tb, formatted, replace=True)

    def clear(self):
        """Clears the log history and all attached textboxes."""
        self.drain()
        self._history.clear()
        for tb in list(self.textboxes):
            self._write_items(tb, [], replace=True)


# --- Dialog base ---
class _Dialog(ChildWindow):
    """Dark Toplevel centred on its parent. Modal dialogs grab the input as soon as the window is mapped."""
    _W, _H = 400, 200
    _MIN_SIZE: tuple[int, int] | None = None     # None: fixed size
    _GROWS = False                               # True: the content sets the height (never less than _H), width is fixed
    _MODAL = True
    _grab_id = None                              # the pending after() of _try_grab, while there is one

    def __init__(self, parent, title: str):
        super().__init__(parent)
        self.title(title)
        if self._GROWS:
            # No geometry() call: the window takes the size its content asks for, but not less than _W x _H.
            self.minsize(self._W, self._H)
            self.resizable(False, False)
        else:
            self.geometry(f"{self._W}x{self._H}")
            if self._MIN_SIZE:
                self.minsize(*self._MIN_SIZE)
            else:
                self.minsize(self._W, self._H)
                self.maxsize(self._W, self._H)
        self.configure(fg_color=Theme.BG)

        # A transient child of an unmapped parent is never shown by some window managers.
        if parent.winfo_viewable():
            self.transient(parent)

        parent.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self._W) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self._H) // 2
        self._x, self._y = max(x, 0), max(y, 0)
        self.geometry(f"+{self._x}+{self._y}")

        if self._MODAL:
            # grab_set() raises "grab failed: window not viewable" if called before the
            # window is mapped (common on X11), so retry until it succeeds.
            self._grab_id = self.after(0, self._try_grab)

    def _try_grab(self, attempts: int = 40):
        self._grab_id = None
        try:
            if not self.winfo_exists():
                return
            self.grab_set()
            self.focus_force()
        except tk.TclError:
            if attempts > 0:
                try:
                    self._grab_id = self.after(50, self._try_grab, attempts - 1)
                except tk.TclError:
                    pass   # The application was destroyed in the meantime.

    def destroy(self):
        if self._grab_id is not None:
            try:
                self.after_cancel(self._grab_id)
            except tk.TclError:
                pass
            self._grab_id = None
        super().destroy()


# --- Custom MessageBox ---
class CustomMessageBox(_Dialog):
    _GROWS = True       # a long message (a folder path in an error) needs more than 200 px
    _SCREEN_MARGIN = 60  # kept free below the window: desktop panels

    def __init__(self, parent, title, message, yes_no=False):
        super().__init__(parent, title)
        self.result = None

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=(0, 20))      # before the message: it gets the space it needs first

        if yes_no:
            outline_button(btn_frame, t("btn_yes"), self._on_yes, 80, 30).pack(side="left", padx=10)
            outline_button(btn_frame, t("btn_no"), self._on_no, 80, 30).pack(side="right", padx=10)
        else:
            outline_button(btn_frame, t("btn_ok"), self._on_yes, 80, 30).pack()

        self._show_message(message)
        self.protocol("WM_DELETE_WINDOW", self._on_no)

    def _show_message(self, message):
        """A message taller than the screen pushed the buttons below its bottom (a folder path of thousands of
        characters: 1850 px), and 100 KB of pasted text made X refuse the window, which ended the program. Such a
        message is shown in a box that scrolls, in a window of two thirds of the screen at most; only a message that
        cannot be very tall gets a label."""
        screen = self.winfo_screenheight()
        room = screen * 2 // 3
        label = None
        if len(message) <= 1500 and message.count("\n") <= 20:          # a few hundred px at most
            label = ctk.CTkLabel(
                self, text=message, font=Theme.font(), text_color=Theme.TEXT,
                wraplength=350, justify="center"
            )
            label.pack(expand=True, fill="both", padx=20, pady=(30, 10))
            self.update_idletasks()
            if self.winfo_reqheight() > room:                           # still too tall for this screen
                label.destroy()
                label = None
        if label is None:
            self.update_idletasks()                                     # the window without the message
            box = text_box(self, wrap="word", height=max(room - self.winfo_reqheight() - 40, 60))
            box.insert("1.0", message)
            box.configure(state="disabled")
            box.pack(expand=True, fill="both", padx=20, pady=(30, 10))
            self.update_idletasks()
        lowest = screen - self._SCREEN_MARGIN - self.winfo_reqheight()   # _Dialog centred it as 200 px tall
        if self._y > lowest:
            self.geometry(f"+{self._x}+{max(lowest, 0)}")

    def _on_yes(self):
        self.result = True
        self.destroy()

    def _on_no(self):
        self.result = False
        self.destroy()

    def show(self):
        self.wait_window()
        return self.result


# --- Settings Dialog ---
class SettingsDialog(_Dialog):
    _W, _H = 820, 520
    _MIN_SIZE = (720, 440)
    _MODAL = False

    def __init__(self, parent, logger: logging.Logger):
        super().__init__(parent, t("settings_title"))
        self._logger = logger
        self._active_tab = "General"
        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        self._applying_dir = False
        self._browsing = False
        self._dir_entry = None           # widgets of the General tab: there only while that tab is displayed
        self._status_lbl = None

        self.grid_columnconfigure(0, weight=0, minsize=140)
        self.grid_columnconfigure(1, weight=0, minsize=1)
        self.grid_columnconfigure(2, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_content_area()
        self._show_tab("General")

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.focus()

    def _on_close(self):
        self._commit_pending_dir()
        self.destroy()

    def _downloading(self) -> bool:
        return self.master._is_downloading

    def _set_dir_entry(self, text: str):
        """Shows *text* in the folder entry (only exists while the General tab is displayed)."""
        if _alive(self._dir_entry):
            self._dir_entry.delete(0, "end")
            self._dir_entry.insert(0, text)

    def _restore_dir_entry(self):
        self._set_dir_entry(Config.DOWNLOAD_DIR)

    def _set_option(self, name: str, value: str):
        """Puts *value* back into the option menu stored as self.<name> (if it is displayed)."""
        menu = getattr(self, name, None)
        if menu is not None and menu.winfo_exists():
            menu.set(value)

    def _save_settings(self) -> bool:
        """Config.save_settings(), reporting a failure (the change then lasts only until the app closes)."""
        if Config.save_settings():
            return True
        self._logger.error("Cannot save %s: the change lasts only until the app is closed.", Config.SETTINGS_FILE)
        return False

    def _refuse_while_downloading(self, message_key: str, undo) -> bool:
        """Settings must not change during a download: undo the edit, tell the user, return True."""
        if not self._downloading():
            return False
        undo()
        CustomMessageBox(self, t("dlg_notice"), t(message_key)).show()
        return True

    def _commit_pending_dir(self) -> bool:
        """Applies a folder that was typed but not confirmed yet. False if it was refused (the user has been told why):
        whatever was about to use the download folder must not go on with the old one."""
        if _alive(self._dir_entry):
            if self._downloading():
                self._restore_dir_entry()
                return True
            raw = self._dir_entry.get()
            target = Config.resolve_path(raw)
            if target != Config.DOWNLOAD_DIR:
                return self._apply_dir(raw)
        return True

    def _build_sidebar(self):
        sidebar = ctk.CTkFrame(self, width=140, corner_radius=0, fg_color=Theme.SIDEBAR_BG, border_width=0)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.pack_propagate(False)
        sidebar.grid_propagate(False)

        # 1px vertical divider separating sidebar and content area
        ctk.CTkFrame(self, width=1, corner_radius=0, fg_color=Theme.BORDER).grid(row=0, column=1, sticky="ns")

        self._sidebar_header_lbl = ctk.CTkLabel(
            sidebar, text=t("settings_sidebar_header"), font=Theme.font(22, bold=True),
            text_color=Theme.TEXT, anchor="w"
        )
        self._sidebar_header_lbl.pack(fill="x", padx=14, pady=(24, 18))

        for key in ("General", "Advanced", "About"):
            btn = ctk.CTkButton(
                sidebar, text=t(f"tab_{key.lower()}"), font=Theme.font(13),
                anchor="w", width=60, height=36, corner_radius=Theme.CORNER_RADIUS,
                fg_color="transparent", text_color=Theme.NAV_TEXT,
                hover_color=Theme.NAV_HOVER,
                command=lambda k=key: self._show_tab(k)
            )
            btn.pack(fill="x", padx=10, pady=2)
            self._nav_buttons[key] = btn

    def _build_content_area(self):
        self._content_container = ScrollableFrame(self, fg_color="transparent", corner_radius=0)
        self._content_container.grid(row=0, column=2, sticky="nsew", padx=28, pady=24)
        self._content_container.grid_columnconfigure(0, weight=1)

    def _add_page_header(self, title_key: str):
        ctk.CTkLabel(
            self._content_container, text=t(title_key),
            font=Theme.font(22, bold=True), text_color=Theme.TEXT, anchor="w"
        ).pack(fill="x", pady=(0, 20))

    def _add_section_card(self, section_key: str, bottom_pad: int = 16) -> ctk.CTkFrame:
        ctk.CTkLabel(
            self._content_container, text=t(section_key),
            font=Theme.font(13, bold=True), text_color=Theme.TEXT, anchor="w"
        ).pack(fill="x", pady=(0, 8))
        card = ctk.CTkFrame(
            self._content_container, fg_color=Theme.BOX_BG,
            border_width=1, border_color=Theme.BORDER, corner_radius=Theme.CORNER_RADIUS
        )
        card.pack(fill="x", pady=(0, bottom_pad))
        return card

    @staticmethod
    def _add_card_row(card: ctk.CTkFrame, title: str, subtitle: str = "", pady: int = 14) -> ctk.CTkFrame:
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=pady)
        row.grid_columnconfigure(0, weight=1)
        row.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(row, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(left, text=title, font=Theme.font(13, bold=True), text_color=Theme.TEXT, anchor="w").pack(anchor="w")
        if subtitle:
            ctk.CTkLabel(left, text=subtitle, font=Theme.font(11), text_color=Theme.MUTED, anchor="w").pack(anchor="w", pady=(2, 0))
        return row

    def _show_tab(self, tab_key: str):
        self._commit_pending_dir()
        self._active_tab = tab_key
        for k, btn in self._nav_buttons.items():
            active = (k == tab_key)
            btn.configure(
                fg_color=Theme.BOX_BG if active else "transparent",
                text_color=Theme.TEXT if active else Theme.NAV_TEXT,
                font=Theme.font(13, bold=active),
            )

        for child in self._content_container.winfo_children():
            child.destroy()

        renderers = {
            "General": self._render_general,
            "Advanced": self._render_advanced,
            "About": self._render_about,
        }
        if tab_key in renderers:
            renderers[tab_key]()

    def _render_general(self):
        self._add_page_header("tab_general")

        # Section 1: Storage
        storage_card = self._add_section_card("section_storage", bottom_pad=16)
        item_row = self._add_card_row(storage_card, t("label_download_dir"), t("desc_download_dir"))

        btn_row = ctk.CTkFrame(item_row, fg_color="transparent")
        btn_row.grid(row=0, column=1, sticky="e", padx=(10, 0))
        outline_button(btn_row, t("btn_browse"), self._on_browse, 72, 30, 11).pack(side="left", padx=(0, 6))
        outline_button(btn_row, t("btn_open"), self._on_open_folder, 64, 30, 11).pack(side="left", padx=(0, 6))
        outline_button(btn_row, t("btn_default"), self._on_reset, 70, 30, 11).pack(side="left")

        ctk.CTkFrame(storage_card, fg_color=Theme.BORDER, height=1).pack(fill="x", padx=16, pady=(0, 12))

        entry_frame = ctk.CTkFrame(storage_card, fg_color="transparent")
        entry_frame.pack(fill="x", padx=16, pady=(0, 14))
        entry_frame.grid_columnconfigure(0, weight=1)

        self._dir_entry = PathEntry(
            entry_frame, font=Theme.font(12),
            fg_color=Theme.SIDEBAR_BG, text_color=Theme.TEXT,
            border_color=Theme.BORDER, border_width=1, height=34,
            corner_radius=Theme.CORNER_RADIUS
        )
        self._dir_entry.grid(row=0, column=0, sticky="ew")
        self._dir_entry.insert(0, Config.DOWNLOAD_DIR)
        self._dir_entry.bind("<FocusOut>", lambda e: self._on_focus_out())
        self._dir_entry.bind("<Return>", lambda e: self._on_save() or "break")      # "break": no line break typed

        self._status_lbl = ctk.CTkLabel(
            storage_card, text=t("status_autosaved_default"),
            font=Theme.font(10), text_color=Theme.HINT, anchor="w"
        )
        self._status_lbl.pack(fill="x", padx=16, pady=(0, 12))

        # Section 2: Interface
        lang_card = self._add_section_card("section_interface", bottom_pad=12)
        lang_row = self._add_card_row(lang_card, t("label_language"), t("desc_language"))
        self._lang_opt = option_menu(
            lang_row, list(LANGUAGE_OPTIONS.keys()),
            LANGUAGE_LABELS.get(Config.LANGUAGE, "English"),
            self._on_language_change, width=120
        )
        self._lang_opt.grid(row=0, column=1, sticky="e")

    def _render_advanced(self):
        self._add_page_header("tab_advanced")

        card1 = self._add_section_card("section_network")
        row1 = self._add_card_row(card1, t("label_max_retries"), t("desc_max_retries"))
        # settings.json takes 1 to 10: a value set there by hand is one of the choices too, not just shown.
        self._retry_opt = option_menu(
            row1, [str(n) for n in sorted({1, 2, 3, 5, Config.MAX_RETRIES})], str(Config.MAX_RETRIES),
            self._on_retry_change, width=80
        )
        self._retry_opt.grid(row=0, column=1, sticky="e")

        card2 = self._add_section_card("section_media")
        row2 = self._add_card_row(card2, t("label_container_format"), t("desc_container_format"))
        self._fmt_opt = option_menu(
            row2, list(Config.SUPPORTED_FORMATS), Config.MERGE_FORMAT,
            self._on_format_change, width=90
        )
        self._fmt_opt.grid(row=0, column=1, sticky="e")

        card3 = self._add_section_card("section_login")
        row3 = self._add_card_row(card3, t("label_other_sites_browser"), t("desc_other_sites_browser"))
        self._browser_opt = option_menu(
            row3, [t("opt_off"), *Config.SUPPORTED_BROWSERS], Config.OTHER_SITES_BROWSER or t("opt_off"),
            self._on_other_sites_browser_change, width=110
        )
        self._browser_opt.grid(row=0, column=1, sticky="e")

    def _render_about(self):
        self._add_page_header("tab_about")
        card = self._add_section_card("section_env")

        rows = [
            (t("about_version_title"), __version__),
            (t("about_ytdlp_title"),
             t("badge_ready") if os.path.exists(Config.YT_DLP_EXE) else t("badge_missing")),
            (t("about_ffmpeg_title"),
             t("badge_ready") if os.path.exists(Config.FFMPEG_EXE) else t("badge_missing")),
            (t("about_env_title"),
             platform.system()),
        ]

        for i, (title, badge) in enumerate(rows):
            r = self._add_card_row(card, title, pady=14)
            ctk.CTkLabel(r, text=badge, font=Theme.font(12), text_color=Theme.TEXT, anchor="e").grid(row=0, column=1, sticky="e")
            if i < len(rows) - 1:
                ctk.CTkFrame(card, fg_color=Theme.BORDER, height=1).pack(fill="x", padx=16)

    def _apply_dir(self, raw_path: str, exact: bool = False) -> bool:
        """Makes *raw_path* the download folder; False if it was refused (with a message) or is being applied already.

        Typed text is expanded and trimmed like in a shell; a folder that was chosen (*exact*: Browse, Default) is a
        real path and is taken as it is, so a name that yt-dlp would change is refused below instead of being quietly
        replaced by its trimmed look-alike."""
        if self._applying_dir:
            return False
        self._applying_dir = True
        try:
            if self._refuse_while_downloading("msg_dir_change_busy", self._restore_dir_entry):
                return False
            path = os.path.abspath(raw_path) if exact else Config.resolve_path(raw_path)
            problem = folder_name_problem(path)          # before creating it: a refused name left an empty folder
            if not problem and not os.path.isdir(path):
                try:
                    os.makedirs(path, exist_ok=True)
                # RecursionError: makedirs() recurses once per missing folder, and a list of URLs pasted here by
                # mistake is a path of more than a thousand.
                except (OSError, ValueError, RecursionError) as e:
                    self._restore_dir_entry()
                    CustomMessageBox(self, t("dlg_error"), t("msg_dir_create_failed", error=e)).show()
                    return False
            problem = problem or folder_problem(path)
            if problem:
                # Anything accepted here is shown as "✓ Auto-saved" and would only fail later, URL by URL.
                self._restore_dir_entry()
                if problem[0] == "name":
                    shown = path.encode("utf-8", "replace").decode()      # a bad encoding cannot be displayed
                    message = t("msg_dir_bad_name", path=shown)
                else:
                    message = t("msg_dir_not_writable", error=problem[1])
                CustomMessageBox(self, t("dlg_error"), message).show()
                return False
            Config.DOWNLOAD_DIR = path
            Config.MISSING_DOWNLOAD_DIR = None        # an explicit choice replaces a folder that was missing
            saved = self._save_settings()
            self._set_dir_entry(path)
            if _alive(self._status_lbl):
                self._status_lbl.configure(text=t("status_autosaved_path", path=Config.DOWNLOAD_DIR) if saved
                                           else t("status_save_failed"))
            self._logger.info("Download folder set to: %s", Config.DOWNLOAD_DIR)
            return True
        finally:
            self._applying_dir = False

    def _on_browse(self):
        if self._browsing:
            return
        if self._refuse_while_downloading("msg_dir_change_busy", self._restore_dir_entry):
            return
        curr = (self._dir_entry.get().strip() if _alive(self._dir_entry) else "") or Config.DOWNLOAD_DIR
        initial = Config.resolve_path(curr)
        if not os.path.isdir(initial):
            initial = Config.DEFAULT_DOWNLOAD_DIR       # the project folder; installed with pip, the Downloads folder
            if not os.path.isdir(initial):              # which a pip install has not made yet
                initial = os.path.expanduser("~")
        self._browsing = True
        self.after(0, self._lock_chooser_field)          # runs in the chooser's own event loop, once it is made
        try:
            # Tk's own chooser: cancelling it returns an empty string or an empty tuple, so test for truth, not for "".
            chosen = filedialog.askdirectory(parent=self, initialdir=initial, title=t("dlg_select_dir"))
        finally:
            self._browsing = False
        if chosen and self.winfo_exists():
            self._apply_dir(chosen, exact=True)
            self.lift()
            self.focus()

    def _lock_chooser_field(self):
        """Tk's folder chooser shows the path in a ttk entry, which has the defect the folder field had: editing it next
        to an emoji crashed the program in a stress test. Without the TEntry bindings nothing can be typed into it (a
        new folder is typed into the folder field), while the chooser still writes the folder that is open into it."""
        try:
            entry = self.tk.globalgetvar("::tk::dialog::file::__tk_choosedir(ent)")
            self.tk.call("bindtags", entry,
                         [tag for tag in self.tk.splitlist(self.tk.call("bindtags", entry)) if tag != "TEntry"])
        except tk.TclError:
            pass                                # no such chooser (another Tk): it is left as it is

    def _on_reset(self):
        self._apply_dir(Config.DEFAULT_DOWNLOAD_DIR, exact=True)

    def _on_open_folder(self):
        if not self._commit_pending_dir():
            return                      # the folder typed was refused: do not show the old one as if it were it
        folder = Config.DOWNLOAD_DIR
        if not os.path.exists(folder):
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError:
                pass
        try:
            proc = subprocess.Popen(
                ["xdg-open", folder],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, env=host_env(),
            )
            threading.Thread(target=proc.wait, daemon=True).start()
        except OSError:
            pass

    def _on_focus_out(self):
        if self._browsing or self._applying_dir:
            return
        if _alive(self._dir_entry):
            raw = self._dir_entry.get()
            target = Config.resolve_path(raw)
            if target != Config.DOWNLOAD_DIR and not os.path.isdir(target):
                # Moving the focus (half-typed path, Alt+Tab) must not create folders: that left empty
                # folders behind and saved them as the download folder. A new folder is created by an
                # explicit action: Enter, Browse, closing the page, switching tabs or starting a download.
                if _alive(self._status_lbl):
                    self._status_lbl.configure(text=t("status_folder_pending"))
                return
            if target != Config.DOWNLOAD_DIR or not os.path.isdir(Config.DOWNLOAD_DIR):
                self._apply_dir(raw)
            elif raw != Config.DOWNLOAD_DIR:
                self._restore_dir_entry()

    def _on_save(self):
        if _alive(self._dir_entry):
            self._apply_dir(self._dir_entry.get())

    def _on_retry_change(self, value: str):
        if self._refuse_while_downloading(
                "msg_settings_busy", lambda: self._set_option("_retry_opt", str(Config.MAX_RETRIES))):
            return
        try:
            val = int(value)
            if 1 <= val <= 10:
                Config.MAX_RETRIES = val
                self._save_settings()
                self._logger.info("Max attempts set to: %d", Config.MAX_RETRIES)
        except ValueError:
            pass

    def _on_format_change(self, value: str):
        if self._refuse_while_downloading(
                "msg_settings_busy", lambda: self._set_option("_fmt_opt", Config.MERGE_FORMAT)):
            return
        if value in Config.SUPPORTED_FORMATS:
            Config.MERGE_FORMAT = value
            self._save_settings()
            self._logger.info("Merge format set to: %s", Config.MERGE_FORMAT)

    def _on_other_sites_browser_change(self, value: str):
        if self._refuse_while_downloading(
                "msg_settings_busy",
                lambda: self._set_option("_browser_opt", Config.OTHER_SITES_BROWSER or t("opt_off"))):
            return
        browser = "" if value == t("opt_off") else value
        if browser == "" or browser in Config.SUPPORTED_BROWSERS:
            Config.OTHER_SITES_BROWSER = browser
            self._save_settings()
            self._logger.info("Browser for other sites set to: %s", browser or "off")

    def _refresh_language(self):
        self.title(t("settings_title"))
        self._sidebar_header_lbl.configure(text=t("settings_sidebar_header"))
        for key, btn in self._nav_buttons.items():
            btn.configure(text=t(f"tab_{key.lower()}"))
        self._show_tab(self._active_tab)

    def _on_language_change(self, value: str):
        new_lang = LANGUAGE_OPTIONS.get(value, value if value in Config.SUPPORTED_LANGUAGES else None)
        if not new_lang or new_lang == Config.LANGUAGE:
            return
        self._commit_pending_dir()
        Config.LANGUAGE = new_lang
        self._save_settings()
        self._logger.info("Language set to: %s", LANGUAGE_LABELS.get(Config.LANGUAGE, Config.LANGUAGE))
        self._refresh_language()
        self.master.refresh_language()


# --- App ---
class App(ctk.CTk):
    _WIDTH = 880
    _HEIGHT = 700
    _POLL_MS = 100

    def __init__(self):
        Config.load_settings()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__()
        self.configure(fg_color=Theme.BG)
        # Ctrl+A selects all, as on other desktops, with Caps Lock or Shift too: Tk on X11 makes Ctrl+A an Emacs key that
        # goes to the start of the line, and Ctrl+A with Caps Lock (keysym "A") one that selects up to it.
        self.event_delete("<<LineStart>>", "<Control-Key-a>", "<Control-Lock-Key-A>")
        self.event_delete("<<SelectLineStart>>", "<Control-Key-A>", "<Control-Lock-Key-a>")
        self.event_add("<<SelectAll>>", "<Control-Key-a>", "<Control-Key-A>")

        Theme.resolve_fonts()

        self.title("InAmber")
        self.geometry(f"{self._WIDTH}x{self._HEIGHT}")
        self.minsize(680, 580)
        self._is_downloading = False
        self._updating = False
        self._closing = False
        self._confirming = False   # True when the exit-confirmation dialog is open.
        self._poll_id = None
        self._gui_handler = None         # the log handler of the window, made by _init_logger()
        self._prev_handlers = {}         # signal -> the handler it had before _install_signal_handlers()
        self._settings_window = None     # child windows / popup menu while open
        self._log_window = None
        self._custom_menu = None
        self._other_lines: list[str] = []    # lines of the queue box without a supported URL, kept through a batch
        # Callables queued by worker threads, executed in the Tk main loop.
        self._ui_calls: queue.SimpleQueue = queue.SimpleQueue()

        self._build_layout()
        try:
            Config.make_base_folder()       # installed with pip: ~/.local/share/inamber, made at the first start
            self._init_logger()
        except OSError as e:        # the log file cannot be opened: e.g. left by a run with sudo, like the lock file
            CustomMessageBox(self, t("dlg_startup_failed"), t("msg_log_failed", error=e)).show()
            self._shutdown_ui()
            sys.exit(1)
        self._poll_ui()

        self._lock = LockManager(self._logger)
        try:
            locked, message = self._lock.acquire(), t("msg_already_running")
        except OSError as e:
            locked, message = False, t("msg_lock_failed", error=e)
        if not locked:
            CustomMessageBox(self, t("dlg_startup_failed"), message).show()
            self._shutdown_ui()
            sys.exit(1)

        # We hold the lock, so no other instance runs: a yt-dlp still alive is an orphan of one that was killed.
        orphans = ProcessManager.kill_orphans(Config.YT_DLP_EXE, Config.YT_DLP_EXE + BIN_SUFFIX)
        # Installed with pip, that run may have fallen back to the yt-dlp on PATH (EnvManager), which other programs may
        # be running too: only those we started count there.
        fallback = Config.on_path("yt-dlp") if Config.INSTALLED else None
        if fallback:
            orphans += ProcessManager.kill_orphans(fallback, by_tmpdir=True)
        if orphans:
            self._logger.warning("Stopped %d leftover yt-dlp process group(s) from an earlier run.", orphans)
        ProcessManager.remove_leftover_tmpdirs()         # what the children of that run left in the temporary folder

        # Before anything reads them: an updated project may still have its queue under the earlier file name.
        rename_old_data_files(self._logger)

        # What a write killed before its rename left behind (Config.load_settings() does the same for settings.json).
        for path in (Config.LIST_FILE, Config.PROCESSING_FILE, Config.FAILED_FILE,
                     *(os.path.join(Config.BASE_PATH, site.cookies_name) for site in SITES)):
            remove_stale_temp_files(path)

        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        self._install_signal_handlers()
        self.bind_all("<Button-1>", self._check_menu_close, add="+")
        self._load_initial_list()

        # Disable start button during update
        self._updating = True
        self._start_btn.configure(state="disabled", text=t("btn_checking_updates"))
        threading.Thread(target=self._startup_update, daemon=True).start()

    # --- Termination signals ---
    def _install_signal_handlers(self):
        """kill / pkill / system shutdown (SIGTERM) and Ctrl+C (SIGINT) used to end the process at once,
        while yt-dlp (in its own session) kept downloading as an orphan. Close like the window's [X] instead.

        Only signals still at their default action are taken over: nohup / '&' may have made them ignored.
        """
        for sig in (signal.SIGTERM, signal.SIGINT):
            if signal.getsignal(sig) in (signal.SIG_DFL, signal.default_int_handler):
                self._prev_handlers[sig] = signal.signal(sig, self._on_signal)

    def _restore_signal_handlers(self):
        for sig, prev in self._prev_handlers.items():
            if signal.getsignal(sig) == self._on_signal:
                signal.signal(sig, prev)
        self._prev_handlers = {}

    def _on_signal(self, signum, frame):
        # Runs in the main thread between bytecodes (Tk returns to Python at least every _POLL_MS);
        # the actual shutdown is deferred to the event loop instead of interrupting whatever was running.
        try:
            self.after(0, self._close_on_signal, signum)
        except tk.TclError:
            pass   # already being destroyed

    def _close_on_signal(self, signum):
        self._logger.warning("Received signal %d, closing.", signum)
        self._on_closing(confirm=False)

    # --- Thread -> UI bridge ---
    def _call_in_ui(self, fn, *args):
        """Thread-safe: schedules fn(*args) to run in the Tk main loop."""
        self._ui_calls.put((fn, args))

    def _poll_ui(self):
        while True:
            try:
                fn, args = self._ui_calls.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:
                self._logger.exception("UI callback failed")
        self._gui_handler.drain()
        if not self._closing:
            try:
                self._poll_id = self.after(self._POLL_MS, self._poll_ui)
            except tk.TclError:
                pass

    def _shutdown_ui(self):
        self._closing = True
        self._restore_signal_handlers()
        if self._poll_id is not None:
            try:
                self.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        try:
            self._progress.stop()
        except tk.TclError:
            pass
        if self._gui_handler:           # not made yet when the log file could not be opened
            self._logger.removeHandler(self._gui_handler)
        try:
            # Cancel the Tcl timer only: Misc.after_cancel() also deletes the Tcl command that a
            # child widget still tracks in its _tclCommands, which makes that child's destroy()
            # raise "can't delete Tcl command" and leaves a half-destroyed, unclosable window.
            for after_id in self.tk.call("after", "info"):
                self.tk.call("after", "cancel", after_id)
        except tk.TclError:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass

    def _startup_update(self):
        try:
            EnvManager(self._logger).update_yt_dlp()
        except Exception:
            self._logger.warning("yt-dlp update check failed.", exc_info=True)
        finally:
            # Restore button after update (always, even if the update crashed)
            self._call_in_ui(self._on_update_done)

    def _on_update_done(self):
        self._updating = False
        if not self._is_downloading:
            self._start_btn.configure(state="normal", text=t("btn_download"))

    def _load_initial_list(self):
        urls = []
        try:
            queue_mgr = QueueManager(self._logger)
            unfinished = queue_mgr.load_unfinished()
            pending = read_lines(Config.LIST_FILE)
            urls = merge_unique(unfinished, pending)
            if unfinished:
                # Hand the crash-resume queue over to download_queue.txt (the editable list). Otherwise
                # a stale .processing.list was reloaded on every launch, even after the user
                # cleared the list.
                atomic_write_lines(Config.LIST_FILE, urls)
                queue_mgr.clear()
                source = ".processing.list (crash-resume) + download_queue.txt"
            else:
                source = "download_queue.txt"
        except OSError as e:
            self._logger.error("Failed to load initial list: %s", e)
            return

        if urls:
            self._listbox.insert("end", "\n".join(urls) + "\n")
            self._refresh_count()
            # Counted as the header counts: the saved list also holds lines without a URL to download (a note).
            count = len(self._get_valid_urls())
            if count:
                self._logger.info("Loaded %d unfinished URL(s) from %s.", count, source)

    def _save_list(self):
        try:
            # As shown: a note, or a link that is not a supported URL, must not vanish when the window closes.
            atomic_write_lines(Config.LIST_FILE, merge_unique(self._box_lines()))
        except OSError as e:
            self._logger.error("Cannot save download_queue.txt: %s", e)

    def _on_closing(self, confirm: bool = True):
        """confirm=False (closing on a signal): no dialogs, they would block the shutdown."""
        if self._closing or (confirm and self._confirming):
            return
        if confirm and self._is_downloading:
            self._confirming = True   # wait_window() keeps the event loop running
            try:
                answer = CustomMessageBox(
                    self, t("dlg_warning"),
                    t("msg_force_close"),
                    yes_no=True
                ).show()
            finally:
                self._confirming = False
            if not answer:
                return
        if confirm and _alive(self._settings_window):
            self._confirming = True
            try:
                self._settings_window._commit_pending_dir()
            finally:
                self._confirming = False
        if self._is_downloading:
            self._logger.warning("User forced termination. Cleaning up background processes...")
        else:
            # Only save UI list to download_queue.txt if we are not actively downloading.
            # During download, QueueManager handles the queue state via .processing.list
            self._save_list()

        ProcessManager.kill_all()

        self._logger.info("Application closed.")
        self._lock.release()
        self._shutdown_ui()

    # --- Layout ---
    def _build_layout(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_list_frame()
        self._build_control_frame()
        self._build_log_frame()

        self._toggle_widgets = [self._clear_btn, self._settings_btn, self._listbox]

    def _section_header(self, parent, row: int) -> ctk.CTkFrame:
        """A transparent header row: label on the left, a button bar on the right."""
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=row, column=0, padx=0, pady=(12, 4), sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        return header

    def _build_header(self):
        frame = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        frame.grid(row=0, column=0, padx=24, pady=(18, 6), sticky="ew")

        ctk.CTkLabel(
            frame, text="InAmber",
            font=Theme.font(20, bold=True), text_color=Theme.TEXT, anchor="w"
        ).pack(anchor="w")

    def _build_list_frame(self):
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=1, column=0, padx=24, pady=(0, 6), sticky="nsew")
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(1, weight=1)

        header = self._section_header(frame, 0)
        self._count_label = ctk.CTkLabel(
            header, text=t("queue_count", count=0),
            font=Theme.font(), text_color=Theme.TEXT, anchor="w"
        )
        self._count_label.grid(row=0, column=0, sticky="w")

        btn_bar = ctk.CTkFrame(header, fg_color="transparent")
        btn_bar.grid(row=0, column=1, sticky="e")

        self._clear_btn = outline_button(btn_bar, t("btn_clear_list"), self._on_clear_list, 92, 30, 12)
        self._clear_btn.pack(side="left", padx=(0, 8))

        self._settings_btn = outline_button(btn_bar, t("btn_settings"), self._on_settings, 80, 30, 12)
        self._settings_btn.pack(side="left")

        self._listbox = text_box(frame, wrap="none")
        self._listbox.grid(row=1, column=0, padx=0, pady=(0, 14), sticky="nsew")
        self._listbox.bind("<KeyRelease>", lambda e: self._refresh_count())
        self._listbox.bind("<<Paste>>", lambda e: self.after_idle(self._refresh_count))
        self._listbox.bind("<<Paste>>", paste_over_selection)        # after the line above: it ends the event
        # Middle-click (X11 primary selection) paste does not fire <KeyRelease>.
        self._listbox.bind("<ButtonRelease-2>", lambda e: self.after_idle(self._refresh_count))
        self._listbox.bind("<ButtonRelease-3>", self._on_listbox_right_click)

    def _build_control_frame(self):
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=2, column=0, padx=24, pady=(0, 6), sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        self._progress = ctk.CTkProgressBar(frame, mode="indeterminate", height=6,
                                            fg_color=Theme.BORDER, progress_color=Theme.ACCENT,
                                            corner_radius=Theme.CORNER_RADIUS)
        self._progress.grid(row=0, column=0, padx=(0, 14), sticky="ew")
        self._progress.set(0)

        self._start_btn = ctk.CTkButton(
            frame, text=t("btn_download"), width=148, height=44,
            font=Theme.font(14, bold=True),
            fg_color=Theme.ACCENT, hover_color=Theme.ACCENT_HOVER, text_color=Theme.ON_ACCENT,
            corner_radius=Theme.CORNER_RADIUS,
            command=self._on_start_download
        )
        self._start_btn.grid(row=0, column=1)

    def _build_log_frame(self):
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=3, column=0, padx=24, pady=(0, 20), sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        header = self._section_header(frame, 0)
        self._log_label = ctk.CTkLabel(
            header, text=t("label_exec_log"), font=Theme.font(), text_color=Theme.TEXT, anchor="w"
        )
        self._log_label.grid(row=0, column=0, sticky="w")

        btn_frame = ctk.CTkFrame(header, fg_color="transparent")
        btn_frame.grid(row=0, column=1, sticky="e")
        self._expand_log_btn = outline_button(btn_frame, t("btn_expand"), self._on_expand_log, 70, 26, 11)
        self._expand_log_btn.pack(side="left", padx=(0, 8))
        self._clear_log_btn = outline_button(btn_frame, t("btn_clear"), self._on_clear_log, 66, 26, 11)
        self._clear_log_btn.pack(side="left")

        self._log_box = text_box(frame, height=150, state="disabled", wrap="word")
        self._log_box.grid(row=1, column=0, padx=0, pady=(0, 14), sticky="ew")

    def refresh_language(self):
        self._close_custom_menu()
        self._refresh_count()
        self._clear_btn.configure(text=t("btn_clear_list"))
        self._settings_btn.configure(text=t("btn_settings"))
        self._start_btn.configure(text=self._start_btn_text())
        self._log_label.configure(text=t("label_exec_log"))
        self._expand_log_btn.configure(text=t("btn_expand"))
        self._clear_log_btn.configure(text=t("btn_clear"))
        if _alive(self._log_window):
            self._log_window.title(t("log_expanded_title"))
        self._gui_handler.refresh_language()

    # --- Logger ---
    def _init_logger(self):
        logger = setup_logger()
        # Drop handlers left over from a previous App instance in this process.
        for h in [h for h in logger.handlers if isinstance(h, GUILogHandler)]:
            logger.removeHandler(h)
        self._gui_handler = GUILogHandler(self._log_box)
        self._gui_handler.setLevel(logging.DEBUG)
        logger.addHandler(self._gui_handler)
        self._logger = logger
        self._logger.info("InAmber GUI started.")
        self._logger.info("Download folder: %s", Config.DOWNLOAD_DIR)
        if Config.MISSING_DOWNLOAD_DIR:
            self._logger.warning("Saved download folder not found (drive not connected?): %s",
                                 Config.MISSING_DOWNLOAD_DIR)

    # --- Event Handlers ---
    def _get_valid_urls(self):
        return extract_urls(self._listbox.get("1.0", "end-1c"))

    def _box_lines(self) -> list[str]:
        """The non-empty lines of the queue box, trimmed."""
        return [line.strip() for line in self._listbox.get("1.0", "end-1c").splitlines() if line.strip()]

    def _on_context_paste(self):
        self._close_custom_menu()
        if self._is_downloading or self._listbox.cget("state") == "disabled":
            return
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return
        if not text:
            return
        if self._listbox.tag_ranges("sel"):          # as with Ctrl+V: the clipboard replaces the selected text
            self._listbox.delete("sel.first", "sel.last")
        # Keep every pasted URL on its own line; previously consecutive pastes were glued
        # together ("...status/1https://x.com/...") into one invalid URL.
        before = self._listbox.get("insert linestart", "insert")
        if before.strip():
            text = "\n" + text
        if not text.endswith("\n"):
            text += "\n"
        self._listbox.insert("insert", text)
        self._listbox.see("insert")
        self._refresh_count()

    def _close_custom_menu(self):
        if _alive(self._custom_menu):
            self._custom_menu.destroy()

    def _check_menu_close(self, event):
        if _alive(self._custom_menu):
            x, y = event.x_root, event.y_root
            mx = self._custom_menu.winfo_rootx()
            my = self._custom_menu.winfo_rooty()
            mw = self._custom_menu.winfo_width()
            mh = self._custom_menu.winfo_height()
            if not (mx <= x <= mx + mw and my <= y <= my + mh):
                self._close_custom_menu()

    def _on_listbox_right_click(self, event):
        try:
            if self._is_downloading or self._listbox.cget("state") == "disabled":
                return
            self._listbox.focus_set()
            self._close_custom_menu()
        except tk.TclError:
            return

        self._custom_menu = ctk.CTkFrame(
            self, bg_color=Theme.BOX_BG, fg_color=Theme.BOX_BG, border_color=Theme.BORDER,
            border_width=1, corner_radius=Theme.CORNER_RADIUS
        )

        def menu_item(text, command, pady):
            ctk.CTkButton(
                self._custom_menu, text=text, fg_color="transparent",
                text_color=Theme.TEXT, hover_color=Theme.BTN_HOVER,
                corner_radius=Theme.CORNER_RADIUS, height=32, anchor="w", command=command
            ).pack(fill="x", padx=4, pady=pady)

        menu_item(t("menu_paste_url"), self._on_context_paste, (4, 2))
        ctk.CTkFrame(self._custom_menu, fg_color=Theme.BORDER, height=1).pack(fill="x", padx=4, pady=2)
        menu_item(t("btn_clear_list"), self._on_clear_list, (2, 4))

        self._custom_menu.update_idletasks()
        mw = self._custom_menu.winfo_reqwidth()
        mh = self._custom_menu.winfo_reqheight()
        x = max(0, min(event.x_root - self.winfo_rootx(), self.winfo_width() - mw - 8))
        y = max(0, min(event.y_root - self.winfo_rooty(), self.winfo_height() - mh - 8))
        self._custom_menu.place(x=x, y=y)
        self._custom_menu.lift()

    def _on_clear_list(self):
        self._close_custom_menu()
        if self._is_downloading:
            return
        self._listbox.delete("1.0", "end")
        self._refresh_count()

    def _on_settings(self):
        if _alive(self._settings_window):
            self._settings_window.lift()
            self._settings_window.focus()
            return
        self._settings_window = SettingsDialog(self, logger=self._logger)

    def _on_clear_log(self):
        self._gui_handler.clear()

    def _on_expand_log(self):
        if _alive(self._log_window):
            self._log_window.lift()
            self._log_window.focus()
            return

        self._log_window = ChildWindow(self)
        self._log_window.title(t("log_expanded_title"))
        self._log_window.geometry("900x650")
        self._log_window.minsize(600, 400)
        self._log_window.configure(fg_color=Theme.BG)
        self._log_window.focus()

        textbox = text_box(self._log_window, state="disabled", wrap="word")
        textbox.pack(fill="both", expand=True, padx=14, pady=14)

        # Flush queued records first so the copy and the live feed do not overlap/miss lines.
        self._gui_handler.drain()
        gui_handler = self._gui_handler
        gui_handler.add_textbox(textbox)
        log_window = self._log_window

        def on_close():
            gui_handler.remove_textbox(textbox)
            log_window.destroy()
            self._log_window = None

        self._log_window.protocol("WM_DELETE_WINDOW", on_close)

    def _refresh_count(self):
        valid_urls = self._get_valid_urls()
        self._count_label.configure(
            text=t("queue_count", count=len(valid_urls))
        )

    def _start_btn_text(self) -> str:
        if self._is_downloading:
            return t("btn_stop")
        return t("btn_checking_updates") if self._updating else t("btn_download")

    def _set_ui_state(self, downloading: bool):
        state = "disabled" if downloading else "normal"
        for w in self._toggle_widgets:
            w.configure(state=state)
        # While downloading the same button stops the download instead of being disabled.
        self._start_btn.configure(state="normal", text=t("btn_stop") if downloading else t("btn_download"))

    def _on_stop_download(self):
        self._logger.info("Download stopped by the user.")
        self._start_btn.configure(state="disabled")     # until the worker thread has wound down
        ProcessManager.cancel()

    def _on_start_download(self):
        if self._is_downloading:
            self._on_stop_download()
            return
        if self._updating:
            return
        if _alive(self._settings_window) and not self._settings_window._commit_pending_dir():
            return              # the folder typed in Settings was refused, with a message: nothing starts in the old one
        urls = self._get_valid_urls()
        if not urls:
            CustomMessageBox(self, t("dlg_notice"), t("msg_no_valid_url")).show()
            return

        self._close_custom_menu()
        # Not downloaded, but the user's: they come back into the list when the batch ends (see _reset_controls).
        self._other_lines = [line for line in self._box_lines() if not extract_urls(line)]
        self._is_downloading = True
        self._set_ui_state(downloading=True)
        self._progress.start()

        self._logger.info("=" * 44)
        self._logger.info("Starting download task for %d URL(s).", len(urls))

        ProcessManager.clear_cancel()
        DownloadThread(urls=urls, on_finish=self._on_download_done).start()

    def _on_download_done(self, pending: list[str]):
        # Called from the worker thread.
        self._call_in_ui(self._reset_controls, pending)

    def _reset_controls(self, pending: list[str] | None = None):
        self._is_downloading = False
        self._progress.stop()
        self._progress.set(0)
        # Re-enable first: a disabled CTkTextbox silently ignores insert/delete.
        self._set_ui_state(downloading=False)
        self._listbox.delete("1.0", "end")
        # Unfinished URLs (e.g. dependency download failed) are restored instead of lost, and so are the lines that
        # were not URLs to download.
        lines = merge_unique(pending or [], self._other_lines)
        if lines:
            self._listbox.insert("end", "\n".join(lines) + "\n")
        self._refresh_count()


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
