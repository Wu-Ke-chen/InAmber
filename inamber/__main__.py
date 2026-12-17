"""Starts InAmber: "python3 -m inamber" (start.sh), and the inamber command of a pip install (pyproject.toml)."""
import importlib
import sys

# tkinter comes with the system's Python, not from pip: without it a pip install showed only a traceback.
TKINTER_MISSING = """\
InAmber needs tkinter, Python's interface to Tk, which pip cannot install. Install it with the system's package manager:
    Debian, Ubuntu, Linux Mint:  sudo apt install python3-tk
    Fedora:                      sudo dnf install python3-tkinter
    Arch, Manjaro:               sudo pacman -S tk
InAmber 需要 tkinter（Python 的 Tk 介面），pip 無法安裝它。請用系統的套件管理員安裝，
例如 Debian、Ubuntu、Linux Mint：sudo apt install python3-tk"""


def main():
    try:
        importlib.import_module("tkinter")      # loads _tkinter and the Tk library too: each may be what is missing
    except ImportError as e:
        sys.exit(f"{TKINTER_MISSING}\n({e})")
    from .gui import main as start_gui
    start_gui()


if __name__ == "__main__":
    main()
