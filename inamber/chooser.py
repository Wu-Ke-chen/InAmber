"""The folder chooser of the desktop, for "Browse" in Settings. A program of its own, so that nothing waits for it:

    python -I chooser.py TITLE OK_LABEL FOLDER TK_WINDOW

It asks the desktop portal (org.freedesktop.portal.FileChooser: the chooser of GNOME, KDE, Cinnamon, MATE, Xfce ...),
and without one zenity or kdialog. It writes the folder chosen to its output and exits with 0; 1: nothing was chosen;
2: there is no chooser to show. Ending it, with its process group, closes the chooser. Standard library only.
"""

import contextlib
import ctypes
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
from urllib.parse import unquote, unquote_to_bytes, urlsplit

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
FILE_CHOOSER = "org.freedesktop.portal.FileChooser"
BUS = "org.freedesktop.DBus"

# --- D-Bus: as much of the protocol as the portal needs, which the standard library does not speak ---
_FIXED = {"y": "B", "b": "I", "n": "h", "q": "H", "i": "i", "u": "I", "x": "q", "t": "Q", "d": "d", "h": "I"}
_ALIGN = {code: struct.calcsize("<" + form) for code, form in _FIXED.items()} | {
    "s": 4,
    "o": 4,
    "g": 1,
    "a": 4,
    "v": 1,
    "(": 8,
    "{": 8,
}
_BAD_SIGNATURE = "a message of the bus has a wrong type signature"


def _types(signature: str):
    """The complete types of a signature one by one: "sa{sv}u" gives "s", "a{sv}" and "u". OSError where a bracket has no
    partner, or an "a" no type of its items."""
    start = depth = 0
    for end, code in enumerate(signature, 1):
        depth += (code in "({") - (code in ")}")
        if depth < 0:
            break
        if code != "a" and not depth:
            yield signature[start:end]
            start = end
    if depth or start != len(signature):
        raise OSError(_BAD_SIGNATURE)


def _pack(out: bytearray, kind: str, value):
    """Appends *value* of the type *kind* to *out*, which starts where a message or its body does."""
    code = kind[0]
    out += bytes(-len(out) % _ALIGN[code])
    if code in _FIXED:
        out += struct.pack("<" + _FIXED[code], value)
    elif code in "sog":
        data = value.encode("utf-8", "replace")
        out += struct.pack("<B" if code == "g" else "<I", len(data)) + data + b"\0"
    elif code == "v":  # (type, value)
        _pack(out, "g", value[0])
        _pack(out, value[0], value[1])
    elif code == "a":
        length_at = len(out)
        out += bytes(4)
        out += bytes(-len(out) % _ALIGN[kind[1]])
        start = len(out)
        for item in value:
            _pack(out, kind[1:], item)
        struct.pack_into("<I", out, length_at, len(out) - start)
    else:  # a struct or an entry of a dict
        for part, item in zip(_types(kind[1:-1]), value):
            _pack(out, part, item)


def _fits(end: int, limit: int):
    """OSError where a length in a message goes past *limit*: a slice would just give what is there."""
    if end > limit:
        raise OSError("a message of the bus is cut short, or a length in it is wrong")


def _unpack(data: bytes, at: int, kind: str, order: str):
    """The value of the type *kind* at *at* in a message, and where the next one begins."""
    if not kind or kind[0] not in _ALIGN:
        raise OSError(_BAD_SIGNATURE)
    code = kind[0]
    at += -at % _ALIGN[code]
    if code in _FIXED:
        _fits(at + _ALIGN[code], len(data))
        return struct.unpack_from(order + _FIXED[code], data, at)[0], at + _ALIGN[code]
    if code in "sog":
        length, at = _unpack(data, at, "y" if code == "g" else "u", order)
        _fits(at + length + 1, len(data))
        return data[at : at + length].decode("utf-8", "replace"), at + length + 1
    if code == "v":
        inner, at = _unpack(data, at, "g", order)
        if list(_types(inner)) != [inner]:  # a variant holds one value: of "uu" the second would be left unread
            raise OSError(_BAD_SIGNATURE)
        return _unpack(data, at, inner, order)
    if code == "a":
        if len(kind) < 2 or kind[1] not in _ALIGN:
            raise OSError(_BAD_SIGNATURE)
        length, at = _unpack(data, at, "u", order)
        at += -at % _ALIGN[kind[1]]
        end, items = at + length, []
        _fits(end, len(data))
        while at < end:
            item, at = _unpack(data, at, kind[1:], order)
            items.append(item)
        _fits(at, end)  # an item must not reach past the end of its array
        return items, at
    parts = list(_types(kind[1:-1]))  # a struct or an entry of a dict
    # An empty one takes no bytes: "a()" would never reach the end of its array.
    if not parts or kind[-1] != (")" if code == "(" else "}"):
        raise OSError(_BAD_SIGNATURE)
    items = []
    for part in parts:
        item, at = _unpack(data, at, part, order)
        items.append(item)
    return items, at


class Bus:
    """A connection to a message bus: method calls, and the signals that arrive meanwhile."""

    def __init__(self, address: str):
        self._socket = self._connect(address)
        self._socket.settimeout(30)  # for the answer to a call; the portal may have to be started first
        self._input = self._socket.makefile("rb")
        self._serial = 0
        self._signals = []
        self._socket.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        if not self._input.readline().startswith(b"OK "):
            raise OSError("the message bus does not let us in")
        self._socket.sendall(b"BEGIN\r\n")
        self.call("/org/freedesktop/DBus", BUS, "Hello", destination=BUS)

    def close(self):
        self._input.close()
        self._socket.close()

    @staticmethod
    def _connect(address: str) -> socket.socket:
        """A socket to the first "unix:" entry of a bus address such as "unix:path=/run/user/1000/bus"."""
        for entry in address.split(";"):
            transport, _, rest = entry.partition(":")
            keys = dict(pair.split("=", 1) for pair in rest.split(",") if "=" in pair)
            for key, prefix in (("path", ""), ("abstract", "\0")):
                if transport == "unix" and key in keys:
                    connection = socket.socket(socket.AF_UNIX)
                    connection.connect(prefix + unquote(keys[key]))
                    return connection
        raise OSError(f"no usable message bus address: {address}")

    def send(self, message_type: int, fields: list, signature: str = "", arguments=()) -> int:
        """Sends a message (1: a call, 2: its return, 4: a signal) with the header *fields* (number, (type, value))
        and returns its serial number."""
        body = bytearray()
        for part, value in zip(_types(signature), arguments):
            _pack(body, part, value)
        if signature:
            fields = [*fields, (8, ("g", signature))]
        self._serial += 1
        message = bytearray()
        head = (ord("l"), message_type, 0, 1, len(body), self._serial, fields)
        for part, value in zip(_types("yyyyuua(yv)"), head):
            _pack(message, part, value)
        message += bytes(-len(message) % 8)
        self._socket.sendall(message + body)
        return self._serial

    def receive(self):
        """The next message: its type, serial number, header fields (by number) and the values of its body."""
        head = self._read(16)
        order = "<" if head[0] == ord("l") else ">"
        body_length, serial, fields_length = struct.unpack_from(order + "III", head, 4)
        _fits(fields_length, 1 << 26)  # the most the protocol allows for an array and for a message:
        _fits(body_length, 1 << 27)  # a wrong length is neither allocated nor waited for
        head += self._read((fields_length + 7) // 8 * 8)  # the header is padded to 8 bytes
        fields = dict(_unpack(head, 12, "a(yv)", order)[0])
        body, values, at = self._read(body_length), [], 0
        signature = fields.get(8, "")
        if not isinstance(signature, str):  # the header says what type its field is, and may say a wrong one
            raise OSError(_BAD_SIGNATURE)
        for part in _types(signature):
            value, at = _unpack(body, at, part, order)
            values.append(value)
        return head[1], serial, fields, values

    def _read(self, count: int) -> bytes:
        data = self._input.read(count)
        if len(data) < count:
            raise OSError("the message bus closed the connection")
        return data

    def call(
        self, path: str, interface: str, member: str, signature: str = "", *arguments, destination: str = PORTAL
    ) -> list:
        """Calls a method and returns the values it answers with; OSError if it answers with an error."""
        fields = [(1, ("o", path)), (2, ("s", interface)), (3, ("s", member)), (6, ("s", destination))]
        serial = self.send(1, fields, signature, arguments)
        while True:
            message_type, _, fields, values = self.receive()
            if fields.get(5) == serial:  # the one it answers
                if message_type == 3:
                    raise OSError(f"{member}: {fields.get(4)} {values}")
                return values
            self._signals.append((message_type, fields, values))

    def wait_for_signal(self, path: str, member: str) -> list:
        """The values of the signal *member* of the object *path*, however long it takes."""
        self._socket.settimeout(None)
        while True:
            if self._signals:
                message_type, fields, values = self._signals.pop(0)
            else:
                message_type, _, fields, values = self.receive()
            if message_type == 4 and fields.get(1) == path and fields.get(3) == member:
                return values


# --- The choosers ---
def toplevel_window(window: int) -> int:
    """The X window the window manager knows for Tk's window of a toplevel (its winfo_id()): the parent of that one,
    Tk's wrapper. A chooser can be tied to it. 0 if it cannot be asked."""
    if not window:
        return 0
    try:
        x11 = ctypes.CDLL("libX11.so.6")
    except OSError:
        return 0
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], ctypes.c_void_p
    x11.XSetErrorHandler.argtypes, x11.XSetErrorHandler.restype = [ctypes.c_void_p], ctypes.c_void_p
    x11.XCloseDisplay.argtypes = x11.XFree.argtypes = [ctypes.c_void_p]
    windows = ctypes.POINTER(ctypes.c_ulong)
    x11.XQueryTree.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        windows,
        windows,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint),
    ]
    display = x11.XOpenDisplay(None)
    if not display:
        return 0
    root, parent, children, count = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p(), ctypes.c_uint()
    # Xlib's own answer to a window that is not there is to end the program with 1, which says "nothing chosen".
    ignore = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(lambda *error: 0)
    previous = x11.XSetErrorHandler(ctypes.cast(ignore, ctypes.c_void_p))
    try:
        if not x11.XQueryTree(
            display, window, ctypes.byref(root), ctypes.byref(parent), ctypes.byref(children), ctypes.byref(count)
        ):
            return 0
        if children.value:
            x11.XFree(children)
        return parent.value
    finally:
        x11.XCloseDisplay(display)
        x11.XSetErrorHandler(previous)


def portal_folder(title: str, accept: str, folder: str, window: int) -> str | None:
    """Asks the desktop portal for a folder, its window tied to the X window *window*. The folder chosen, "" if none
    was; None if the portal cannot be asked for one."""
    with contextlib.closing(Bus(os.environ["DBUS_SESSION_BUS_ADDRESS"])) as bus:
        version = bus.call(PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get", "ss", FILE_CHOOSER, "version")[0]
        if version < 3:  # an old portal would ask for a file
            return None
        options = [
            ("directory", ("b", True)),
            ("modal", ("b", True)),
            ("accept_label", ("s", accept)),
            ("current_folder", ("ay", os.fsencode(folder) + b"\0")),
        ]
        parent = f"x11:{window:x}" if window else ""
        request = bus.call(PORTAL_PATH, FILE_CHOOSER, "OpenFile", "ssa{sv}", parent, title, options)[0]
        status, results = bus.wait_for_signal(request, "Response")
    if status:  # 1: cancelled, 2: closed in another way
        return ""
    address = urlsplit(dict(results)["uris"][0])
    return os.fsdecode(unquote_to_bytes(address.path)) if address.scheme == "file" else ""


def program_folder(title: str, folder: str) -> str | None:
    """The same from zenity or kdialog, for a desktop without a portal. None: neither is there, or it failed."""
    for command in (
        ["zenity", "--file-selection", "--directory", f"--title={title}", f"--filename={os.path.join(folder, '')}"],
        ["kdialog", "--title", title, "--getexistingdirectory", folder],
    ):
        if not shutil.which(command[0]):
            continue
        # A file, not a pipe: a service the program starts and leaves behind would keep a pipe open for good.
        with tempfile.TemporaryFile() as output:
            status = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL, check=False
            ).returncode
            if status == 1:
                return ""
            if status == 0:
                output.seek(0)
                return os.fsdecode(output.read().removesuffix(b"\n"))
    return None


def main(title: str, accept: str, folder: str, tk_window: str) -> int:
    try:
        try:
            chosen = portal_folder(title, accept, folder, toplevel_window(int(tk_window)))
        except Exception:  # noqa: BLE001 - no bus, no portal, an answer not understood: a program may still work
            chosen = None
        if chosen is None:
            chosen = program_folder(title, folder)
        if chosen is None:
            return 2
        sys.stdout.buffer.write(os.fsencode(chosen))
        return 0 if chosen else 1
    except Exception:  # noqa: BLE001 - Python would exit with 1, "nothing chosen": Tk's chooser is to follow
        return 2


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
