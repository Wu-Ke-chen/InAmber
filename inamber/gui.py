"""InAmber GUI: a desktop application built with CustomTkinter, in a light and a dark look."""

import bisect
import logging
import math
import os
import platform
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
import weakref
from tkinter import filedialog
from typing import ClassVar

import customtkinter as ctk

from . import __version__
from .config import Config
from .dependencies import BIN_SUFFIX, EnvManager
from .downloader import DownloadThread, Progress
from .file_utils import folder_name_problem, folder_problem, remove_stale_temp_files
from .sites import SITES, extract_urls
from .system import (
    LockManager,
    ProcessManager,
    QueueManager,
    atomic_write_lines,
    desktop_prefers_light,
    host_env,
    merge_unique,
    read_lines,
    rename_old_data_files,
    setup_logger,
)
from .translations import LANGUAGE_LABELS, LANGUAGE_OPTIONS, format_log_entry, t

# CustomTkinter keeps every window it made in this dict (window -> DPI) and never removes one: each closed Settings
# window, message box or log window stayed in memory with all its widgets. Weak keys let a closed window go.
# A CPU without a bundled runtime runs on the system's CustomTkinter, which may have no such dict: _init_logger() says so.
_HAS_SCALING_DICT = hasattr(ctk.ScalingTracker, "window_dpi_scaling_dict")
if _HAS_SCALING_DICT:
    ctk.ScalingTracker.window_dpi_scaling_dict = weakref.WeakKeyDictionary(ctk.ScalingTracker.window_dpi_scaling_dict)


# --- Theme & widget helpers (change the look in one place) ---
class Theme:
    # 每個顏色都是一組（淺色, 深色），CustomTkinter 依介面風格自動取用；直接設定 Tk 元件時用 now()
    # 背景層級：BG → BOX_BG → HOVER，互動狀態一律只往上一階
    BG = "#F3F0EA", "#121110"  # 視窗底色、設定頁側欄
    BOX_BG = "#FCFAF6", "#1B1A18"  # 輸入框、狀態列、卡片、按鈕、下拉選單
    HOVER = "#E8E2D8", "#2A2825"  # 按鈕 hover、選中的側欄項目
    BORDER = "#DDD6CA", "#2A2825"  # 1px 邊框

    TEXT = "#2B2722", "#ECE8E3"  # 標題、使用者輸入的內容
    MUTED = "#665F55", "#A39D96"  # 標籤、說明文字、狀態列、次要按鈕文字
    HINT = "#766E63", "#8A847C"  # placeholder、淡提示

    ACCENT = "#DD9A40", "#E0A458"  # 琥珀：只給 Download 按鈕和進度條
    ACCENT_HOVER = "#CF8B30", "#EAB46E"
    ON_ACCENT = "#1B1A18", "#1B1A18"  # 琥珀底上的文字
    SELECTION = "#F0D8B0", "#5C4A30"  # 文字反白選取
    ERROR = "#B4432F", "#E07A6B"  # 只給失敗／錯誤訊息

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
        except (tk.TclError, RuntimeError):  # the display, or no root window yet: Tk's default font stays
            return
        cls.family = next((f for f in cls.FONT_CANDIDATES if f in available), "TkDefaultFont")

    @classmethod
    def font(cls, size: int = 13, bold: bool = False) -> tuple:
        return (cls.family, size, "bold") if bold else (cls.family, size)

    @staticmethod
    def now(color: tuple[str, str]) -> str:
        return color[ctk.get_appearance_mode() == "Dark"]


def appearance_mode() -> str:
    """What CustomTkinter calls the look chosen in Config.STYLE."""
    light = Config.STYLE == "light" or (Config.STYLE == "default" and desktop_prefers_light())
    return "light" if light else "dark"


def outline_button(parent, text, command, width, height, size=13) -> ctk.CTkButton:
    button = ctk.CTkButton(
        parent,
        text=text,
        width=width,
        height=height,
        font=Theme.font(size),
        fg_color=Theme.BOX_BG,
        hover_color=Theme.HOVER,
        border_color=Theme.BORDER,
        border_width=1,
        text_color=Theme.MUTED,
        text_color_disabled=Theme.HINT,
        corner_radius=Theme.CORNER_RADIUS,
        command=command,
    )
    # CustomTkinter has a hover colour for the button, none for its text: _draw() puts the normal one back.
    button.bind(
        "<Enter>", lambda e: button.cget("state") == "normal" and button._text_label.configure(fg=Theme.now(Theme.TEXT))
    )
    button.bind("<Leave>", lambda e: button._draw())
    return button


class Popup(ctk.CTkFrame):
    """A box that comes up over the widgets of a window: the list of an option menu, the name of a button, the menu of
    the queue box.

    It is a frame in that window. CustomTkinter's list is a window of its own (a tk.Menu), and those Tk can only make
    square on X11. What the round corners leave free gets the colour of what is behind them."""

    def __init__(self, window, color: tuple[str, str] = Theme.BOX_BG):
        super().__init__(
            window, fg_color=color, border_color=Theme.BORDER, border_width=1, corner_radius=Theme.CORNER_RADIUS
        )

    def needed_size(self) -> tuple[int, int]:
        """For what is in it. Even numbers: of an odd size CustomTkinter leaves the last line of pixels undrawn."""
        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        return width + width % 2, height + height % 2

    def show(self, x: int, y: int, widget=None):
        """At this point of the window or of a *widget* in it, with which it then moves (when the window is resized)."""
        widget = self.master if widget is None else widget
        width, height = self.needed_size()
        left, top = widget.winfo_rootx() + x, widget.winfo_rooty() + y
        right, bottom = left + width - 1, top + height - 1
        self.configure(
            background_corner_colors=[
                self._color_behind(*corner) for corner in ((left, top), (right, top), (right, bottom), (left, bottom))
            ]
        )
        tk.Frame.place(self, in_=widget, x=x, y=y, width=width, height=height)  # CustomTkinter's takes no size
        self.lift()
        self.update_idletasks()

    def show_over(self, widget, gap: int):
        """Centred over *widget*, *gap* pixels away; below it if the window begins too near."""
        width, height = self.needed_size()
        y = -gap - height
        if widget.winfo_rooty() + y < self.master.winfo_rooty():
            y = widget.winfo_height() + gap
        self.show(round((widget.winfo_width() - width) / 2), y, widget)

    def _color_behind(self, x: int, y: int) -> tuple[str, str]:
        """What the window shows at this point of the screen: the colour of the innermost widget there that has one."""
        widget = self.winfo_containing(x, y)
        while widget is not None:
            if isinstance(widget, ctk.CTkBaseClass) and widget.cget("fg_color") != "transparent":
                return widget.cget("fg_color")
            widget = widget.master
        return self.master.cget("fg_color")


class OptionList(Popup):
    """The open list of an option menu, always below it. It has the pointer and the keyboard until a value is chosen,
    something else is clicked or the window loses the focus."""

    def __init__(self, widget, values: list[str], current: int, command):
        super().__init__(widget.winfo_toplevel())
        self._values, self._marked, self._command = values, current, command
        self._rows = []
        self._scrolled = None  # what _make_room() has to undo
        self._pressed = False  # a button went down on a row
        self._opened_at = widget.winfo_pointerxy()
        for n, value in enumerate(values):
            row = ctk.CTkLabel(
                self,
                text=value,
                width=widget.winfo_width() - 6,
                height=26,
                padx=1,
                anchor="w",
                font=Theme.font(12),
                text_color=Theme.TEXT,
                corner_radius=Theme.CORNER_RADIUS - 3,
            )
            row.pack(fill="x", padx=3, pady=(0 if n else 3, 0 if n < len(values) - 1 else 3))
            row.bind("<Button-1>", lambda e: self._press())
            for event in ("<Enter>", "<Motion>"):
                row.bind(event, lambda e: self._mark(self._row_at(e)))
            row.bind("<ButtonRelease-1>", lambda e: self._release(e))
            self._rows.append(row)
        self._rows[current].configure(fg_color=Theme.HOVER)

        # On the Tk frame: CustomTkinter's bind() means the canvas in it, which gets neither the keys nor, from the
        # grab, the clicks beside the list.
        def bind(event, action):
            tk.Frame.bind(self, event, lambda e: action() or "break")

        bind("<Up>", lambda: self._mark((self._marked - 1) % len(values)))
        bind("<Down>", lambda: self._mark((self._marked + 1) % len(values)))
        for event in ("<Return>", "<KP_Enter>", "<space>"):
            bind(event, lambda: self._choose(self._marked))
        for event in ("<Escape>", "<FocusOut>"):
            bind(event, self.destroy)
        # A click beside the list closes it when the button goes up again: closed before that, the button under the
        # pointer would take the release for a click on itself.
        bind("<Button>", lambda: bind("<ButtonRelease>", self.destroy))
        width, height = self.needed_size()
        self._make_room(widget, height + 4)
        self.show(widget.winfo_width() - width, widget.winfo_height() + 4, widget)  # the right edges in line
        # Not at once: the click that opens the list then gives the focus to what was clicked (CustomTkinter).
        self._focus_id = self.after_idle(self.focus_set)
        self.grab_set()

    def _make_room(self, widget, height: int):
        """Where the window ends less than *height* pixels below *widget*: scrolls its page up, with a blank under the
        page to scroll into. destroy() puts the page back."""
        window = widget.winfo_toplevel()
        missing = widget.winfo_rooty() + widget.winfo_height() + height - window.winfo_rooty() - window.winfo_height()
        page = widget
        while page is not None and not isinstance(page, ctk.CTkScrollableFrame):
            page = page.master
        if missing <= 0 or page is None:
            return
        canvas = page._parent_canvas
        step = int(canvas.cget("yscrollincrement")) or 1  # Tk scrolls a canvas by whole steps
        top = round(canvas.canvasy(0))
        to = top + -(-missing // step) * step
        blank = tk.Frame(
            page, width=1, height=max(to + canvas.winfo_height() - page.winfo_height(), 0), bg=Theme.now(Theme.BG)
        )
        blank.grid(row=1, column=0)
        self._scrolled = canvas, blank, top
        self._scroll_to(canvas, to)

    @staticmethod
    def _scroll_to(canvas, top: int):
        canvas.update_idletasks()  # the page has its new height
        canvas.configure(scrollregion=canvas.bbox("all"))
        canvas.yview_moveto(top / canvas.bbox("all")[3])
        canvas.update_idletasks()  # and is where it now belongs

    def _press(self) -> str:
        self._pressed = True
        return "break"  # CustomTkinter would give the row the focus

    def _release(self, event):
        # Not by the click that opened the list: scrolled into view, it may have come up under the pointer.
        moved = max(abs(event.x_root - self._opened_at[0]), abs(event.y_root - self._opened_at[1])) > 4
        if self._pressed or moved:
            self._choose(self._row_at(event))

    def _row_at(self, event) -> int | None:
        """The row under the pointer: while a button is down, all events go to the row where it was pressed."""
        for n, row in enumerate(self._rows):
            if (
                0 <= event.x_root - row.winfo_rootx() < row.winfo_width()
                and 0 <= event.y_root - row.winfo_rooty() < row.winfo_height()
            ):
                return n
        return None

    def _mark(self, n: int | None):
        if n not in (None, self._marked):
            self._rows[self._marked].configure(fg_color="transparent")
            self._rows[n].configure(fg_color=Theme.HOVER)
            self._marked = n

    def _choose(self, n: int | None):
        if n is not None:
            self.destroy()  # first: the command may build the page anew or show a message
            self._command(self._values[n])

    def destroy(self):
        self.after_cancel(self._focus_id)
        if self._scrolled:
            canvas, blank, top = self._scrolled
            self._scrolled = None
            blank.destroy()
            self._scroll_to(canvas, top)
        super().destroy()


class OptionMenu(ctk.CTkOptionMenu):
    """CustomTkinter's, with an OptionList as its list."""

    _list = None  # while it is open

    def _open_dropdown_menu(self):
        self._list = OptionList(self.master, self.cget("values"), self.index(), self._dropdown_callback)

    def destroy(self):
        if _alive(self._list):
            self._list.destroy()
        super().destroy()


def option_menu(row, values: list[str], current: str, command, width: int = 90) -> OptionMenu:
    """At the right of a card row. CustomTkinter's option menu has no border: the frame around it does, and shows 3
    pixels of itself, as much as its round corners need."""
    frame = ctk.CTkFrame(
        row,
        width=width,
        height=30,
        fg_color=Theme.BOX_BG,
        border_color=Theme.BORDER,
        border_width=1,
        corner_radius=Theme.CORNER_RADIUS,
    )
    frame.grid(row=0, column=1, sticky="e")
    menu = OptionMenu(
        frame,
        values=values,
        width=width - 6,
        height=24,
        font=Theme.font(12),
        text_color=Theme.TEXT,
        button_hover_color=Theme.HOVER,
        corner_radius=Theme.CORNER_RADIUS - 3,
        command=command,
    )
    menu.pack(padx=3, pady=3)

    def paint(color: str):  # frame, value and arrow: one piece, under the pointer too
        frame.configure(fg_color=color)
        menu.configure(fg_color=color, button_color=color)

    for part in (frame, menu):
        part.bind("<Enter>", lambda e: paint(Theme.HOVER))
        part.bind("<Leave>", lambda e: paint(Theme.BOX_BG))
    frame.bind("<Button-1>", lambda e: menu._clicked())
    paint(Theme.BOX_BG)
    menu.set(current)
    return menu


def style_icon(style: str, color: str, background: str) -> tk.PhotoImage:
    """The drawing for an interface style, 18 x 18 pixels: a screen (default), the sun (light), the moon (dark).

    Computed, for smooth lines: Tk draws jagged ones, and the bundled Python has no image library. Each pixel gets as
    much of *color* as the line covers of it."""

    def line(x, y, x1, y1, x2, y2):  # the distance from a straight line
        along = ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / ((x2 - x1) ** 2 + (y2 - y1) ** 2)
        along = min(max(along, 0), 1)
        return math.hypot(x - x1 - along * (x2 - x1), y - y1 - along * (y2 - y1))

    def distance(x, y):  # from the nearest line of the drawing
        if style == "default":  # a rectangle with round corners, on a foot
            right, down = abs(x - 9) - 5, abs(y - 7.5) - 3.25
            screen = abs(math.hypot(max(right, 0), max(down, 0)) + min(max(right, down), 0) - 1.5)
            return min(screen, line(x, y, 9, 12.5, 9, 15), line(x, y, 6, 15.25, 12, 15.25))
        if style == "light":  # a circle and eight rays
            rays = (
                line(x, y, 9 + 5.6 * c, 9 + 5.6 * s, 9 + 7.4 * c, 9 + 7.4 * s)
                for c, s in ((math.cos(n * math.pi / 4), math.sin(n * math.pi / 4)) for n in range(8))
            )
            return min(abs(math.hypot(x - 9, y - 9) - 3), *rays)
        # a circle that a second one has taken a bite out of
        return abs(max(math.hypot(x - 8.6, y - 9.4) - 6.4, 5.4 - math.hypot(x - 12, y - 6)))

    ink, paper = ([int(c[i : i + 2], 16) for i in (1, 3, 5)] for c in (color, background))

    def pixel(x, y):
        cover = min(max(1.25 - distance(x + 0.5, y + 0.5), 0), 1)  # the lines are 1.5 pixels wide
        return "#" + "".join(f"{round(p + (i - p) * cover):02x}" for i, p in zip(ink, paper))

    icon = tk.PhotoImage(width=18, height=18)
    icon.put(" ".join("{" + " ".join(pixel(x, y) for x in range(18)) + "}" for y in range(18)))
    return icon


class StyleSwitch(ctk.CTkFrame):
    """The interface styles at the right of a card row: an icon each, the one in use on a field of its own. As large as
    the option menu of the language. The name of a style comes up over its icon when the pointer rests there."""

    _TIP_DELAY = 300  # ms

    def __init__(self, row, command):
        super().__init__(
            row, fg_color=Theme.BOX_BG, border_color=Theme.BORDER, border_width=1, corner_radius=Theme.CORNER_RADIUS
        )
        self.grid(row=0, column=1, sticky="e")
        self._fields = {}
        self._tip = None  # the Popup with the name of _tip_style, while the pointer is on that button
        self._tip_style = ""
        self._tip_id = None  # the pending after() of _show_tip()
        for n, style in enumerate(Config.SUPPORTED_STYLES):
            field = ctk.CTkFrame(self, width=38, height=24, corner_radius=Theme.CORNER_RADIUS - 3)
            field.grid(row=0, column=n, pady=3, padx=(0 if n else 3, 0 if n < 2 else 3))
            icon = tk.Label(field, borderwidth=0)
            icon.place(relx=0.5, rely=0.5, anchor="center")
            for part in (field, icon):
                part.bind("<Button-1>", lambda e, style=style: command(style))
                part.bind("<Enter>", lambda e, style=style: self._point_at(style))
                part.bind("<Leave>", lambda e: self._point_at(""))
            self._fields[style] = field, icon
        self.paint()

    def _point_at(self, style: str):
        """The pointer has come to the button of *style*, or left one ("")."""
        self.paint(style)
        if self._tip_id is not None:
            self.after_cancel(self._tip_id)
        # With a name on display the next one, or none, follows at once.
        self._tip_id = self.after(0 if self._tip_style else self._TIP_DELAY, self._show_tip, style)

    def _show_tip(self, style: str):
        self._tip_id = None
        if style == self._tip_style:  # the pointer went from the icon to the field around it, or back
            return
        if self._tip is not None:
            self._tip.destroy()
        self._tip, self._tip_style = None, style
        if style:
            field = self._fields[style][0]
            self._tip = Popup(self.winfo_toplevel(), Theme.HOVER)
            ctk.CTkLabel(
                self._tip, text=t(f"style_{style}"), height=16, font=Theme.font(11), text_color=Theme.TEXT
            ).pack(padx=8, pady=2)
            self._tip.show_over(field, gap=7)  # 4 from the frame, whose rim is 3

    def destroy(self):
        if self._tip_id is not None:
            self.after_cancel(self._tip_id)
        if self._tip is not None:
            self._tip.destroy()
        super().destroy()

    def paint(self, hovered: str = ""):
        for style, (field, icon) in self._fields.items():
            background = Theme.HOVER if style == Config.STYLE else Theme.BOX_BG
            color = Theme.TEXT if style in (Config.STYLE, hovered) else Theme.MUTED
            field.configure(fg_color=background)
            icon.image = style_icon(style, Theme.now(color), Theme.now(background))  # a reference: Tk keeps none
            icon.configure(image=icon.image, background=Theme.now(background))


class TextBox(ctk.CTkTextbox):
    """CustomTkinter's, with the colours of Theme for selected text, for which it has no options."""

    def _draw(self, no_color_updates=False):
        super()._draw(no_color_updates)
        selection = Theme.now(Theme.SELECTION)
        self._textbox.configure(
            selectbackground=selection, inactiveselectbackground=selection, selectforeground=Theme.now(Theme.TEXT)
        )


def text_box(parent, scrollbars: bool = True, **kwargs) -> TextBox:
    return TextBox(
        parent,
        font=Theme.font(),
        fg_color=Theme.BOX_BG,
        text_color=Theme.TEXT,
        border_color=Theme.BORDER,
        border_width=1,
        corner_radius=Theme.CORNER_RADIUS,
        scrollbar_button_color=Theme.BORDER,
        scrollbar_button_hover_color=Theme.HINT,
        activate_scrollbars=scrollbars,
        **kwargs,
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
            except (tk.TclError, AttributeError):  # already deleted; an older tkinter lists none (None)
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
        return "break"  # nothing to paste: the selected text stays
    if one_line:
        text = text.strip("\r\n")
    if widget.tag_ranges("sel"):
        widget.delete("sel.first", "sel.last")
    widget.insert("insert", text)
    widget.see("insert")
    return "break"  # Tk's own paste would insert it a second time


class PathEntry(TextBox):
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
            return "end-1c"  # tk.Text always ends in a line break that is not part of the field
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


class DownloadLine(ctk.CTkFrame):
    """Lies over the one-line log while a video downloads: what it is, how far it has come, and a thin bar below."""

    _MARGIN, _GAP = 10, 12  # _MARGIN: where the line of the log starts
    _STEP_MS = 30

    def __init__(self, parent, height: int):
        super().__init__(
            parent,
            height=height,
            corner_radius=Theme.CORNER_RADIUS,
            border_width=1,
            fg_color=Theme.BOX_BG,
            border_color=Theme.BORDER,
            cursor="hand2",
        )
        self.grid_propagate(False)  # as large as the log, whatever is in it
        self.grid_columnconfigure(0, weight=1)
        self._text = ""  # what the label shows as much of as fits
        self._target = 0.0  # where the bar is going
        self._timer = None  # the pending after() of _glide(), while there is one

        self._label, self._amount = (
            ctk.CTkLabel(
                self, text="", height=20, corner_radius=0, font=Theme.font(), text_color=Theme.MUTED, anchor="w"
            )
            for _ in range(2)
        )
        self._label.grid(row=0, column=0, padx=(self._MARGIN, self._GAP), pady=(8, 4), sticky="w")
        self._amount.grid(row=0, column=1, padx=(0, self._MARGIN), pady=(8, 4))
        self._bar = ctk.CTkProgressBar(
            self, height=4, corner_radius=0, border_width=0, fg_color=Theme.BORDER, progress_color=Theme.ACCENT
        )
        self._bar.grid(row=1, column=0, columnspan=2, padx=self._MARGIN, sticky="ew")
        self.parts = (self, self._label, self._amount, self._bar)  # for bind(): each gets its own events
        self.bind("<Configure>", lambda e: self._fit())

    def show(self, text: str, amount: str, fraction: float):
        self._text = text
        self._amount.configure(text=amount)
        self._fit()
        self.grid()
        if fraction < self._target / 2:  # the next video: the bar starts again, it does not run backwards
            self._bar.set(fraction)
        self._target = fraction
        if self._timer is None:
            self._glide()

    def hide(self):
        self.grid_remove()
        if self._timer is not None:
            self.after_cancel(self._timer)
            self._timer = None
        self._target = 0.0
        self._bar.set(0)

    def _glide(self):
        """Moves the bar to its target in small steps: a fast download is over in a few reports, and it would jump."""
        left = self._target - self._bar.get()
        arrived = abs(left) < 0.001
        self._bar.set(self._target if arrived else self._bar.get() + left / 3)
        self._timer = None if arrived else self.after(self._STEP_MS, self._glide)

    def _fit(self):
        """Cuts the text where it would run into the amount."""

        def width(text: str) -> int:
            return font_info(self._label._label, "measure", text)

        text = self._text
        room = self.winfo_width() - 2 * self._MARGIN - self._GAP - width(self._amount.cget("text"))
        if 0 < room < width(text):  # below 0: never shown yet, <Configure> follows
            fits = bisect.bisect_right(range(len(text)), room, key=lambda n: width(text[:n] + "…"))
            text = text[: max(fits - 1, 0)].rstrip() + "…"
        self._label.configure(text=text)


def font_info(widget, command: str, *args) -> int:
    """Tk's "font *command*" (measure: the width of a text, metrics: -linespace ...) for the very font of *widget*.
    tkinter.font.Font(font=...) is another one: it rounds the size to whole points (13 pixels became 12.5)."""
    return widget.tk.getint(widget.tk.call("font", command, widget.cget("font"), *args))


def level_text(text: tk.Label, height: int, *titles: ctk.CTkLabel):
    """Puts the text of the first of *titles* on the line of *text*, which the control beside it shows, and moves the
    others alike. Boxes centred on each other are not enough: two sizes of a font sit at different heights in theirs (a
    Chinese title was up to 2 pixels low). *height*: that of the controls. The titles must be packed with anchor="w"."""
    for title in titles:
        title.configure(height=height)  # boxes of one height: only the fonts differ
    text.update_idletasks()

    def line(part):  # where the letters stand
        return part.winfo_rooty() + part.winfo_pixels(part.cget("borderwidth")) + font_info(part, "metrics", "-ascent")

    low = line(titles[0]._label) - line(text)
    if low:
        for title in titles:
            title.configure(height=height - 2 * abs(low))
            title.pack(anchor="w", pady=(max(-2 * low, 0), max(2 * low, 0)))  # the rows stay as high as they are


def break_lines(text: str, widget, width: int) -> str:
    """*text* with line breaks, so that no line is wider than *width* pixels in the font of *widget*.

    Tk's own wrapping breaks at spaces only: of a Chinese explanation that began with "X " the X stood alone on the
    first line. Chinese breaks between any two characters, but no line begins with a closing mark or ends with an
    opening one."""
    cjk = r"\u2e80-\u9fff\uff00-\uffef"  # Chinese characters and full-width punctuation
    units = []  # what is not to be taken apart
    for unit in re.findall(rf"\s+|[{cjk}]|[^\s{cjk}]+", text):
        if units and (unit in "，。、；：？！）」』】》" or units[-1] in "（「『【《"):
            units[-1] += unit
        else:
            units.append(unit)
    lines = [""]
    for unit in units:
        if lines[-1] and font_info(widget, "measure", (lines[-1] + unit).rstrip()) > width:
            lines.append("")
        lines[-1] += unit if lines[-1] else unit.lstrip()
    return "\n".join(line.rstrip() for line in lines)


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
    LEVEL_COLORS: ClassVar[dict[str, tuple[str, str]]] = {
        "DEBUG": Theme.MUTED,
        "INFO": Theme.MUTED,
        "WARNING": Theme.MUTED,
        "ERROR": Theme.ERROR,
        "CRITICAL": Theme.ERROR,
    }

    def __init__(self, textbox: ctk.CTkTextbox):
        super().__init__()
        self.textboxes = [textbox]
        self._records: queue.SimpleQueue = queue.SimpleQueue()
        self._history: list[tuple] = []
        self._setup_tags(textbox)

    def _setup_tags(self, textbox: ctk.CTkTextbox):
        for level, color in self.LEVEL_COLORS.items():
            textbox.tag_config(level, foreground=Theme.now(color))

    def refresh_colors(self):
        """For another interface style: CustomTkinter recolours its text boxes, but not the tags in them."""
        for tb in self.textboxes:
            self._setup_tags(tb)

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
            # The line break goes in front of a record: one behind it would leave an empty line at the end, and that is
            # what the log of the main window, one line high, would show.
            line_break = "\n" if tb.compare("end-1c", ">", "1.0") else ""
            for msg, level in items:
                tb.insert("end", line_break + msg, level)
                line_break = "\n"

            # Memory leak prevention: limit max lines (keep latest KEEP_LINES lines)
            # .index("end-1c") returns a string like "1005.0"
            current_lines = int(float(tb.index("end-1c")))
            if current_lines > self.MAX_LINES:
                tb.delete("1.0", f"{current_lines - self.KEEP_LINES + 1}.0")

            tb.configure(state="disabled")
            tb.see("end")
            if items:
                # Then the first line of the newest record: where one line fits, it says what happened, not the last line
                # of a traceback. A window that shows the whole record stays at the end.
                tb.see(f"end - {items[-1][0].count(chr(10)) + 1} lines")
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
            self._history = self._history[-self.KEEP_LINES :]

        formatted = self._render(raw_items)
        for tb in list(self.textboxes):
            self._write_items(tb, formatted, replace=False)

    def refresh_language(self):
        """Re-renders all stored log records in the active language."""
        self.drain()
        formatted = self._render(self._history)
        for tb in list(self.textboxes):
            self._write_items(tb, formatted, replace=True)


# --- Dialog base ---
class _Dialog(ChildWindow):
    """Toplevel centred on its parent. Modal dialogs grab the input as soon as the window is mapped."""

    _W, _H = 400, 200
    _MIN_SIZE: tuple[int, int] | None = None  # None: fixed size
    _GROWS = False  # True: the content sets the height (never less than _H), width is fixed
    _MODAL = True
    _grab_id = None  # the pending after() of _try_grab, while there is one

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
                    pass  # The application was destroyed in the meantime.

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
    _GROWS = True  # a long message (a folder path in an error) needs more than 200 px
    _SCREEN_MARGIN = 60  # kept free below the window: desktop panels

    def __init__(self, parent, title, message, yes_no=False):
        super().__init__(parent, title)
        self.result = None

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=(0, 20))  # before the message: it gets the space it needs first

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
        if len(message) <= 1500 and message.count("\n") <= 20:  # a few hundred px at most
            label = ctk.CTkLabel(
                self, text=message, font=Theme.font(), text_color=Theme.TEXT, wraplength=350, justify="center"
            )
            label.pack(expand=True, fill="both", padx=20, pady=(30, 10))
            self.update_idletasks()
            if self.winfo_reqheight() > room:  # still too tall for this screen
                label.destroy()
                label = None
        if label is None:
            self.update_idletasks()  # the window without the message
            box = text_box(self, wrap="word", height=max(room - self.winfo_reqheight() - 40, 60))
            box.insert("1.0", message)
            box.configure(state="disabled")
            box.pack(expand=True, fill="both", padx=20, pady=(30, 10))
            self.update_idletasks()
        lowest = screen - self._SCREEN_MARGIN - self.winfo_reqheight()  # _Dialog centred it as 200 px tall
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
    _W, _H = 820, 680  # as high as the longest list (the browsers) needs, so that no page is scrolled for it
    _MIN_SIZE = (720, 440)
    _MODAL = False

    def __init__(self, parent, logger: logging.Logger):
        super().__init__(parent, t("settings_title"))
        self._logger = logger
        self._active_tab = ""
        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        self._content_container = None  # the page on display, in self._page_area
        self._applying_dir = False
        self._browsing = False
        self._chooser = None  # the running chooser of the desktop, its poll and what keeps clicks off
        self._chooser_poll_id = None
        self._chooser_shield = None
        self._dir_entry = None  # widgets of the General tab: there only while that tab is displayed
        self._status_lbl = None
        self._save_failed = False  # the last save of settings.json did not work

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

    def _save_settings(self):
        """Config.save_settings(), reporting a failure (the change then lasts only until the app closes)."""
        self._save_failed = not Config.save_settings()
        if self._save_failed:
            self._logger.error("Cannot save %s: the change lasts only until the app is closed.", Config.SETTINGS_FILE)
        self._show_save_status()

    def _show_save_status(self):
        """The line under the folder field (General tab): whether the last save worked."""
        if _alive(self._status_lbl):
            self._status_lbl.configure(
                text=t("status_save_failed" if self._save_failed else "status_autosaved"),
                text_color=Theme.ERROR if self._save_failed else Theme.HINT,
            )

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
        sidebar = ctk.CTkFrame(self, width=140, corner_radius=0, fg_color=Theme.BG, border_width=0)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.pack_propagate(False)
        sidebar.grid_propagate(False)

        # 1px vertical divider separating sidebar and content area
        ctk.CTkFrame(self, width=1, corner_radius=0, fg_color=Theme.BORDER).grid(row=0, column=1, sticky="ns")

        self._sidebar_header_lbl = ctk.CTkLabel(
            sidebar,
            text=t("settings_sidebar_header"),
            font=Theme.font(22, bold=True),
            text_color=Theme.TEXT,
            anchor="w",
        )
        self._sidebar_header_lbl.pack(fill="x", padx=14, pady=(24, 18))

        for key in ("General", "Advanced", "About"):
            btn = ctk.CTkButton(
                sidebar,
                text=t(f"tab_{key.lower()}"),
                font=Theme.font(13),
                anchor="w",
                width=60,
                height=36,
                corner_radius=Theme.CORNER_RADIUS,
                fg_color="transparent",
                text_color=Theme.MUTED,
                hover_color=Theme.BOX_BG,
                command=lambda k=key: self._show_tab(k),
            )
            btn.pack(fill="x", padx=10, pady=2)
            self._nav_buttons[key] = btn

    def _build_content_area(self):
        self._page_area = ScrollableFrame(
            self,
            fg_color="transparent",
            corner_radius=0,
            scrollbar_button_color=Theme.BORDER,
            scrollbar_button_hover_color=Theme.HINT,
        )
        self._page_area.grid(row=0, column=2, sticky="nsew", padx=28, pady=24)
        self._page_area.grid_columnconfigure(0, weight=1)

    def _add_page_header(self, title_key: str):
        ctk.CTkLabel(
            self._content_container,
            text=t(title_key),
            font=Theme.font(22, bold=True),
            text_color=Theme.TEXT,
            anchor="w",
        ).pack(fill="x", pady=(0, 20))

    def _add_section_card(self, section_key: str, bottom_pad: int = 16) -> ctk.CTkFrame:
        ctk.CTkLabel(
            self._content_container,
            text=t(section_key),
            font=Theme.font(13, bold=True),
            text_color=Theme.TEXT,
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        card = ctk.CTkFrame(
            self._content_container,
            fg_color=Theme.BOX_BG,
            border_width=1,
            border_color=Theme.BORDER,
            corner_radius=Theme.CORNER_RADIUS,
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
        row.title_label = ctk.CTkLabel(
            left, text=title, font=Theme.font(13, bold=True), text_color=Theme.TEXT, anchor="w"
        )
        row.title_label.pack(anchor="w")
        if subtitle:
            note = ctk.CTkLabel(
                left, text=subtitle, font=Theme.font(11), text_color=Theme.MUTED, anchor="w", justify="left"
            )
            note.pack(anchor="w", pady=(2, 0))

            # A narrow window cut its end off, behind the control: there it goes on over more lines.
            def fit(event):
                beside = sum(control.winfo_reqwidth() + 8 for control in row.grid_slaves(row=0, column=1))
                text = break_lines(subtitle, note._label, event.width - beside)
                if text != note.cget("text"):
                    note.configure(text=text)

            row.bind("<Configure>", fit)
        return row

    def _show_tab(self, tab_key: str, again: bool = False):
        """again: also the tab on display is built anew (its language changed). A click on it leaves it as it is."""
        self._commit_pending_dir()
        if tab_key == self._active_tab and not again:
            return
        previous, self._active_tab = self._active_tab, tab_key

        # Built and laid out behind the page on display, which then goes: building takes a tenth of a second or two, and
        # the half-built page was seen all that time.
        old, self._content_container = self._content_container, ctk.CTkFrame(self._page_area, fg_color="transparent")
        self._content_container.grid(row=0, column=0, sticky="nsew")
        if old is not None:
            self._content_container.lower(old)
        renderers = {
            "General": self._render_general,
            "Advanced": self._render_advanced,
            "About": self._render_about,
        }
        if tab_key in renderers:
            renderers[tab_key]()
        self.update_idletasks()

        for k in {previous, tab_key} - {""}:  # the third button stays as it is: configure() makes it blink
            active = k == tab_key
            self._nav_buttons[k].configure(
                fg_color=Theme.HOVER if active else "transparent",
                hover_color=Theme.HOVER if active else Theme.BOX_BG,
                text_color=Theme.TEXT if active else Theme.MUTED,
                font=Theme.font(13, bold=active),
            )
        if old is not None:
            old.destroy()

    def _render_general(self):
        self._add_page_header("tab_general")

        # Section 1: Storage
        storage_card = self._add_section_card("section_storage", bottom_pad=16)
        item_row = self._add_card_row(storage_card, t("label_download_dir"))

        btn_row = ctk.CTkFrame(item_row, fg_color="transparent")
        btn_row.grid(row=0, column=1, sticky="e", padx=(10, 0))
        browse = outline_button(btn_row, t("btn_browse"), self._on_browse, 72, 30, 11)
        browse.pack(side="left", padx=(0, 6))
        outline_button(btn_row, t("btn_open"), self._on_open_folder, 72, 30, 11).pack(side="left", padx=(0, 6))
        outline_button(btn_row, t("btn_default"), self._on_reset, 72, 30, 11).pack(side="left")
        level_text(browse._text_label, 30, item_row.title_label)

        ctk.CTkFrame(storage_card, fg_color=Theme.BORDER, height=1).pack(fill="x", padx=16, pady=(0, 12))

        entry_frame = ctk.CTkFrame(storage_card, fg_color="transparent")
        entry_frame.pack(fill="x", padx=16, pady=(0, 14))
        entry_frame.grid_columnconfigure(0, weight=1)

        self._dir_entry = PathEntry(
            entry_frame,
            font=Theme.font(12),
            fg_color=Theme.BOX_BG,
            text_color=Theme.TEXT,
            border_color=Theme.BORDER,
            border_width=1,
            height=34,
            corner_radius=Theme.CORNER_RADIUS,
        )
        self._dir_entry.grid(row=0, column=0, sticky="ew")
        self._dir_entry.insert(0, Config.DOWNLOAD_DIR)
        self._dir_entry.bind("<FocusOut>", lambda e: self._on_focus_out())
        self._dir_entry.bind("<Return>", lambda e: self._on_save() or "break")  # "break": no line break typed

        self._status_lbl = ctk.CTkLabel(storage_card, text="", font=Theme.font(10), anchor="w")
        self._status_lbl.pack(fill="x", padx=16, pady=(0, 12))
        self._show_save_status()  # as the last save went, also on a page that is built again

        # Section 2: Interface
        lang_card = self._add_section_card("section_interface", bottom_pad=12)
        lang_row = self._add_card_row(lang_card, t("label_language"))
        self._lang_opt = option_menu(
            lang_row,
            list(LANGUAGE_OPTIONS.keys()),
            LANGUAGE_LABELS.get(Config.LANGUAGE, "English"),
            self._on_language_change,
            width=120,
        )
        style_row = self._add_card_row(lang_card, t("label_style"))
        self._style_switch = StyleSwitch(style_row, self._on_style_change)
        # The icons have no line of text: their title moves as the one of the language does.
        level_text(self._lang_opt._text_label, 30, lang_row.title_label, style_row.title_label)

    def _render_advanced(self):
        self._add_page_header("tab_advanced")

        card1 = self._add_section_card("section_network")
        row1 = self._add_card_row(card1, t("label_max_retries"), t("desc_max_retries"))
        # settings.json takes 1 to 10: a value set there by hand is one of the choices too, not just shown.
        self._retry_opt = option_menu(
            row1,
            [str(n) for n in sorted({1, 2, 3, 5, Config.MAX_RETRIES})],
            str(Config.MAX_RETRIES),
            self._on_retry_change,
            width=80,
        )

        card2 = self._add_section_card("section_media")
        row2 = self._add_card_row(card2, t("label_container_format"), t("desc_container_format"))
        self._fmt_opt = option_menu(
            row2, list(Config.SUPPORTED_FORMATS), Config.MERGE_FORMAT, self._on_format_change, width=90
        )

        card3 = self._add_section_card("section_login")
        row3 = self._add_card_row(card3, t("label_other_sites_browser"), t("desc_other_sites_browser"))
        self._browser_opt = option_menu(
            row3,
            [t("opt_off"), *Config.SUPPORTED_BROWSERS],
            Config.OTHER_SITES_BROWSER or t("opt_off"),
            self._on_other_sites_browser_change,
            width=110,
        )

    def _render_about(self):
        self._add_page_header("tab_about")
        card = self._add_section_card("section_env")

        # The file in the project folder, as the README says. Not Config.FFMPEG_EXE: where ffmpeg cannot be downloaded,
        # dependencies.py points that at the system's.
        ffmpeg = os.path.join(Config.BASE_PATH, "ffmpeg")
        rows = [
            (t("about_version_title"), __version__),
            (t("about_ytdlp_title"), t("badge_ready") if os.path.exists(Config.YT_DLP_EXE) else t("badge_missing")),
            (t("about_ffmpeg_title"), t("badge_ready") if os.path.exists(ffmpeg) else t("badge_missing")),
            (t("about_env_title"), platform.system()),
        ]

        for i, (title, badge) in enumerate(rows):
            r = self._add_card_row(card, title, pady=14)
            value = ctk.CTkLabel(r, text=badge, font=Theme.font(12), text_color=Theme.MUTED, anchor="e")
            value.grid(row=0, column=1, sticky="e")
            level_text(value._label, value.cget("height"), r.title_label)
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
            problem = folder_name_problem(path)  # before creating it: a refused name left an empty folder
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
                    shown = path.encode("utf-8", "replace").decode()  # a bad encoding cannot be displayed
                    message = t("msg_dir_bad_name", path=shown)
                else:
                    message = t("msg_dir_not_writable", error=problem[1])
                CustomMessageBox(self, t("dlg_error"), message).show()
                return False
            Config.DOWNLOAD_DIR = path
            Config.MISSING_DOWNLOAD_DIR = None  # an explicit choice replaces a folder that was missing
            self._save_settings()
            self._set_dir_entry(path)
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
            initial = Config.BASE_PATH
        self._browsing = True
        if not (Config.CHOOSER_SCRIPT and self._start_chooser(initial)):
            self._browse_with_tk(initial)

    def _start_chooser(self, initial: str) -> bool:
        """Starts the folder chooser of the desktop (chooser.py); False if it cannot be started. The window goes on
        being drawn, but takes no clicks until the chooser is done, as with a modal dialog."""
        command = [
            sys.executable,
            "-I",
            Config.CHOOSER_SCRIPT,
            t("dlg_select_dir"),
            t("btn_ok"),
            initial,
            str(self.winfo_id()),
        ]
        try:
            self._chooser = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=host_env(),
            )
        except OSError as e:
            self._logger.debug("Cannot start the folder chooser of the desktop: %s", e)
            return False
        self._chooser_shield = tk.Frame(self, width=1, height=1)  # gets every click, and does nothing with it
        self._chooser_shield.place(x=0, y=0)
        try:
            self._chooser_shield.grab_set()
        except tk.TclError:
            pass  # refused while another mouse button is held down: the chooser runs all the same
        self._watch_chooser(initial)
        return True

    def _watch_chooser(self, initial: str):
        if self._chooser.poll() is None:
            self._chooser_poll_id = self.after(100, self._watch_chooser, initial)
            return
        status, chosen = self._chooser.returncode, os.fsdecode(self._chooser.stdout.read())
        self._close_chooser()
        if status in (0, 1):  # a folder, or none chosen
            self._take_folder(chosen)
        else:  # the desktop has no chooser
            self._logger.debug("Cannot use the folder chooser of the desktop (exit code %d): using Tk's own.", status)
            self._browsing = True
            self._browse_with_tk(initial)

    def _close_chooser(self):
        """Ends the chooser of the desktop, if one runs, and its window with it; the clicks come back."""
        if self._chooser is None:
            return
        if self._chooser_poll_id is not None:
            self.after_cancel(self._chooser_poll_id)
            self._chooser_poll_id = None
        if self._chooser.poll() is None:  # not collected yet: the group number is still its own
            try:
                os.killpg(self._chooser.pid, signal.SIGKILL)
            except OSError:
                pass
            self._chooser.wait()
        self._chooser.stdout.close()
        self._chooser = None
        self._chooser_shield.destroy()
        self._browsing = False

    def _browse_with_tk(self, initial: str):
        """Tk's own folder chooser, for a desktop without one."""
        self.after(0, self._lock_chooser_field)  # runs in the chooser's own event loop, once it is made
        try:
            # Cancelling it returns an empty string or an empty tuple, so test for truth, not for "".
            chosen = filedialog.askdirectory(parent=self, initialdir=initial, title=t("dlg_select_dir"))
        finally:
            self._browsing = False
        self._take_folder(chosen)

    def _take_folder(self, chosen):
        if chosen and self.winfo_exists():
            self._apply_dir(chosen, exact=True)
            self.lift()
            self.focus()

    def destroy(self):
        self._close_chooser()
        super().destroy()

    def _lock_chooser_field(self):
        """Tk's folder chooser shows the path in a ttk entry, which has the defect the folder field had: editing it next
        to an emoji crashed the program in a stress test. Without the TEntry bindings nothing can be typed into it (a
        new folder is typed into the folder field), while the chooser still writes the folder that is open into it."""
        try:
            entry = self.tk.globalgetvar("::tk::dialog::file::__tk_choosedir(ent)")
            self.tk.call(
                "bindtags",
                entry,
                [tag for tag in self.tk.splitlist(self.tk.call("bindtags", entry)) if tag != "TEntry"],
            )
        except tk.TclError:
            pass  # no such chooser (another Tk): it is left as it is

    def _on_reset(self):
        self._apply_dir(Config.BASE_PATH, exact=True)

    def _on_open_folder(self):
        if not self._commit_pending_dir():
            return  # the folder typed was refused: do not show the old one as if it were it
        folder = Config.DOWNLOAD_DIR
        if not os.path.exists(folder):
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as e:
                self._logger.error("Cannot create the download folder %s: %s", folder, e)
                return
        try:
            proc = subprocess.Popen(
                ["xdg-open", folder],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=host_env(),
            )
        except OSError as e:
            self._logger.error("Cannot start xdg-open: %s", e)
            return

        def report():
            status = proc.wait()
            if status:
                self._logger.warning("xdg-open could not open %s (exit code %d)", folder, status)

        threading.Thread(target=report, daemon=True).start()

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
                    self._status_lbl.configure(text=t("status_folder_pending"), text_color=Theme.HINT)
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
            "msg_settings_busy", lambda: self._set_option("_retry_opt", str(Config.MAX_RETRIES))
        ):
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
            "msg_settings_busy", lambda: self._set_option("_fmt_opt", Config.MERGE_FORMAT)
        ):
            return
        if value in Config.SUPPORTED_FORMATS:
            Config.MERGE_FORMAT = value
            self._save_settings()
            self._logger.info("Merge format set to: %s", Config.MERGE_FORMAT)

    def _on_other_sites_browser_change(self, value: str):
        if self._refuse_while_downloading(
            "msg_settings_busy", lambda: self._set_option("_browser_opt", Config.OTHER_SITES_BROWSER or t("opt_off"))
        ):
            return
        browser = "" if value == t("opt_off") else value
        if browser == "" or browser in Config.SUPPORTED_BROWSERS:
            Config.OTHER_SITES_BROWSER = browser
            self._save_settings()
            self._logger.info("Browser for other sites set to: %s", browser or "off")

    def _on_style_change(self, style: str):
        if style == Config.STYLE:
            return
        Config.STYLE = style
        self._save_settings()
        self._logger.info("Appearance set to: %s", style)
        self.master.refresh_style()
        self._style_switch.paint(style)

    def _refresh_language(self):
        self.title(t("settings_title"))
        self._sidebar_header_lbl.configure(text=t("settings_sidebar_header"))
        for key, btn in self._nav_buttons.items():
            btn.configure(text=t(f"tab_{key.lower()}"))
        self._show_tab(self._active_tab, again=True)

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
    _BAR_HEIGHT = 44  # the log and the start button beside it
    _POLL_MS = 100
    _AUTOSAVE_MS = 2000  # how soon a change of the queue box reaches download_queue.txt

    def __init__(self):
        Config.load_settings()
        ctk.set_appearance_mode(appearance_mode())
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
        self._download_thread: DownloadThread | None = None  # that of the last batch
        self._updating = False
        self._closing = False
        self._confirming = False  # True when the exit-confirmation dialog is open.
        self._poll_id = None
        self._gui_handler = None  # the log handler of the window, made by _init_logger()
        self._prev_handlers = {}  # signal -> the handler it had before _install_signal_handlers()
        self._settings_window = None  # child windows / popup menu while open
        self._log_window = None
        self._custom_menu = None
        self._list_loaded = False  # until then the queue box does not stand for download_queue.txt (another instance's)
        self._autosave_id = None  # the pending after() of _autosave(), if any
        self._save_failed = False  # the last _save_list()
        self._other_lines: list[str] = []  # lines of the queue box without a supported URL, kept through a batch
        self._progress = self._shown_progress = None  # arguments of _on_download_progress(); None: nothing downloads
        # Callables queued by worker threads, executed in the Tk main loop.
        self._ui_calls: queue.SimpleQueue = queue.SimpleQueue()

        self._build_layout()
        try:
            self._init_logger()
        except OSError as e:  # the log file cannot be opened: e.g. left by a run with sudo, like the lock file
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
        if orphans:
            self._logger.warning("Stopped %d leftover yt-dlp process group(s) from an earlier run.", orphans)
        ProcessManager.remove_leftover_tmpdirs()  # what the children of that run left in the temporary folder

        # Before anything reads them: an updated project may still have its queue under the earlier file name.
        rename_old_data_files(self._logger)

        # What a write killed before its rename left behind (Config.load_settings() does the same for settings.json).
        for path in (
            Config.LIST_FILE,
            Config.PROCESSING_FILE,
            Config.FAILED_FILE,
            *(os.path.join(Config.BASE_PATH, site.cookies_name) for site in SITES if site.cookies_name),
        ):
            remove_stale_temp_files(path)

        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        self._install_signal_handlers()
        self.bind_all("<Button-1>", self._check_menu_close, add="+")
        self._load_initial_list()

        # Disable start button during update
        self._updating = True
        self._start_btn.configure(state="disabled", fg_color=Theme.BOX_BG, text=t("btn_checking_updates"))
        threading.Thread(target=self._startup_update, daemon=True).start()

    def report_callback_exception(self, exc, value, traceback):
        """Tk calls this for an exception in a callback (a button, an event, after()). It only printed it to stderr,
        which start.sh sends to startup_error.log: deleted at the next launch."""
        logging.getLogger("inamber").error("UI callback failed", exc_info=(exc, value, traceback))

    # --- Termination signals ---
    def _install_signal_handlers(self):
        """kill / pkill / system shutdown (SIGTERM), Ctrl+C (SIGINT) and a closed terminal (SIGHUP) used to end the
        process at once, while yt-dlp (in its own session) kept downloading as an orphan. Close like the window's [X]
        instead.

        Only signals still at their default action are taken over: nohup / '&' may have made them ignored.
        """
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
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
            pass  # already being destroyed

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
        try:
            self._show_progress()
        except Exception:  # like a callback above: whatever is wrong with the progress, this loop must go on
            self._logger.exception("UI callback failed")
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
        if self._gui_handler:  # not made yet when the log file could not be opened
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
            self._start_btn.configure(state="normal", fg_color=Theme.ACCENT, text=t("btn_download"))

    def _load_initial_list(self):
        queue_mgr = QueueManager(self._logger)
        lists = []
        unreadable = []  # the new names of the files that could not be read
        # Each on its own: one that cannot be read must not keep the other one out of the window.
        for path, load in (
            (Config.PROCESSING_FILE, queue_mgr.load_unfinished),
            (Config.LIST_FILE, lambda: read_lines(Config.LIST_FILE)),
        ):
            try:
                lists.append(load())
            except OSError as e:
                self._logger.error("Failed to load initial list: %s", e)
                lists.append([])
                # Closing the window, or a download, writes the file anew: keep what it holds under another name.
                kept = f"{path}.{time.strftime('%Y%m%d-%H%M%S')}.unreadable"
                try:
                    os.rename(path, kept)
                except OSError as error:
                    self._logger.error(
                        "Cannot rename %s to %s: %s", os.path.basename(path), os.path.basename(kept), error
                    )
                else:
                    unreadable.append(kept)
                    self._logger.error(
                        "%s could not be read and is kept as %s. What it holds is not in the list.",
                        os.path.basename(path),
                        os.path.basename(kept),
                    )
        unfinished, pending = lists
        urls = merge_unique(unfinished, pending)
        source = "download_queue.txt"
        if unfinished:
            # Hand the crash-resume queue over to download_queue.txt (the editable list). Otherwise
            # a stale .processing.list was reloaded on every launch, even after the user
            # cleared the list.
            source = ".processing.list (crash-resume) + download_queue.txt"
            try:
                atomic_write_lines(Config.LIST_FILE, urls)
                queue_mgr.clear()
            except OSError as e:  # e.g. a full disk: both files stay as they are, the box gets what is in them
                self._logger.error("Cannot save download_queue.txt: %s", e)

        if urls:
            self._listbox.insert("end", "\n".join(urls) + "\n")
            self._refresh_count()
            # Counted as the header counts: the saved list also holds lines without a URL to download (a note).
            count = len(self._get_valid_urls())
            if count:
                self._logger.info("Loaded %d unfinished URL(s) from %s.", count, source)
        self._list_loaded = True
        if unreadable:  # said once the window is there, and never before the list is: closing saves what the box holds
            self.after(self._POLL_MS, self._tell_unreadable, unreadable)

    def _tell_unreadable(self, files: list[str]):
        CustomMessageBox(self, t("dlg_warning"), t("msg_list_unreadable", files="\n".join(files))).show()

    def _save_list(self) -> bool:
        """Writes the queue box to download_queue.txt. False, and a line in the log, if it cannot."""
        # As shown: a note, or a link that is not a supported URL, must not vanish when the window closes.
        lines = merge_unique(self._box_lines())
        try:
            # An unchanged file is left alone, as by DownloadThread: nothing is lost when it could not be written.
            if read_lines(Config.LIST_FILE) != lines:
                atomic_write_lines(Config.LIST_FILE, lines)
        except OSError as e:
            if not self._save_failed:  # once, not each time _autosave() tries again
                self._logger.error("Cannot save download_queue.txt: %s", e)
            self._save_failed = True
            return False
        self._save_failed = False
        return True

    def _autosave(self):
        self._autosave_id = None
        # While downloading, download_queue.txt holds what is not in the batch (see DownloadThread).
        if not self._is_downloading and not self._save_list():
            self._autosave_id = self.after(self._AUTOSAVE_MS, self._autosave)  # until there is room again

    def _on_closing(self, confirm: bool = True):
        """confirm=False (closing on a signal): no dialogs, they would block the shutdown."""
        if self._closing or (confirm and self._confirming):
            return
        if confirm and self._is_downloading:
            self._confirming = True  # wait_window() keeps the event loop running
            try:
                answer = CustomMessageBox(self, t("dlg_warning"), t("msg_force_close"), yes_no=True).show()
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
        if self._is_downloading:  # the queue is in .processing.list then, kept by the download thread
            self._logger.warning("User forced termination. Cleaning up background processes...")
        elif not self._save_list() and confirm:
            self._confirming = True  # as above: a second [X] must not open a second dialog
            try:
                answer = CustomMessageBox(self, t("dlg_warning"), t("msg_close_unsaved"), yes_no=True).show()
            finally:
                self._confirming = False
            if not answer:
                return

        ProcessManager.kill_all()
        # The download has been stopped, but its thread may still be deleting what a segmented one left behind (see
        # downloader._remove_segmented_leftovers), and it dies with the program.
        if self._download_thread:
            self._download_thread.join(5)

        self._logger.info("Application closed.")
        self._lock.release()
        self._shutdown_ui()

    # --- Layout ---
    def _build_layout(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_list_frame()
        self._build_bottom_bar()

        self._toggle_widgets = [self._clear_btn, self._settings_btn, self._listbox]

    def _section_header(self, parent, row: int) -> ctk.CTkFrame:
        """A transparent header row: label on the left, a button bar on the right."""
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=row, column=0, padx=0, pady=(12, 4), sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        return header

    def _build_header(self):
        frame = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        # 2 pixels left of everything below: a font leaves that much free in front of an "I", whose stem now stands
        # exactly over the left edge of the boxes.
        frame.grid(row=0, column=0, padx=(22, 24), pady=(15, 4), sticky="ew")

        ctk.CTkLabel(frame, text="InAmber", font=Theme.font(24, bold=True), text_color=Theme.TEXT, anchor="w").pack(
            anchor="w"
        )

    def _build_list_frame(self):
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=1, column=0, padx=24, pady=(0, 6), sticky="nsew")
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(1, weight=1)

        header = self._section_header(frame, 0)
        self._count_label = ctk.CTkLabel(
            header, text=t("queue_count", count=0), font=Theme.font(), text_color=Theme.MUTED, anchor="w"
        )
        self._count_label.grid(row=0, column=0, sticky="w")

        btn_bar = ctk.CTkFrame(header, fg_color="transparent")
        btn_bar.grid(row=0, column=1, sticky="e")

        self._clear_btn = outline_button(btn_bar, t("btn_clear_list"), self._on_clear_list, 80, 30, 12)
        self._clear_btn.pack(side="left", padx=(0, 8))

        self._settings_btn = outline_button(btn_bar, t("btn_settings"), self._on_settings, 80, 30, 12)
        self._settings_btn.pack(side="left")

        self._listbox = text_box(frame, wrap="none")
        self._listbox.grid(row=1, column=0, padx=0, pady=(0, 14), sticky="nsew")
        self._listbox.bind("<<Paste>>", paste_over_selection)
        # The count follows the text itself, not keys and buttons: a middle-click paste arrives when the program that
        # owns the selection answers, later than any recount right after the click.
        self._listbox.bind("<<Modified>>", self._on_list_modified)
        self._listbox.bind("<ButtonRelease-3>", self._on_listbox_right_click)
        # Over the empty box, just behind its text cursor; the box gets the clicks ("break": and keeps the focus).
        self._placeholder = ctk.CTkLabel(self._listbox, text="", height=20, font=Theme.font(), text_color=Theme.HINT)
        for event in ("<Button-1>", "<ButtonRelease-2>", "<ButtonRelease-3>"):
            self._placeholder.bind(
                event,
                lambda e, event=event: (
                    self._listbox._textbox.event_generate(event, x=0, y=0, rootx=e.x_root, rooty=e.y_root) or "break"
                ),
            )
        self._refresh_count()

    def _build_bottom_bar(self):
        """The log, one line high (the newest record; a double click opens all of it), and the start button."""
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=2, column=0, padx=24, pady=(0, 24), sticky="ew")
        frame.grid_columnconfigure(0, weight=1)

        self._log_box = text_box(frame, height=self._BAR_HEIGHT, state="disabled", wrap="none", scrollbars=False)
        self._log_box.grid(row=0, column=0, padx=(0, 12), sticky="ew")
        self._download_line = DownloadLine(frame, height=self._BAR_HEIGHT)
        self._download_line.grid(row=0, column=0, padx=(0, 12), sticky="ew")  # in the same place, over the log
        self._download_line.hide()
        self._fit_log_to_one_line()

        self._start_btn = ctk.CTkButton(
            frame,
            text=t("btn_download"),
            width=148,
            height=self._BAR_HEIGHT,
            font=Theme.font(14, bold=True),
            fg_color=Theme.ACCENT,
            hover_color=Theme.ACCENT_HOVER,
            text_color=Theme.ON_ACCENT,
            text_color_disabled=Theme.HINT,
            corner_radius=Theme.CORNER_RADIUS,
            command=self._on_start_download,
        )
        self._start_btn.grid(row=0, column=1)

    def _fit_log_to_one_line(self):
        text, canvas = self._log_box._textbox, self._log_box._canvas
        # Room for exactly one line, in the middle: CustomTkinter keeps the corner radius free around the text.
        line = font_info(text, "metrics", "-linespace")
        margin = Theme.CORNER_RADIUS + int(text.cget("borderwidth"))
        self._log_box.configure(pady=max((self._BAR_HEIGHT - line) // 2 - margin, 0))
        # The wheel moves by whole lines: Tk's own step of 50 pixels would stop between two of them.
        for sequence, step in (("<Button-4>", -1), ("<Button-5>", 1)):
            text.bind(sequence, lambda e, step=step: text.yview_scroll(step, "units") or "break")
        for part in (text, canvas):  # the canvas is the rim around the text
            part.configure(cursor="hand2")
        for part in (text, canvas, *self._download_line.parts):
            # "break": Tk's own double click would select the word under the pointer.
            part.bind("<Double-Button-1>", lambda e: self._on_expand_log() or "break")

    def refresh_language(self):
        self._close_custom_menu()
        self._refresh_count()
        self._clear_btn.configure(text=t("btn_clear_list"))
        self._settings_btn.configure(text=t("btn_settings"))
        self._start_btn.configure(text=self._start_btn_text())
        if _alive(self._log_window):
            self._log_window.title(t("log_expanded_title"))
        self._gui_handler.refresh_language()

    def refresh_style(self):
        ctk.set_appearance_mode(appearance_mode())  # every CustomTkinter widget takes its other colour
        self._gui_handler.refresh_colors()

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
        if not _HAS_SCALING_DICT:
            self._logger.warning(
                "CustomTkinter %s has no window_dpi_scaling_dict: closed windows stay in memory.", ctk.__version__
            )
        self._logger.info("Download folder: %s", Config.DOWNLOAD_DIR)
        if Config.MISSING_DOWNLOAD_DIR:
            self._logger.warning(
                "Saved download folder not found (drive not connected?): %s", Config.MISSING_DOWNLOAD_DIR
            )
        if Config.SETTINGS_PROBLEM:
            self._logger.warning(
                "Cannot use %s (%s): the default settings apply, and the next change of a setting replaces the file.",
                Config.SETTINGS_FILE,
                Config.SETTINGS_PROBLEM,
            )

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
        if self._listbox.tag_ranges("sel"):  # as with Ctrl+V: the clipboard replaces the selected text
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

        self._custom_menu = Popup(self)

        def menu_item(text, command, pady):
            ctk.CTkButton(
                self._custom_menu,
                text=text,
                fg_color="transparent",
                text_color=Theme.TEXT,
                hover_color=Theme.HOVER,
                corner_radius=Theme.CORNER_RADIUS,
                height=32,
                anchor="w",
                command=command,
            ).pack(fill="x", padx=4, pady=pady)

        menu_item(t("menu_paste_url"), self._on_context_paste, (4, 2))
        ctk.CTkFrame(self._custom_menu, fg_color=Theme.BORDER, height=1).pack(fill="x", padx=4, pady=2)
        menu_item(t("btn_clear_list"), self._on_clear_list, (2, 4))

        mw, mh = self._custom_menu.needed_size()
        x = max(0, min(event.x_root - self.winfo_rootx(), self.winfo_width() - mw - 8))
        y = max(0, min(event.y_root - self.winfo_rooty(), self.winfo_height() - mh - 8))
        self._custom_menu.show(x, y)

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

    def _on_list_modified(self, event):
        if self._listbox.edit_modified():  # Tk reports the reset of the flag with this event, too
            self._listbox.edit_modified(False)  # or Tk reports no later change
            self._refresh_count()

    def _refresh_count(self):
        valid_urls = self._get_valid_urls()
        self._count_label.configure(text=t("queue_count", count=len(valid_urls)))
        self._placeholder.configure(text=t("placeholder_urls"))
        if self._listbox.compare("end-1c", "==", "1.0"):
            self._placeholder.place(x=12, y=9)
        else:
            self._placeholder.place_forget()
        # Saved soon after a change, too: a log-out or a closed terminal can end the program without Download or [X].
        if self._list_loaded and self._autosave_id is None:
            self._autosave_id = self.after(self._AUTOSAVE_MS, self._autosave)

    def _start_btn_text(self) -> str:
        if self._is_downloading:
            return t("btn_stop")
        return t("btn_checking_updates") if self._updating else t("btn_download")

    def _set_ui_state(self, downloading: bool):
        state = "disabled" if downloading else "normal"
        for w in self._toggle_widgets:
            w.configure(state=state)
        # While downloading the same button stops the download instead of being disabled.
        self._start_btn.configure(
            state="normal", fg_color=Theme.ACCENT, text=t("btn_stop") if downloading else t("btn_download")
        )

    def _on_stop_download(self):
        self._logger.info("Download stopped by the user.")
        self._start_btn.configure(state="disabled", fg_color=Theme.BOX_BG)  # until the worker has wound down
        ProcessManager.cancel()

    def _on_start_download(self):
        if self._is_downloading:
            self._on_stop_download()
            return
        if self._updating:
            return
        if _alive(self._settings_window) and not self._settings_window._commit_pending_dir():
            return  # the folder typed in Settings was refused, with a message: nothing starts in the old one
        urls = self._get_valid_urls()
        if not urls:
            CustomMessageBox(self, t("dlg_notice"), t("msg_no_valid_url")).show()
            return

        self._close_custom_menu()
        # Not downloaded, but the user's: they stay in download_queue.txt (DownloadThread) and come back into the list
        # when the batch ends (see _reset_controls).
        self._other_lines = [line for line in self._box_lines() if not extract_urls(line)]
        self._is_downloading = True
        self._set_ui_state(downloading=True)

        self._logger.info("=" * 44)
        self._logger.info("Starting download task for %d URL(s).", len(urls))

        ProcessManager.clear_cancel()
        thread = DownloadThread(
            urls=urls,
            on_finish=self._on_download_done,
            on_progress=self._on_download_progress,
            other_lines=self._other_lines,
        )
        try:
            thread.start()
        except RuntimeError as e:  # the system has no room for one more thread
            self._logger.error("Cannot start the download: %s", e)
            self._is_downloading = False
            self._set_ui_state(downloading=False)
            return
        self._download_thread = thread

    def _on_download_done(self, pending: list[str]):
        # Called from the worker thread.
        self._call_in_ui(self._reset_controls, pending)

    def _on_download_progress(self, progress: Progress | None, number: int, count: int):
        # Called from another thread, up to hundreds of times a second: _poll_ui() shows the newest one.
        self._progress = (progress, number, count) if progress else None

    def _show_progress(self):
        if self._progress == self._shown_progress:
            return
        self._shown_progress = self._progress
        if self._shown_progress is None:
            self._download_line.hide()
            return
        progress, number, count = self._shown_progress
        key = "progress_batch" if count > 1 else "progress_one"
        text = t(key, title=progress.title, number=number, count=count)
        if progress.total:
            fraction = min(progress.done / progress.total, 1.0)
            self._download_line.show(text, f"{int(fraction * 100)}%", fraction)
        else:
            self._download_line.show(text, f"{progress.done / 1_000_000:.1f} MB", 0.0)

    def _reset_controls(self, pending: list[str] | None = None):
        self._is_downloading = False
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
