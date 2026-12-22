"""
"Browse" opens the folder chooser of the desktop: inamber/chooser.py asks the desktop portal, and without one zenity or
kdialog; Settings runs it beside the window. The portal is played by this file, on a message bus of its own.
"""

import contextlib
import io
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

from common import (
    PROJECT,
    SANDBOX,
    Base,
    Config,
    force_close_app,
    install_fake_tools,
    process_alive,
)

from inamber import chooser

HAS_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
if HAS_DISPLAY:
    from test_settings import pump

    from inamber import gui

SCRIPT = os.path.join(PROJECT, "inamber", "chooser.py")


class Helper(Base):
    """chooser.py run as the program runs it, with a zenity and a kdialog of our own first on the PATH."""

    def setUp(self):
        super().setUp()
        self.calls_file = os.path.join(self.base, "calls")
        self.env = {**os.environ, "PATH": f"{self.base}:/usr/bin:/bin"}
        self.env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        self.fake("zenity", status=255)  # never the real ones of this machine
        self.fake("kdialog", status=255)

    def fake(self, name: str, output: str = "", status: int = 0):
        path = os.path.join(self.base, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                f"#!/bin/sh\nprintf '%s\\n' {name} \"$@\" >> {shlex.quote(self.calls_file)}\n"
                f"printf '%s\\n' {shlex.quote(output)}\nexit {status}\n"
            )
        os.chmod(path, 0o755)

    def programs_run(self) -> list[str]:
        try:
            with open(self.calls_file, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def run_helper(self, folder: str = "/tmp"):
        """Its exit status and output, for the chooser of *folder* with no window to tie it to."""
        run = subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT, "Pick a folder", "Take", folder, "0"],
            env=self.env,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(run.stderr, b"")
        return run.returncode, run.stdout


class TestWithoutAPortal(Helper):
    def test_zenity_is_asked_for_a_folder(self):
        self.fake("zenity", "/home/a/影片 ")  # the space at its end is part of the name
        self.assertEqual(self.run_helper(self.base), (0, "/home/a/影片 ".encode()))
        self.assertEqual(
            self.programs_run(),
            ["zenity", "--file-selection", "--directory", "--title=Pick a folder", f"--filename={self.base}/"],
        )

    def test_nothing_chosen_in_it(self):
        self.fake("zenity", status=1)
        self.fake("kdialog", "/never")
        self.assertEqual(self.run_helper(), (1, b""))
        self.assertNotIn("kdialog", self.programs_run())

    def test_kdialog_when_zenity_fails(self):
        self.fake("kdialog", "/home/a/videos")
        self.assertEqual(self.run_helper(self.base), (0, b"/home/a/videos"))
        calls = self.programs_run()
        self.assertEqual(
            calls[calls.index("kdialog") :],
            ["kdialog", "--title", "Pick a folder", "--getexistingdirectory", self.base],
        )

    def test_nothing_to_show(self):
        self.assertEqual(self.run_helper(), (2, b""))


class FakePortal(threading.Thread):
    """Answers on a message bus the way the desktop portal does."""

    def __init__(self, address: str, version: int = 4, status: int = 0, uri: str = "file:///tmp"):
        super().__init__(daemon=True)
        self.version, self.status, self.uri, self.requests = version, status, uri, []
        self.bus = chooser.Bus(address)
        self.bus.call(
            "/org/freedesktop/DBus", chooser.BUS, "RequestName", "su", chooser.PORTAL, 0, destination=chooser.BUS
        )
        self.start()

    def run(self):
        with contextlib.closing(self.bus):
            self.serve()

    def serve(self):
        while True:
            try:
                message_type, serial, fields, values = self.bus.receive()
            except OSError:  # the bus is gone, or nobody asked for long: the test is over
                return
            if message_type != 1:  # not a call
                continue
            caller = fields[7]
            back = [(5, ("u", serial)), (6, ("s", caller))]
            if fields[3] == "Get":
                self.bus.send(2, back, "v", [("u", self.version)])
            elif fields[3] == "OpenFile":
                self.requests.append(values)
                request = "/org/freedesktop/portal/desktop/request/test"
                self.bus.send(2, back, "o", [request])
                response = [
                    (1, ("o", request)),
                    (2, ("s", "org.freedesktop.portal.Request")),
                    (3, ("s", "Response")),
                    (6, ("s", caller)),
                ]
                results = [("choices", ("a(ss)", [["encoding", "utf8"]])), ("uris", ("as", [self.uri]))]
                self.bus.send(4, response, "ua{sv}", [self.status, results])


@unittest.skipUnless(shutil.which("dbus-daemon"), "dbus-daemon is not installed")
class TestWithThePortal(Helper):
    """A real dbus-daemon carries the messages: it drops a client whose bytes are not the protocol."""

    def setUp(self):
        super().setUp()
        config = os.path.join(self.base, "bus.conf")
        with open(config, "w", encoding="utf-8") as f:  # no service files: nothing of the machine is started
            f.write(
                f"<busconfig><type>session</type><listen>unix:path={self.base}/bus</listen><auth>EXTERNAL</auth>"
                '<policy context="default"><allow send_destination="*" eavesdrop="true"/>'
                '<allow eavesdrop="true"/><allow own="*"/></policy></busconfig>'
            )
        daemon = subprocess.Popen(
            ["dbus-daemon", f"--config-file={config}", "--nofork", "--print-address=1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.addCleanup(daemon.communicate)
        self.addCleanup(daemon.kill)
        self.env["DBUS_SESSION_BUS_ADDRESS"] = self.address = daemon.stdout.readline().strip()
        self.fake("zenity", "/from/zenity")

    def test_it_asks_the_portal_for_a_folder(self):
        uri = "file:///home/a/%E5%BD%B1%E7%89%87%20100%2541%FF%20"  # spaces, "%41" and a byte that is not UTF-8
        portal = FakePortal(self.address, uri=uri)
        self.assertEqual(self.run_helper("/home/a/舊"), (0, "/home/a/影片 100%41".encode() + b"\xff "))
        ((parent, title, options),) = portal.requests
        self.assertEqual((parent, title), ("", "Pick a folder"))
        options = dict(options)
        self.assertEqual((options["directory"], options["modal"], options["accept_label"]), (1, 1, "Take"))
        self.assertEqual(bytes(options["current_folder"]), "/home/a/舊".encode() + b"\0")
        self.assertEqual(self.programs_run(), [])

    def test_nothing_chosen_in_it(self):
        for status in (1, 2):  # cancelled, closed in another way
            with self.subTest(status=status):
                portal = FakePortal(self.address, status=status)
                self.assertEqual(self.run_helper(), (1, b""))
                self.assertEqual((len(portal.requests), self.programs_run()), (1, []))
                portal.bus._socket.shutdown(2)  # the next one can have the name
                portal.join(10)

    def test_a_place_that_is_not_a_folder_on_this_computer_is_not_taken(self):
        FakePortal(self.address, uri="sftp://host/videos")
        self.assertEqual(self.run_helper(), (1, b""))

    def test_an_old_portal_that_cannot_ask_for_folders(self):
        portal = FakePortal(self.address, version=2)
        self.assertEqual(self.run_helper(), (0, b"/from/zenity"))
        self.assertEqual(portal.requests, [])

    def test_a_bus_without_a_portal(self):
        self.assertEqual(self.run_helper(), (0, b"/from/zenity"))


class TestMessagesWithWrongLengths(Base):
    def test_a_value_is_not_read_past_the_end_of_the_message_or_of_its_array(self):
        for data, kind in (
            (struct.pack("<I", 10) + b"abc\0", "s"),  # a string longer than the message
            (struct.pack("<I", 3) + b"abc", "s"),  # cut off before its final NUL
            (b"\x09u\0", "g"),  # the same for a signature
            (struct.pack("<III", 6, 1, 2), "au"),  # an item that reaches past the end of its array
            (b"\x01\x02", "u"),  # a number that is cut off
            (struct.pack("<I", 8) + b"\x01\x02\x03\x04", "au"),  # an array longer than the message
            (struct.pack("<I", 0), "a{sv}"),  # cut off before the padding, which an empty array has too
            (struct.pack("<I4x", 4) + b"xxxx", "a()"),  # empty structs: reading them would never reach the end
            (bytes(8), "{}"),
            (bytes(8), "(u"),  # a bracket without its partner, or with that of the other kind
            (bytes(8), "(u}"),
            (bytes(8), "(a)"),  # an "a" without the type of its items
            (bytes(8), "a"),
            (bytes(8), "z"),  # no such type
            (bytes(8), ""),
            (b"\x02u)\0" + bytes(4), "v"),  # a signature with a bracket too many
            (b"\x02uu\0" + bytes(8), "v"),  # a variant of two values: the second would be left unread
        ):
            with self.subTest(data=data, kind=kind), self.assertRaisesRegex(OSError, "wrong"):
                chooser._unpack(data, 0, kind, "<")

    def test_a_length_beyond_what_the_protocol_allows_is_refused_before_it_is_read(self):
        for body, fields in (((1 << 27) + 1, 0), (0, (1 << 26) + 1)):
            bus = chooser.Bus.__new__(chooser.Bus)  # no connection: only what receive() reads
            bus._input = io.BytesIO(struct.pack("<4BIII", ord("l"), 4, 0, 1, body, 1, fields))
            with self.subTest(body=body, fields=fields), self.assertRaisesRegex(OSError, "wrong"):
                bus.receive()

    def test_a_signature_field_that_holds_no_signature(self):
        bus = chooser.Bus.__new__(chooser.Bus)
        header = struct.pack("<4BIII", ord("l"), 2, 0, 1, 0, 1, 8)  # no body, 8 bytes of fields
        bus._input = io.BytesIO(header + b"\x08\x01u\0" + struct.pack("<I", 5))  # field 8 holds a number
        with self.assertRaisesRegex(OSError, "wrong"):
            bus.receive()


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestTheWindowTheChooserIsTiedTo(Base):
    def ask(self, window: int) -> tuple[int, bytes, bytes]:
        """toplevel_window() in a process of its own: Xlib can end the one that asks it."""
        code = f"from inamber import chooser; print(chooser.toplevel_window({window}))"
        run = subprocess.run(
            [sys.executable, "-B", "-c", code], cwd=PROJECT, capture_output=True, timeout=60, check=False
        )
        return run.returncode, run.stdout.strip(), run.stderr

    def test_the_wrapper_of_a_window_of_tk(self):
        root = gui.tk.Tk()
        self.addCleanup(root.destroy)
        root.update()
        status, parent, errors = self.ask(root.winfo_id())
        self.assertEqual((status, errors), (0, b""))
        self.assertNotIn(int(parent), (0, root.winfo_id()))

    def test_a_window_that_is_not_there(self):
        self.assertEqual(self.ask(0x1FFFFFF0), (0, b"0", b""))


# What Settings runs in place of chooser.py: it says how it was started, waits for the answer of the test, and has a
# program of its own, like the helper its zenity.
FAKE_CHOOSER = textwrap.dedent("""\
    import os, subprocess, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    child = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL)
    with open(os.path.join(here, "started.tmp"), "w") as f:
        f.write("\\n".join([str(os.getpid()), str(child.pid), *sys.argv[1:]]))
    os.replace(os.path.join(here, "started.tmp"), os.path.join(here, "started"))
    answer = os.path.join(here, "answer")
    while not os.path.exists(answer):
        time.sleep(0.02)
    child.kill()
    with open(answer) as f:
        status, folder = f.read().split("\\n", 1)
    sys.stdout.write(folder)
    sys.exit(int(status))
    """)


@unittest.skipUnless(HAS_DISPLAY, "no display available")
class TestBrowseInTheSettingsWindow(Base):
    def setUp(self):
        super().setUp()
        install_fake_tools()
        self.target = tempfile.mkdtemp(prefix="chosen_", dir=SANDBOX)
        Config.CHOOSER_SCRIPT = os.path.join(self.base, "fake_chooser.py")
        with open(Config.CHOOSER_SCRIPT, "w", encoding="utf-8") as f:
            f.write(FAKE_CHOOSER)
        self.app = gui.App()
        self.addCleanup(force_close_app, self.app)
        self.app._on_settings()
        self.dlg = self.app._settings_window
        self.assertTrue(pump(self.app, self.dlg.winfo_viewable))

    def browse(self) -> list[str]:
        """Presses Browse; what the chooser was started with: its pid, that of its child and its arguments."""
        started = os.path.join(self.base, "started")
        for name in ("started", "answer"):
            if os.path.exists(os.path.join(self.base, name)):
                os.remove(os.path.join(self.base, name))
        self.dlg._on_browse()
        self.assertTrue(pump(self.app, lambda: os.path.exists(started), 20))
        with open(started, encoding="utf-8") as f:
            return f.read().split("\n")

    def answer(self, status: int, folder: str = ""):
        with open(os.path.join(self.base, "answer.tmp"), "w", encoding="utf-8") as f:
            f.write(f"{status}\n{folder}")
        os.replace(os.path.join(self.base, "answer.tmp"), os.path.join(self.base, "answer"))
        self.assertTrue(pump(self.app, lambda: self.dlg._chooser is None, 20))

    def test_the_folder_chosen_is_taken_and_the_window_waits_for_it(self):
        pid, _, *arguments = self.browse()
        self.assertEqual(arguments, ["Select Download Folder", "OK", self.base, str(self.dlg.winfo_id())])
        self.assertIs(self.app.grab_current(), self.dlg._chooser_shield)  # no click gets through
        self.dlg._on_browse()  # nor does a second one start
        self.assertEqual(str(self.dlg._chooser.pid), pid)
        self.answer(0, self.target)
        self.assertEqual((Config.DOWNLOAD_DIR, self.dlg._dir_entry.get()), (self.target, self.target))
        self.assertEqual((self.app.grab_current(), self.dlg._browsing), (None, False))

    def test_a_refused_grab_does_not_lose_the_chooser(self):
        with mock.patch.object(gui.tk.Frame, "grab_set", side_effect=gui.tk.TclError("grab failed")):
            self.browse()
        self.answer(0, self.target)
        self.assertEqual((Config.DOWNLOAD_DIR, self.dlg._browsing), (self.target, False))

    def test_nothing_chosen(self):
        with mock.patch.object(gui.filedialog, "askdirectory") as tk_chooser:
            self.browse()
            self.answer(1)
        self.assertEqual((Config.DOWNLOAD_DIR, self.app.grab_current(), tk_chooser.called), (self.base, None, False))

    def test_tks_own_chooser_where_the_desktop_has_none(self):
        with mock.patch.object(gui.filedialog, "askdirectory", return_value=self.target) as tk_chooser:
            self.browse()
            self.answer(2)
        self.assertEqual(tk_chooser.call_args.kwargs["initialdir"], self.base)
        self.assertEqual((Config.DOWNLOAD_DIR, self.dlg._browsing), (self.target, False))

    def test_falling_back_to_tks_chooser_is_logged(self):
        with mock.patch.object(gui.filedialog, "askdirectory", return_value=""):
            with self.assertLogs("inamber", "DEBUG") as logs:
                self.browse()
                self.answer(2)
            self.assertTrue(any("exit code 2" in line for line in logs.output), logs.output)
            no_start = mock.patch.object(gui.subprocess, "Popen", side_effect=OSError("no interpreter"))
            with no_start, self.assertLogs("inamber", "DEBUG") as logs:
                self.dlg._on_browse()
            self.assertTrue(any("no interpreter" in line for line in logs.output), logs.output)

    def test_closing_the_window_or_the_program_ends_the_chooser_and_what_it_started(self):
        errors = []
        with mock.patch.object(gui.App, "report_callback_exception", lambda app, *error: errors.append(error)):
            pid, child, *_ = self.browse()
            self.dlg._on_close()
            self.assertTrue(pump(self.app, lambda: not process_alive(int(pid)) and not process_alive(int(child))))
            self.assertIsNone(self.app.grab_current())
            pump(self.app, timeout=0.3)  # no poll of it is left to run
            self.app._on_settings()
            self.dlg = self.app._settings_window
            pid, child, *_ = self.browse()
            self.app._on_closing(confirm=False)
        self.assertEqual(errors, [])
        for number in (pid, child):
            self.assertFalse(process_alive(int(number)))


if __name__ == "__main__":
    unittest.main()
