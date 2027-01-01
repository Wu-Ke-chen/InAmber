import json
import os
import platform

from .file_utils import atomic_write_text, remove_stale_temp_files


class Config:
    # Project root (the directory that contains the `inamber` package).
    BASE_PATH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    DOWNLOAD_DIR = BASE_PATH
    # The saved download folder when it did not exist at startup (e.g. a USB drive not plugged in).
    # Downloads use DOWNLOAD_DIR meanwhile, but saving other settings must not erase the user's choice.
    MISSING_DOWNLOAD_DIR: str | None = None

    YT_DLP_EXE = os.path.join(BASE_PATH, "yt-dlp")
    FFMPEG_EXE = os.path.join(BASE_PATH, "ffmpeg")
    # The program "Browse" runs for the folder chooser of the desktop; "": Tk's own chooser right away.
    CHOOSER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chooser.py")

    LIST_FILE = os.path.join(BASE_PATH, "download_queue.txt")
    FAILED_FILE = os.path.join(BASE_PATH, "failed_urls.txt")
    LOCK_FILE = os.path.join(BASE_PATH, "downloader.lock")
    LOG_FILE = os.path.join(BASE_PATH, "download.log")
    PROCESSING_FILE = os.path.join(BASE_PATH, ".processing.list")
    SETTINGS_FILE = os.path.join(BASE_PATH, "settings.json")
    # Why the last load_settings() did not use SETTINGS_FILE, for the log: there is no logger yet when it runs. None: it
    # did, or there is no such file.
    SETTINGS_PROBLEM: str | None = None

    # Total tries per URL, the first one included (3 = first try + 2 retries; 1 = no retry). The Settings page
    # calls it "Max Attempts"; this name and the settings.json key "max_retries" predate that wording.
    MAX_RETRIES = 3
    RETRY_DELAY = 5

    # Timeouts (seconds)
    HTTP_TIMEOUT = 60  # per socket operation when fetching yt-dlp / ffmpeg
    COOKIE_TEST_TIMEOUT = 90  # yt-dlp cookie extraction probe (keyring prompts may block)
    UPDATE_TIMEOUT = 300  # yt-dlp self-update
    TOOL_CHECK_TIMEOUT = 60  # does a downloaded yt-dlp / ffmpeg start at all?

    # Download parameters
    # yt-dlp's own default: the best video and the best audio, merged (or the best single file). A site that needs
    # another one names it in its Site.ytdlp_format, as X does (sites.py).
    FORMAT = "bv*+ba/b"
    # yt-dlp's own quality mark, then the highest resolution (no cap), then https. A site's original file (Google Drive,
    # Dropbox) comes without a resolution: only the mark puts it above the site's smaller re-encodings.
    FORMAT_SORT = "quality,res,proto:https"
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
    # For a download folder that takes shorter file names than the usual 255 bytes (an encrypted home folder: 143).
    # What uploader and title leave is for the id (52 bytes for a video of a page without an extractor, 16 more for a live
    # stream, see DownloaderCore) and yt-dlp's own endings (".f251-drc.webm.part-Frag10.part").
    SHORT_OUTPUT_TEMPLATE = "%(uploader.:50).18B_%(title.:50).28B_%(id)s.%(ext)s"
    MERGE_FORMAT = "mp4"
    SUPPORTED_FORMATS: tuple[str, ...] = ("mp4", "mkv")
    LANGUAGE = "en"
    SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "zh_TW")
    # How the window looks. "default" goes with the desktop (system.desktop_prefers_light) and is else the dark one.
    STYLE = "default"
    SUPPORTED_STYLES: tuple[str, ...] = ("default", "light", "dark")

    # Errors that retrying cannot fix (site-specific ones live in Site.non_retryable)
    NON_RETRYABLE_PATTERNS: tuple[str, ...] = (
        "is not a valid URL",
        "Unsupported URL",
        "HTTP Error 404",
        "File name too long",
        "No space left on device",
        "Disk quota exceeded",
        "[Errno 13] Permission denied",  # the download folder cannot be written
        "[Errno 30] Read-only file system",
        "Postprocessing: ",  # merging or converting the same files again fails the same way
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
        YT_DLP_URL = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp_linux"
        FFMPEG_URL = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
    elif _ARCH in ("aarch64", "arm64"):
        YT_DLP_URL = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp_linux_aarch64"
        FFMPEG_URL = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz"
    else:
        # Architecture-independent zipapp (runs on any Linux with Python 3.10+)
        YT_DLP_URL = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp"
        FFMPEG_URL = ""

    FFMPEG_ARCHIVE = os.path.join(BASE_PATH, "_ffmpeg_temp.tar.xz")

    # Deno, the JavaScript runtime yt-dlp needs for YouTube since 2025.11 (without one it finds fewer formats there).
    # Fetched for a batch with a URL of another site than X only, and optional: without it everything else works.
    # Deno's team joined Cloudflare in October 2026 and keeps the runtime up for about a year: when yt-dlp recommends
    # another one, these lines, EnvManager._download_deno() and --js-runtimes in DownloaderCore are what changes.
    DENO_EXE = os.path.join(BASE_PATH, "deno")
    DENO_ARCHIVE = os.path.join(BASE_PATH, "_deno_temp.zip")
    if _ARCH in ("x86_64", "amd64"):
        DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
    elif _ARCH in ("aarch64", "arm64"):
        DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-aarch64-unknown-linux-gnu.zip"
    else:
        DENO_URL = ""

    @classmethod
    def resolve_path(cls, raw: str) -> str:
        """Resolves a user-supplied path: ~ and $VAR are expanded as in a shell, relative paths are
        anchored to BASE_PATH."""
        cleaned = raw.replace("\x00", "").strip() if isinstance(raw, str) else ""
        if not cleaned:
            return cls.BASE_PATH
        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        if not os.path.isabs(expanded):
            expanded = os.path.join(cls.BASE_PATH, expanded)
        return os.path.abspath(expanded)

    @classmethod
    def load_settings(cls):
        """Loads persistent user settings (such as custom DOWNLOAD_DIR). A file that cannot be used changes nothing;
        SETTINGS_PROBLEM then says why."""
        cls.SETTINGS_PROBLEM = None
        remove_stale_temp_files(cls.SETTINGS_FILE)  # what a save that was killed mid-write left behind
        if not os.path.isfile(cls.SETTINGS_FILE):
            return
        try:
            if os.path.getsize(cls.SETTINGS_FILE) > 65536:
                cls.SETTINGS_PROBLEM = "larger than 64 KiB"
                return
            with open(cls.SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cls.MISSING_DOWNLOAD_DIR = None
                d = data.get("download_dir")
                if d == "":  # the project folder, wherever it is now (see save_settings)
                    cls.DOWNLOAD_DIR = cls.BASE_PATH
                elif d and isinstance(d, str) and d.replace("\x00", "").strip():
                    exp = cls.resolve_path(d)
                    if os.path.isdir(exp):
                        cls.DOWNLOAD_DIR = exp
                    elif not os.path.exists(exp):  # absent (unmounted?), not merely invalid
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
                style = data.get("style")
                if isinstance(style, str) and style in cls.SUPPORTED_STYLES:
                    cls.STYLE = style
                browser = data.get("other_sites_browser")
                if isinstance(browser, str) and (browser == "" or browser in cls.SUPPORTED_BROWSERS):
                    cls.OTHER_SITES_BROWSER = browser
            else:
                cls.SETTINGS_PROBLEM = "not a JSON object"
        except (OSError, ValueError, RecursionError) as e:
            # A file that cannot be read or used leaves the settings as they are; the next save replaces it. ValueError
            # covers invalid JSON or UTF-8, a number of thousands of digits and a name expanduser() cannot look up;
            # RecursionError, a file of nothing but "[" (under the size limit above), nested deeper than the stack.
            cls.SETTINGS_PROBLEM = f"{type(e).__name__}: {e}"

    @classmethod
    def save_settings(cls) -> bool:
        """Persists current user settings atomically with 0600 permissions; False if that failed."""
        folder = cls.MISSING_DOWNLOAD_DIR or cls.DOWNLOAD_DIR
        data = {
            # The project folder is saved as "", not as a path: a copied, moved or renamed project then uses its own.
            "download_dir": "" if folder == cls.BASE_PATH else folder,
            "max_retries": cls.MAX_RETRIES,
            "merge_format": cls.MERGE_FORMAT,
            "language": cls.LANGUAGE,
            "style": cls.STYLE,
            "other_sites_browser": cls.OTHER_SITES_BROWSER,
        }
        try:
            atomic_write_text(cls.SETTINGS_FILE, json.dumps(data, indent=2, ensure_ascii=False), mode=0o600)
            return True
        except (OSError, ValueError):  # ValueError: a path that is not valid UTF-8
            return False
