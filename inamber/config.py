import json
import os
import platform
import shutil

from .file_utils import atomic_write_text, remove_stale_temp_files


def _xdg_home(variable: str, default: str) -> str:
    """$XDG_DATA_HOME or $XDG_CONFIG_HOME, else *default* in the home folder (the XDG spec ignores a relative value)."""
    value = os.environ.get(variable, "")
    return value if os.path.isabs(value) else os.path.join(os.path.expanduser("~"), default)


def downloads_folder(config_home: str) -> str:
    """The user's Downloads folder: XDG_DOWNLOAD_DIR in *config_home*/user-dirs.dirs, where a desktop in another
    language gives it its own name (~/下載), else ~/Downloads."""
    home = os.path.expanduser("~")
    found = None
    try:
        with open(os.path.join(config_home, "user-dirs.dirs"), encoding="utf-8") as f:
            for line in f:                          # shell syntax: the last assignment counts
                name, _, value = line.strip().partition("=")
                if name != "XDG_DOWNLOAD_DIR" or len(value) < 2 or value[0] != '"' or value[-1] != '"':
                    continue
                value = value[1:-1]
                if value == "$HOME" or value.startswith("$HOME/"):    # the only variable the file may use
                    value = home + value[5:]
                found = os.path.normpath(value) if os.path.isabs(value) else found
    except (OSError, ValueError):                   # ValueError: not UTF-8
        pass
    # "$HOME/" means the desktop has no Downloads folder: the home folder itself is no place for the videos.
    return found if found and found != os.path.normpath(home) else os.path.join(home, "Downloads")


def program_folders(parent: str) -> tuple[bool, str, str, str]:
    """(installed, BASE_PATH, the folder of settings.json, the default download folder) of a copy of the program whose
    inamber/ is in *parent*.

    A project folder (start.sh next to inamber/) keeps everything in itself: the downloaded yt-dlp, ffmpeg and deno,
    cookies.txt, the logs, settings.json and, by default, the videos. Installed with pip, *parent* is site-packages,
    which may not be writable and which "pip uninstall" would leave all that in: the user's own folders are used."""
    if os.path.isfile(os.path.join(parent, "start.sh")):
        return False, parent, parent, parent
    config_home = _xdg_home("XDG_CONFIG_HOME", ".config")
    return (True, os.path.join(_xdg_home("XDG_DATA_HOME", os.path.join(".local", "share")), "inamber"),
            os.path.join(config_home, "inamber"), downloads_folder(config_home))


class Config:
    # BASE_PATH holds the program's files: the project folder, or ~/.local/share/inamber when it was installed with pip
    # (INSTALLED). settings.json is in CONFIG_PATH (~/.config/inamber), the videos go to DOWNLOAD_DIR.
    INSTALLED, BASE_PATH, CONFIG_PATH, DEFAULT_DOWNLOAD_DIR = program_folders(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    DOWNLOAD_DIR = DEFAULT_DOWNLOAD_DIR
    # The saved download folder when it did not exist at startup (e.g. a USB drive not plugged in).
    # Downloads use DOWNLOAD_DIR meanwhile, but saving other settings must not erase the user's choice.
    MISSING_DOWNLOAD_DIR: str | None = None

    # The program's own copies; installed with pip, find_programs() takes an ffmpeg or deno on PATH first.
    YT_DLP_EXE = os.path.join(BASE_PATH, "yt-dlp")
    FFMPEG_EXE = os.path.join(BASE_PATH, "ffmpeg")

    LIST_FILE       = os.path.join(BASE_PATH, "download_queue.txt")
    FAILED_FILE     = os.path.join(BASE_PATH, "failed_urls.txt")
    LOCK_FILE       = os.path.join(BASE_PATH, "downloader.lock")
    LOG_FILE        = os.path.join(BASE_PATH, "download.log")
    PROCESSING_FILE = os.path.join(BASE_PATH, ".processing.list")
    SETTINGS_FILE   = os.path.join(CONFIG_PATH, "settings.json")

    # Total tries per URL, the first one included (3 = first try + 2 retries; 1 = no retry). The Settings page
    # calls it "Max Attempts"; this name and the settings.json key "max_retries" predate that wording.
    MAX_RETRIES = 3
    RETRY_DELAY = 5

    # Timeouts (seconds)
    HTTP_TIMEOUT        = 60     # per socket operation when fetching yt-dlp / ffmpeg
    COOKIE_TEST_TIMEOUT = 90     # yt-dlp cookie extraction probe (keyring prompts may block)
    UPDATE_TIMEOUT      = 300    # yt-dlp self-update
    TOOL_CHECK_TIMEOUT  = 60     # does a downloaded yt-dlp / ffmpeg start at all?

    # Download parameters
    # yt-dlp's own default: the best video and the best audio, merged (or the best single file). A site that needs
    # another one names it in its Site.ytdlp_format, as X does (sites.py).
    FORMAT               = "bv*+ba/b"
    FORMAT_SORT          = "res,proto:https"    # highest resolution first (no cap), then prefer https
    CONCURRENT_FRAGMENTS = 4
    # %(id)s keeps file names unique: tweets with an identical (truncated) title and
    # multi-video tweets would otherwise overwrite existing files or be skipped as "already downloaded".
    # `.:50` keeps the first 50 characters; `.NB` also caps the field at N *bytes*: CJK / emoji names take
    # 3-4 bytes per character and would otherwise exceed the 255-byte file name limit ("File name too long").
    # A missing uploader or title prints "[]", not "NA": to yt-dlp a slice of a missing field is an empty list, so no
    # `|NA` default applies. X always sends both; another site may not, and its file name then starts with "[]_". Seven
    # variants were measured against the real yt-dlp: the ones that print NA also rename files that are already
    # downloaded (those would be fetched a second time), so it stays.
    OUTPUT_TEMPLATE = "%(uploader.:50).60B_%(title.:50).100B_%(id)s.%(ext)s"
    MERGE_FORMAT    = "mp4"
    SUPPORTED_FORMATS: tuple[str, ...] = ("mp4", "mkv")
    LANGUAGE        = "en"
    SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "zh_TW")

    # Errors that retrying cannot fix (site-specific ones live in Site.non_retryable)
    NON_RETRYABLE_PATTERNS: tuple[str, ...] = (
        "is not a valid URL",
        "Unsupported URL",
        "HTTP Error 404",
        "File name too long",
        "No space left on device",
        "[Errno 13] Permission denied",       # the download folder cannot be written
        "[Errno 30] Read-only file system",
    )

    SUPPORTED_BROWSERS: tuple[str, ...] = (
        "firefox",
        "chrome",
        "chromium",
        "brave",
        "opera",
        "edge",
        "vivaldi",
    )
    # The browser whose cookies the sites without a login cookie of their own get (GENERIC in sites.py), chosen in
    # Settings; "": none, they are downloaded as a guest. X always finds its login by itself.
    OTHER_SITES_BROWSER = ""

    _ARCH = platform.machine().lower()
    # FFmpeg-Builds moved from github.com/BtbN to its own organisation in November 2026. The old address only redirects
    # until a repository of that name is made again, and the SHA-256 list would then come from that repository too.
    if _ARCH in ("x86_64", "amd64"):
        YT_DLP_URL     = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp_linux"
        FFMPEG_URL     = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
    elif _ARCH in ("aarch64", "arm64"):
        YT_DLP_URL     = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp_linux_aarch64"
        FFMPEG_URL     = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz"
    else:
        # Architecture-independent zipapp (runs on any Linux with Python 3.10+)
        YT_DLP_URL     = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp"
        FFMPEG_URL     = ""

    FFMPEG_ARCHIVE = os.path.join(BASE_PATH, "_ffmpeg_temp.tar.xz")

    # Deno, the JavaScript runtime yt-dlp needs for YouTube since 2025.11 (without one it finds fewer formats there).
    # Fetched for a batch with a URL of another site than X only, and optional: without it everything else works.
    # Deno's team joined Cloudflare in October 2026 and keeps the runtime up for about a year: when yt-dlp recommends
    # another one, these lines, EnvManager._download_deno() and --js-runtimes in DownloaderCore are what changes.
    DENO_EXE     = os.path.join(BASE_PATH, "deno")
    DENO_ARCHIVE = os.path.join(BASE_PATH, "_deno_temp.zip")
    if _ARCH in ("x86_64", "amd64"):
        DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
    elif _ARCH in ("aarch64", "arm64"):
        DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-aarch64-unknown-linux-gnu.zip"
    else:
        DENO_URL = ""

    @classmethod
    def find_programs(cls):
        """Installed with pip, an ffmpeg or deno on PATH comes first. yt-dlp is always the program's own, which
        EnvManager fetches and keeps up to date: X and YouTube change often, and a distribution's yt-dlp is often too
        old for them (EnvManager falls back to one on PATH only when it cannot fetch its own). Else, and in a project
        folder always, the program's own in BASE_PATH, fetched when it is missing. Called again before every batch of
        an installed program (EnvManager.check_all), so that one installed or removed meanwhile counts."""
        cls.YT_DLP_EXE = os.path.join(cls.BASE_PATH, "yt-dlp")
        for attr, name in (("FFMPEG_EXE", "ffmpeg"), ("DENO_EXE", "deno")):
            found = cls.on_path(name) if cls.INSTALLED else None
            setattr(cls, attr, found or os.path.join(cls.BASE_PATH, name))

    @staticmethod
    def on_path(name: str) -> str | None:
        """The program *name* found on PATH, as an absolute path; None if there is none."""
        found = shutil.which(name)
        return os.path.abspath(found) if found else None

    @classmethod
    def is_own(cls, program: str) -> bool:
        """True for a yt-dlp, ffmpeg or deno in BASE_PATH, which EnvManager fetched and keeps up to date. False for one
        on PATH or the system's ffmpeg (EnvManager._use_system_ffmpeg): whoever installed it looks after it."""
        return os.path.dirname(program) == cls.BASE_PATH

    @classmethod
    def make_base_folder(cls):
        """Creates BASE_PATH, which the log and the lock need first: installed with pip, it does not exist before the
        first start. Only its owner may look in, since cookies.txt holds a login. Raises OSError."""
        os.makedirs(cls.BASE_PATH, mode=0o700, exist_ok=True)

    @classmethod
    def resolve_path(cls, raw: str) -> str:
        """Resolves a user-supplied path: ~ and $VAR are expanded as in a shell, relative paths are anchored to
        BASE_PATH (installed with pip: to the home folder, BASE_PATH being a hidden one). Empty: the default folder."""
        cleaned = raw.replace("\x00", "").strip() if isinstance(raw, str) else ""
        if not cleaned:
            return cls.DEFAULT_DOWNLOAD_DIR
        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        if not os.path.isabs(expanded):
            expanded = os.path.join(os.path.expanduser("~") if cls.INSTALLED else cls.BASE_PATH, expanded)
        return os.path.abspath(expanded)

    @classmethod
    def load_settings(cls):
        """Loads persistent user settings (such as custom DOWNLOAD_DIR)."""
        remove_stale_temp_files(cls.SETTINGS_FILE)       # what a save that was killed mid-write left behind
        if not os.path.isfile(cls.SETTINGS_FILE):
            return
        try:
            if os.path.getsize(cls.SETTINGS_FILE) > 65536:
                return
            with open(cls.SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cls.MISSING_DOWNLOAD_DIR = None
                d = data.get("download_dir")
                if d == "":                         # the default folder (see save_settings)
                    cls.DOWNLOAD_DIR = cls.DEFAULT_DOWNLOAD_DIR
                elif d and isinstance(d, str) and d.replace("\x00", "").strip():
                    exp = cls.resolve_path(d)
                    if os.path.isdir(exp):
                        cls.DOWNLOAD_DIR = exp
                    elif not os.path.exists(exp):    # absent (unmounted?), not merely invalid
                        cls.MISSING_DOWNLOAD_DIR = exp
                retries = data.get("max_retries")
                if isinstance(retries, int) and not isinstance(retries, bool) and 1 <= retries <= 10:
                    cls.MAX_RETRIES = retries
                fmt = data.get("merge_format")
                if isinstance(fmt, str) and fmt in cls.SUPPORTED_FORMATS:
                    cls.MERGE_FORMAT = fmt
                lang = data.get("language")
                if isinstance(lang, str) and lang in cls.SUPPORTED_LANGUAGES:
                    cls.LANGUAGE = lang
                browser = data.get("other_sites_browser")
                if isinstance(browser, str) and (browser == "" or browser in cls.SUPPORTED_BROWSERS):
                    cls.OTHER_SITES_BROWSER = browser
        except (OSError, ValueError, RecursionError):
            # A file that cannot be read or used leaves the settings as they are; the next save replaces it. ValueError
            # covers invalid JSON or UTF-8, a number of thousands of digits and a name expanduser() cannot look up;
            # RecursionError, a file of nothing but "[" (under the size limit above), nested deeper than the stack.
            pass

    @classmethod
    def save_settings(cls) -> bool:
        """Persists current user settings atomically with 0600 permissions; False if that failed."""
        folder = cls.MISSING_DOWNLOAD_DIR or cls.DOWNLOAD_DIR
        data = {
            # The default folder is saved as "", not as a path: a copied, moved or renamed project then uses its own
            # folder (installed with pip, the default is the Downloads folder).
            "download_dir": "" if folder == cls.DEFAULT_DOWNLOAD_DIR else folder,
            "max_retries": cls.MAX_RETRIES,
            "merge_format": cls.MERGE_FORMAT,
            "language": cls.LANGUAGE,
            "other_sites_browser": cls.OTHER_SITES_BROWSER,
        }
        try:
            # Installed with pip, ~/.config/inamber does not exist before the first save.
            os.makedirs(os.path.dirname(cls.SETTINGS_FILE), mode=0o700, exist_ok=True)
            atomic_write_text(cls.SETTINGS_FILE, json.dumps(data, indent=2, ensure_ascii=False), mode=0o600)
            return True
        except (OSError, ValueError):       # ValueError: a path that is not valid UTF-8
            return False


Config.find_programs()
