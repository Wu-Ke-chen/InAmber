"""Download logic: DownloaderCore (one URL, with retries) and DownloadThread (a whole batch)."""

import contextlib
import errno
import glob
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import NamedTuple, TextIO

from .config import Config
from .cookies import BrowserCookieManager
from .dependencies import EnvManager
from .file_utils import folder_problem
from .sites import Site, X, find_site
from .system import (
    CancelRequested,
    ProcessManager,
    QueueManager,
    ShutdownRequested,
    atomic_write_lines,
    merge_unique,
    read_lines,
)

# yt-dlp messages meaning "the network is down", not "this URL is bad".
NETWORK_ERRORS = (
    "Temporary failure in name resolution",
    "Name or service not known",
    "Failed to resolve",
    "Network is unreachable",
    "No route to host",
    "Connection refused",
    "Connection reset",
    "timed out",
    # libcurl's words: yt-dlp reaches TikTok, Vimeo, Instagram and others through it (curl_cffi).
    "Could not resolve host",
    "Could not resolve proxy",
    "Failed to connect to",
)
# Consecutive network failures after which a batch stops instead of working through the whole queue.
OFFLINE_STREAK_LIMIT = 3
# What yt-dlp and ffmpeg say when nothing more fits on a disk (ENOSPC, EDQUOT): the next URL would not fit either.
_DISK_FULL_ERRORS = ("No space left on device", "Disk quota exceeded")
# PyInstaller's own errors, printed when yt-dlp cannot even start (a full temporary folder, a broken file). "Failed to
# execute script" is a crash of a yt-dlp that has started: that one is about the URL.
_CANNOT_START = re.compile(r"^\[PYI-\d+:ERROR\] (?!Failed to execute script)", re.MULTILINE)
# yt-dlp's extractors that may name a video after the URL of the page or file it came from: the generic one, and those
# that never take a URL of their own but read media off a page it fetched (_VALID_URL = False, as listed by yt-dlp
# 2026.11.24). Some of the latter only pass a video on to its site's extractor, whose name the result then carries.
PAGE_EXTRACTORS = (
    "generic",
    "generic:quoted-html",
    "html5",
    "wordpress:playlist",
    "wordpress:mb.miniAudioPlayer",
    "CamtasiaEmbed",
    "DetikEmbed",
    "ElementorEmbed",
    "PlyrEmbed",
    "SibnetEmbed",
    "Viously",
)

# A video mostly comes in two files, the video and then its audio (Config.FORMAT, and X's format for a video of another
# site), and yt-dlp's reports on one of them say nothing about the other. These arguments note, before the download, how
# many there are and their size together.
_NOTE_BOTH_FILES = (
    "--parse-metadata",
    ("before_dl:%(requested_formats&2|1)s %(filesize_approx|0)s:%(inamber_files)s %(inamber_size)s"),
)
# What yt-dlp prints each time it reports how far a download has come: a line with this mark and a JSON list.
_PROGRESS_MARK = "[InAmber] "
_PROGRESS_FIELDS = (
    "%(progress.downloaded_bytes,progress.total_bytes|0)d",
    "%(progress.total_bytes,progress.total_bytes_estimate|0)d",  # 0: unknown, as for a live stream
    "%(info.inamber_files|1)d",
    "%(info.inamber_size|0)d",  # of all files together; 0: unknown
    "%(info.filesize,info.filesize_approx|0)d",  # of this one
    '%(info.vcodec|"")j',  # "none": an audio file
    '%(info.title.:200|"")j',
)
_PROGRESS_TEMPLATE = f"download:{_PROGRESS_MARK}[" + ", ".join(_PROGRESS_FIELDS) + "]"
# yt-dlp numbers the lines ("2: ...") when it downloads several files at the same time.
_PROGRESS_LINE = re.compile(rf"(?:\d+: )?{re.escape(_PROGRESS_MARK)}(.*)")

# What is left of a download that has not ended, see _remove_segmented_leftovers().
_UNFINISHED = re.compile(r"\.(?:part(?:-Frag.*)?|ytdl)$")
# The two lines yt-dlp prints as it starts a file that comes in segments (HLS, DASH) and has an end. A live stream says
# "unknown (live)" instead of a number and is not matched: what has been recorded of it stays.
_SEGMENTED = re.compile(r"\[\w+\] Total fragments: \d+.*\n\[download\] Destination: (.+)")

# The line yt-dlp prints as it starts to convert a download ("x.webm") to MERGE_FORMAT. It writes the new file under the
# name of the finished video ("x.mp4") right away, and deletes the download only when the conversion has worked.
_CONVERSION = re.compile(r"^\[VideoRemuxer\] Remuxing video from (\w+) to \w+; Destination: (.+)$", re.MULTILINE)
# The error of one that failed because MERGE_FORMAT cannot hold what is in the download: WMV, VP8, a GIF or the subtitles
# of an .mkv in mp4. The download is complete: yt-dlp converts only what it has finished. (The second is what ffmpeg
# says before 6.1.)
_CANNOT_HOLD = re.compile(
    rf"^ERROR: Postprocessing: (?!.*(?:{'|'.join(_DISK_FULL_ERRORS)}))"
    r".*(?:Could not write header|Error initializing output stream)"
)
# A line of yt-dlp's stderr that says something failed. Warnings, which can go on over more lines, do not.
_FAILURE = re.compile(r"ERROR|Traceback |\[PYI-\d+:ERROR\]")
# Errors that say something has ended, and not why: on its own, each would count as one that retrying could help with.
# Of a segment yt-dlp cannot get, the error before says why ("Got error: HTTP Error 404"); where ffmpeg downloads, it has
# printed why before yt-dlp says that it ended.
_SEGMENT_GONE = re.compile(r"ERROR: fragment \d+ not found, unable to continue")
_FFMPEG_ENDED = "ERROR: ffmpeg exited with code "

# The most videos taken of any list an X link leads to (-I, see _base_cmd). A post holds 4, and 4 more in a post it
# quotes, but a link in a post can lead to anything, a whole YouTube channel among it.
_X_LIST_LIMIT = 8
# "[youtube:tab] Playlist x: Downloading 8 items of 90": yt-dlp leaves out "of 90" where it does not know the number.
_LIST_AT_LIMIT = re.compile(rf"Downloading {_X_LIST_LIMIT} items(?: of (\d+))?$")


def _last_change(path: str) -> int | None:
    """When *path* was last changed; None if it is not there."""
    try:
        return os.lstat(path).st_mtime_ns
    except OSError:
        return None


def _files_before() -> dict[str, int | None] | None:
    """What is in the download folder before yt-dlp starts, for _delete_leftover(): of an unfinished download, which the
    run may go on with, when it was last changed; 0 for any other file. None if the folder cannot be read."""
    try:
        names = os.listdir(Config.DOWNLOAD_DIR)
    except FileNotFoundError:
        names = []  # yt-dlp makes it
    except OSError:
        return None
    return {n: _last_change(os.path.join(Config.DOWNLOAD_DIR, n)) if _UNFINISHED.search(n) else 0 for n in names}


def _delete_leftover(path: str, before: dict[str, int | None], logger: logging.Logger) -> bool:
    """Deletes *path*, a leftover of this run of yt-dlp; False if there is none or it cannot be deleted (which is logged).

    *path* comes from yt-dlp's output, and that repeats titles of web pages, line breaks included: a page can write any
    line of it and name any file. So nothing is deleted outside the download folder, and nothing that was there *before*
    (see _files_before), except an unfinished download that this run has gone on with."""
    folder, name = os.path.split(path)
    if folder != Config.DOWNLOAD_DIR or before.get(name) in (0, _last_change(path)):
        return False
    try:
        os.unlink(path)
    except FileNotFoundError:  # yt-dlp has gone on with it and renamed it
        return False
    except OSError as e:
        logger.warning(
            "! Cannot delete %s (%s): delete it before downloading this video again, or it may come out damaged.",
            path,
            e,
        )
        return False
    return True


def _remove_segmented_leftovers(output: str, before: dict[str, int | None], logger: logging.Logger) -> None:
    """Deletes what a segmented download that failed or was stopped left behind. yt-dlp resumes one by its own note of
    how far it came ("x.mp4.ytdl"), which can be wrong after a full disk or a stop: the video then has parts missing or
    double and counts as downloaded. *output* is what this run of yt-dlp printed: only files it names are touched."""
    for path in _SEGMENTED.findall(output):
        for leftover in (f"{path}.ytdl", f"{path}.part", *glob.glob(glob.escape(f"{path}.part-Frag") + "*")):
            _delete_leftover(leftover, before, logger)


def _remove_unfinished_conversions(output: str, before: dict[str, int | None], logger: logging.Logger) -> list[str]:
    """Deletes what a conversion that failed or was stopped left behind: the next run of yt-dlp took it for the finished
    video, and an empty or unplayable file counted as downloaded. What it was made from stays: returns those files."""
    kept = []
    for source_ext, path in _CONVERSION.findall(output):
        name = os.path.splitext(path)[0]
        source = f"{name}.{source_ext}"
        if not os.path.isfile(source) and name.lower().endswith(f".{source_ext}"):
            source = name  # yt-dlp converts "x.MKV", in capitals, to "x.MKV.mp4"
        # With the source gone the conversion has worked.
        # Nor is a line naming one file as both yt-dlp's: it would delete that file and say that it was kept.
        if os.path.dirname(path) == Config.DOWNLOAD_DIR and os.path.isfile(source) and source != path:
            kept.append(source)
            if _delete_leftover(path, before, logger):
                logger.warning(
                    "! Deleted the unfinished conversion %s; what it was made from is kept: %s", path, source
                )
    return kept


class Progress(NamedTuple):
    """How far the video that is being downloaded has come."""

    title: str
    done: int  # bytes
    total: int  # bytes; 0 when nobody knows (a live stream)

    @classmethod
    def parse(cls, fields: str) -> "Progress | None":
        """From the JSON list of _PROGRESS_TEMPLATE. None for anything else, whatever it is (yt-dlp updates itself, and
        another version may print other things): a step of the bar is missing then, and the download goes on."""
        try:
            done, total, files, size_of_both, size, vcodec, title = json.loads(fields)
        except (ValueError, TypeError):  # not JSON; JSON that is not a list of seven
            return None
        # type() is int: not a bool, a float (NaN and infinity too) or a string. A size far above any file is no size.
        counts = (done, total, files, size_of_both, size)
        if not (
            all(type(n) is int and 0 <= n < 1 << 60 for n in counts)
            and isinstance(vcodec, str)
            and isinstance(title, str)
        ):
            return None
        if files == 2 and total:
            # The video or its audio: one bar for both, not one for each. Where the site does not tell their sizes
            # (HLS, DASH), the audio is taken for a tenth of both.
            is_audio = vcodec == "none"
            if 0 < size < size_of_both:
                other = size_of_both - size
            else:
                other = total * 9 if is_audio else total // 9
            total += other
            if is_audio:  # the video is there already
                done += other
        # One line. Half a character, where a site cut a title in the middle of an emoji, is nothing Tk could show.
        title = " ".join(title.split()).encode("utf-8", "replace").decode("utf-8")
        return cls(title, done, total)


def _own_id_for_page_results(url: str) -> list[str]:
    """yt-dlp arguments that give the results of PAGE_EXTRACTORS (a direct media link, a manifest, the videos of a page
    yt-dlp has no extractor for) an id of their own.

    Those take id and title from the file name in a URL, so ".../monday/video.mp4" and ".../friday/video.mp4" got one
    file name, and the second was skipped as already downloaded: a success that downloaded nothing. The new id is the
    old one cut to 40 bytes (a long one made the file name too long), a tag of the whole URL, and for a page with
    several videos their number, which keeps apart those whose cut ids are alike. The result of any other extractor
    does not match and keeps its id: a site yt-dlp has an extractor for gives every video an id of its own.
    """
    tag = hashlib.sha1(url.encode()).hexdigest()[:8]
    extractors = "|".join(map(re.escape, PAGE_EXTRACTORS))
    # --parse-metadata FROM:TO - the regex TO names the field it sets ("id") and sets nothing when it does not match.
    return ["--parse-metadata", f"%(extractor)s|%(id).40B_{tag}%(playlist_index&-{{}}|)s:^({extractors})\\|(?P<id>.+)$"]


# What yt-dlp notes of each video it has finished, for _skip_finished().
_FINISHED_TEMPLATE = "after_move:%(.{extractor,extractor_key,id,playlist_id})j"
# The ids _skip_finished() hands to yt-dlp, and how long their list may be: one argument holds at most 128 KiB (Linux),
# and with a longer one yt-dlp would not start.
_PLAIN_ID = re.compile(r"[\w-]+", re.ASCII)
_SKIP_LIMIT = 100_000
# Lines of yt-dlp about the program's own arguments, not kept: "[MetadataParser]" (--parse-metadata, e.g. "Could not
# interpret ..." for a result _own_id_for_page_results is not about), and what --print-to-file and --match-filters
# (_skip_finished) make it print. The last come for every video left out, each with the whole filter in it: of a long
# list, that is more than the memory can take. It is known by its end too: a title can hold its words.
_ABOUT_OUR_ARGUMENTS = re.compile(
    r"^\[MetadataParser\]|^\[info\] Writing '%\(\.\{|does not pass filter \((?:id|ie_key)!~=.*\), skipping \.\.$"
)


def _skip_finished(finished: str) -> list[str]:
    """yt-dlp arguments for a further attempt at a playlist: to leave out the videos that are finished, as yt-dlp noted
    them in *finished* (_FINISHED_TEMPLATE).

    A video is taken for a finished one only with the same id on the same site: a video of another site can have that id.
    It is left out before yt-dlp looks at it where the list gives both, otherwise once it has looked (yt-dlp knows a
    video it has only by its file name, which may have changed). Not left out are those of PAGE_EXTRACTORS (numbered
    anew on each page), one that has the id of the list it is in (a Bluesky post and the post it quotes: both would be
    left out), and any where the finished videos are of several sites: what is there already under the same name, yt-dlp
    does not download twice. (--download-archive is not used: it also leaves out, within one attempt, the second video of
    an id.)
    """
    ids, sites = {}, set()  # each id once, in order
    for line in finished.splitlines():
        try:
            video = json.loads(line)
        except ValueError:  # cut short: yt-dlp was killed while it wrote
            continue
        video_id = str(video.get("id"))
        if (
            video.get("extractor") not in PAGE_EXTRACTORS
            and video.get("id") != video.get("playlist_id")
            and _PLAIN_ID.fullmatch(video_id)
        ):
            ids[video_id] = None
            sites.add(str(video.get("extractor_key")))
    if len(sites) != 1:
        return []
    pattern = "|".join(ids)
    if len(pattern) > _SKIP_LIMIT:
        pattern = pattern[:_SKIP_LIMIT].rpartition("|")[0]
    # A video passes if one of the two lets it: its id is none of these, or its site is another one. The site is "ie_key"
    # where the list names the video, and "extractor_key" once yt-dlp has looked at it; "?" passes the one not there.
    site = re.escape(sites.pop())
    other_site = f"ie_key!~=?^{site}$ & extractor_key!~=?^{site}$"
    return ["--match-filters", f"id!~=^(?:{pattern})$", "--match-filters", other_site]


def _output_template() -> str:
    """Config.OUTPUT_TEMPLATE, or the shorter one for a download folder whose file names must be shorter."""
    try:
        longest = os.pathconf(Config.DOWNLOAD_DIR, "PC_NAME_MAX")
    except OSError:  # the folder is gone: the download fails, and _follow_progress() finds out why
        return Config.OUTPUT_TEMPLATE
    return Config.SHORT_OUTPUT_TEMPLATE if 0 < longest < 255 else Config.OUTPUT_TEMPLATE


class DownloaderCore:
    def __init__(
        self,
        logger: logging.Logger,
        cookie_managers: dict[str, BrowserCookieManager] | None = None,
        on_progress=lambda progress: None,
    ):
        """on_progress is called with a Progress each time yt-dlp reports one, from a thread of its own, and with None
        when yt-dlp has ended."""
        self._logger = logger
        self._cookie_mgrs = dict(cookie_managers or {})  # Site.name -> manager
        self._on_progress = on_progress
        self.network_failure = False  # the last run() failed because the network is down
        self.stops_batch = False  # the last run() failed for a reason every URL would meet: disk, folder, yt-dlp
        # Of the last run of yt-dlp, see _follow_progress(): what is wrong with the download folder, and the downloads
        # that stayed as they were because their conversion failed.
        self._folder_problem: tuple[str, str] | None = None
        self._unconverted: list[str] = []

    def cookies_for(self, site: Site) -> BrowserCookieManager:
        mgr = self._cookie_mgrs.get(site.name)
        if mgr is None:
            mgr = self._cookie_mgrs[site.name] = BrowserCookieManager(self._logger, site)
        return mgr

    def prepare(self, urls: list[str]) -> None:
        """Resolves the cookie source of every site used by *urls* (once per batch)."""
        sites = {s.name: s for s in map(find_site, urls) if s}
        for site in sites.values():
            if not self.cookies_for(site).ensure_cookies():
                self._logger.warning(
                    "! No valid %s authentication detected. Attempting download anyway (success rate may be low).",
                    site.name,
                )

    def _base_cmd(self, url: str, cookie_args: list[str], site: Site | None = None) -> list[str]:
        cmd = [
            Config.YT_DLP_EXE,
            # Otherwise yt-dlp also reads a yt-dlp.conf from the -P folder, which may be shared with other people.
            "--ignore-config",
            # Its progress, for _follow_progress(): a line at most ten times a second. yt-dlp reports after each read,
            # and reads more and more at once, up to a second's worth: in steps of 64 KB the bar moves evenly. This made
            # no download slower (measured from 0.2 to 110 MB/s) and HLS, with its many small files, 45% faster; without
            # the limit of ten a second, HLS took 74% longer.
            "--newline",
            "--progress-template",
            _PROGRESS_TEMPLATE,
            "--progress-delta",
            "0.1",
            "--buffer-size",
            "64K",
            "--no-resize-buffer",
            "-f",
            site.ytdlp_format if site and site.ytdlp_format else Config.FORMAT,
            "-S",
            Config.FORMAT_SORT,
            # Fragments of a segmented (HLS) format, several at once. A plain file comes in one request: no
            # --http-chunk-size, whose range requests yt-dlp sends one after another (18% to 176% slower, measured).
            "-N",
            str(Config.CONCURRENT_FRAGMENTS),
            # A segment yt-dlp cannot get fails the download. By default it is left out, and a video with a hole in it,
            # or only its beginning, counts as downloaded.
            "--abort-on-unavailable-fragments",
            *_NOTE_BOTH_FILES,
            # Of an ffmpeg that fails to merge or convert, yt-dlp reports the last line: "Conversion failed!". Without
            # ffmpeg's lesser messages that line says why, "No space left on device" among others (_DISK_FULL_ERRORS).
            "--postprocessor-args",
            "ffmpeg:-loglevel error",
        ]
        cmd.extend(cookie_args)
        cmd.extend(
            [
                "-P",
                Config.DOWNLOAD_DIR,
                "-o",
                _output_template(),
                "--merge-output-format",
                Config.MERGE_FORMAT,
                "--remux-video",
                Config.MERGE_FORMAT,
                "--ffmpeg-location",
                os.path.dirname(Config.FFMPEG_EXE),  # project dir, or the system's (dependencies.py)
            ]
        )
        # YouTube needs a JavaScript runtime, and yt-dlp does not look in the project folder for one. Every site but X
        # gets it: X does not need it, and so works also with a yt-dlp too old to know the option.
        if site and site is not X and os.path.isfile(Config.DENO_EXE):
            cmd.extend(["--js-runtimes", f"deno:{Config.DENO_EXE}"])
        # Of every site: a t.co link of X can lead to any page. What X itself has keeps its name.
        cmd.extend(_own_id_for_page_results(url))
        # A stream has the same id the next time it is recorded, and yt-dlp's time in its title is cut off a long one:
        # the second recording overwrote the first. A live stream (no other video) gets the time it started in its name.
        started = time.strftime("%Y%m%d-%H%M%S")
        cmd.extend(["--parse-metadata", rf"%(live_status)s|%(id)s_{started}:^is_live\|(?P<id>.+)$"])
        # An X post can hold several videos, and a t.co link to one of them ends in ".../video/1": all of them are taken.
        cmd.extend(["--yes-playlist", "-I", f":{_X_LIST_LIMIT}"] if site is X else ["--no-playlist"])
        cmd.extend(["--", url])
        return cmd

    @contextlib.contextmanager
    def _follow_progress(self):
        """Gives (stdout, other) for one run of yt-dlp: a pipe that is read while yt-dlp runs, its progress handed to
        on_progress, and a list that gets the other lines.

        ProcessManager.run() returns what a child printed only when it has ended. The progress stays out of the list:
        the log shows that when a download fails, and hundreds of such lines pushed yt-dlp's error out of it.

        A run that does not come to its end (a failure, Stop, the program closing) takes the leftovers of its segmented
        downloads and conversions with it, see _remove_segmented_leftovers() and _remove_unfinished_conversions().
        """
        other: list[str] = []
        before = _files_before()
        self._unconverted = []
        read_end, write_end = os.pipe()

        def read():
            with open(read_end, errors="replace") as lines:  # as text=True in ProcessManager.run()
                for line in lines:
                    # One line must never stop the reading: a reader that has stopped closes the pipe, yt-dlp ends on it
                    # with the next line it writes, and a download that was fine counts as failed (-13, SIGPIPE).
                    try:
                        report = _PROGRESS_LINE.match(line)
                        progress = report and Progress.parse(report[1])
                        if progress:
                            self._on_progress(progress)
                    except Exception:  # noqa: BLE001 - see above
                        progress = None
                    if not progress and not _ABOUT_OUR_ARGUMENTS.search(line):
                        other.append(line)  # not a report, or not one that can be used: yt-dlp's output as any

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        completed = False
        try:
            yield write_end, other
            completed = True
        except subprocess.CalledProcessError:
            # Looked at before the cleanup below, which can make room on a full disk again.
            self._folder_problem = folder_problem(Config.DOWNLOAD_DIR)
            raise
        finally:
            os.close(write_end)  # the last copy: yt-dlp has ended, and so does the reader now
            reader.join()
            self._on_progress(None)
            if not completed and before is not None:
                _remove_segmented_leftovers("".join(other), before, self._logger)
                self._unconverted = _remove_unfinished_conversions("".join(other), before, self._logger)

    def run(self, url: str) -> bool:
        """Downloads one URL. Raises ShutdownRequested if the application is closing."""
        self.network_failure = self.stops_batch = False  # answers about this URL only, also if turned away below
        site = find_site(url)
        if site is None:
            self._logger.error("✗ Unsupported site, skipping: %s", url)
            return False

        original_url = url
        url = site.normalize(url)
        if url != original_url:
            self._logger.info("URL normalized: %s → %s", original_url, url)

        # yt-dlp notes the videos it has finished in this file: of a playlist, the next attempt takes only the missing
        # ones (_skip_finished). It is in memory, so nothing of it stays behind, however the program ends.
        with open(os.memfd_create("inamber-finished"), encoding="utf-8", errors="replace") as finished:
            return self._run_attempts(url, site, finished)

    def _run_attempts(self, url: str, site: Site, finished: TextIO) -> bool:
        cookies = self.cookies_for(site)
        non_retryable = (*Config.NON_RETRYABLE_PATTERNS, *site.non_retryable)
        record = ["--print-to-file", _FINISHED_TEMPLATE, f"/proc/self/fd/{finished.fileno()}"]

        for attempt in range(1, Config.MAX_RETRIES + 1):
            self._logger.info("[%d/%d] Preparing download: %s", attempt, Config.MAX_RETRIES, url)
            finished.seek(0)
            skip = _skip_finished(finished.read())  # nothing on the first attempt
            try:
                # cookie_args: for Firefox and the cookies file, a copy that lives as long as this run
                with cookies.cookie_args() as cookie_args, self._follow_progress() as (stdout, printed):
                    result = ProcessManager.run(
                        self._base_cmd(url, [*cookie_args, *record, *skip], site),
                        check=True,
                        stdout=stdout,
                        stderr=subprocess.PIPE,
                        text=True,
                        pass_fds=(finished.fileno(),),
                    )
                self._report_success(site, printed, result.stderr)
                return True
            except OSError as e:
                # The binary is missing or not executable: retrying cannot help, and letting the
                # exception escape used to abort the whole batch.
                self._logger.error("✗ Cannot execute yt-dlp: %s", e)
                self.stops_batch = e.errno != errno.E2BIG  # a URL too long for a command line says nothing about others
                return False
            except subprocess.CalledProcessError as e:
                # What went wrong is what yt-dlp reports on stderr. Its stdout carries lines such as
                # "[download] Destination: <title>", and a title can hold any phrase ("does not exist", "timed out").
                errors = e.stderr or ""
                # A download MERGE_FORMAT cannot hold is complete, and stays as it is. (Of a merge that fails this way,
                # the video and its audio are left in two files: that one is an error, and not in _unconverted.)
                no_fit = [line for line in errors.splitlines() if _CANNOT_HOLD.search(line)]
                if no_fit and len(no_fit) == len(self._unconverted):
                    self._logger.warning(
                        "! %s cannot hold this kind of video: the file stays as it was downloaded, nothing is re-encoded.",
                        Config.MERGE_FORMAT,
                    )
                    rest = [line for line in errors.splitlines() if line not in no_fit]
                    # 1: yt-dlp ended by itself. Killed (out of memory) it may not have come to every video yet.
                    if e.returncode == 1 and not any(map(_FAILURE.match, rest)):
                        self._report_success(site, printed, errors)
                        return True
                    errors = "\n".join(rest)
                self.network_failure = any(pat in errors for pat in NETWORK_ERRORS)

                self._logger.error(
                    "✗ Download failed (attempt %d/%d): return code %d", attempt, Config.MAX_RETRIES, e.returncode
                )
                # The log shows both, the errors last: with them first, the output of a long playlist that followed
                # pushed them out of the log panel, which keeps the newest lines.
                for line in "".join(printed).splitlines() + errors.splitlines():
                    if line.strip():
                        log = self._logger.error if line.startswith("ERROR") else self._logger.warning
                        log("  yt-dlp: %s", line.strip())

                if self._folder_problem:
                    self._logger.error(
                        "Cannot use the download folder %s: %s", Config.DOWNLOAD_DIR, self._folder_problem[1]
                    )
                # Errors only: yt-dlp also warns, in many lines, about a full disk it can do without (its cache, elsewhere).
                reasons = "\n".join(line for line in errors.splitlines() if line.startswith("ERROR"))
                full_disk = any(pat in reasons for pat in _DISK_FULL_ERRORS)
                self.stops_batch = bool(self._folder_problem or _CANNOT_START.search(errors) or full_disk)

                # Only for a guest: with the login cookies sent, X's answer means what it says (no video there).
                if site.login_error and site.login_error in errors and not cookie_args:  # as this run got them
                    self._logger.error("Hint: This error usually means you are not logged into %s.", site.name)
                    self._logger.error("   %s", site.login_hint)

                # Retrying is given up when no error is left that it could help with: of a list, one video failing for
                # good says nothing about the others. An error can go on over more lines (the one about a country).
                head, *parts = re.split(r"(?m)^(?=ERROR)", errors)
                failures: list[str] = []
                before = head  # what was printed since the first line of the last error
                for part in parts:
                    if part.startswith(_FFMPEG_ENDED):  # why it ended is in ffmpeg's own lines
                        failures.append(re.sub(r"(?m)^WARNING.*$", "", before) + part)
                    elif failures and _SEGMENT_GONE.match(part):  # one failure with the error before it
                        failures[-1] += part
                    else:
                        failures.append(part)
                    before = part.partition("\n")[2]
                failures = failures or [errors]  # without an "ERROR" line, all of stderr
                if full_disk or all(any(pat in failure for pat in non_retryable) for failure in failures):
                    self._logger.error("! Unrecoverable error detected, skipping retries: %s", url)
                    return False

                # No sweep of .part files here: yt-dlp resumes its own partial files (those of a segmented download
                # are gone already, see _follow_progress), and the folder may hold other programs' partial downloads.
                if attempt < Config.MAX_RETRIES:
                    self._logger.info("Waiting %d second(s) before retrying...", Config.RETRY_DELAY)
                    if ProcessManager.wait(Config.RETRY_DELAY):
                        ProcessManager.raise_if_stopped()
                else:
                    self._logger.error("! Reached the maximum number of attempts, giving up on download: %s", url)
        return False

    def _report_success(self, site: Site, printed: list[str], errors: str | None):
        for line in (errors or "").strip().splitlines():
            self._logger.debug("  yt-dlp: %s", line)
        self._logger.info("✓ Download successful")
        for line in printed:  # what of the URL may have been left out: say so
            if "because of --no-playlist" in line:  # one video of several
                self._logger.warning("! Only one video was downloaded, this URL has more (yt-dlp: %s)", line.strip())
            elif site is X and (at_limit := _LIST_AT_LIMIT.search(line)) and at_limit[1] != str(_X_LIST_LIMIT):
                self._logger.warning(
                    "! At most %d video(s) of a list are downloaded (yt-dlp: %s)", _X_LIST_LIMIT, line.strip()
                )


class DownloadThread(threading.Thread):
    """Background thread: syncs queue -> checks dependencies -> downloads one by one.

    on_finish(pending) is called with the URLs that still need to be downloaded
    (empty on normal completion) unless the application is shutting down.
    other_lines are the lines of the queue box without a supported URL (a note): they stay in download_queue.txt, during
    the batch too, so that they survive a crash.
    on_progress(progress, number, count) is called, from some other thread, with the Progress of URL *number* of *count*
    while it is downloaded, and with None when its download has ended.
    """

    def __init__(self, urls: list[str], on_finish, on_progress=lambda progress, number, count: None, other_lines=()):
        super().__init__(daemon=True)
        self.urls = urls
        self._other_lines = merge_unique(other_lines)
        self._on_finish = on_finish
        self._on_progress = on_progress
        self._logger = logging.getLogger("inamber")
        try:
            self._stale_list: set[str] = set(read_lines(Config.LIST_FILE))
        except OSError:
            self._stale_list: set[str] = set()

    def run(self):
        urls = [u.strip() for u in self.urls if u.strip()]
        remaining = list(urls)
        queue_mgr = QueueManager(self._logger)
        try:
            if not urls:
                self._logger.info("Queue is empty, nothing to do.")
                return

            # Double-buffering: the active queue lives in .processing.list (persisted first,
            # so a crash at any later point can be resumed); download_queue.txt is released and is
            # not touched again until the batch ends, so URLs may be appended to it meanwhile.
            queue_mgr.save(urls)
            try:
                # The GUI list (= urls and other_lines) is the source of truth; keep any new external additions
                # that arrived since thread creation rather than wiping them out.
                current = read_lines(Config.LIST_FILE)
                batch_set = set(urls)
                new_additions = [u for u in current if u not in self._stale_list and u not in batch_set]
                lines = merge_unique(self._other_lines, new_additions)
                if lines != current:  # an unchanged file is left alone (see _finish)
                    atomic_write_lines(Config.LIST_FILE, lines)
                # Successful reset means download_queue.txt now holds only other_lines and clean new additions;
                # only the former stay stale, so re-added URLs during download won't be discarded.
                self._stale_list = set(self._other_lines)
            except OSError as e:
                self._logger.warning("Cannot reset download_queue.txt: %s", e)
                try:
                    # Its current lines are batch leftovers, not new additions (see _finish).
                    self._stale_list = set(read_lines(Config.LIST_FILE))
                except OSError:
                    pass

            # Deno only for a batch with a URL of another site: yt-dlp never needs it for X.
            if not EnvManager(self._logger).check_all(js_runtime=any(find_site(u) not in (None, X) for u in urls)):
                self._logger.error("Dependencies missing, download aborted.")
                return

            # Fail now, once, instead of after MAX_RETRIES attempts for every single URL.
            try:
                os.makedirs(Config.DOWNLOAD_DIR, exist_ok=True)
            except OSError:
                pass  # reported by folder_problem() below
            problem = folder_problem(Config.DOWNLOAD_DIR)
            if problem:
                self._logger.error("Cannot use the download folder %s: %s", Config.DOWNLOAD_DIR, problem[1])
                return

            i = 0  # the URL of the loop below that core.run() is at; 0: none yet
            core = DownloaderCore(self._logger, on_progress=lambda progress: self._on_progress(progress, i, len(urls)))
            core.prepare(urls)
            success_count = failed_count = 0
            offline: list[str] = []  # failed only because the network is down: kept, not recorded as failed
            streak = 0  # consecutive network failures
            remaining = []

            for i, url in enumerate(urls, 1):
                self._logger.info("-" * 40)
                self._logger.info("Processing [%d/%d]: %s", i, len(urls), url)

                # Atomic update of .processing.list (core of crash-resume)
                remaining = offline + urls[i - 1 :]
                queue_mgr.save(remaining)

                try:
                    ok = core.run(url)
                except ShutdownRequested:
                    raise
                except Exception:
                    # One URL must not take the rest of the queue down with it.
                    self._logger.exception("Unexpected error while downloading %s", url)
                    ok = False

                if ok:
                    success_count += 1
                    streak = 0
                elif core.stops_batch:  # "remaining" still holds this URL
                    self._logger.error(
                        "The next URLs would fail the same way; stopping. %d URL(s) stay in the list.", len(remaining)
                    )
                    break
                elif core.network_failure:
                    offline.append(url)
                    streak += 1
                    if streak >= OFFLINE_STREAK_LIMIT:
                        self._logger.error(
                            "The network seems to be down (%d failure(s) in a row); stopping. "
                            "%d URL(s) stay in the list.",
                            streak,
                            len(offline) + len(urls) - i,
                        )
                        remaining = offline + urls[i:]
                        break
                else:
                    failed_count += 1
                    streak = 0
                    self._record_failure(url)
            else:
                remaining = offline

            self._logger.info("=" * 44)
            self._logger.info("Task complete! Successfully downloaded %d / %d video(s).", success_count, len(urls))
            if failed_count:
                self._logger.error("Some URLs failed to download. Check failed_urls.txt for details.")

        except CancelRequested:
            # Not a shutdown: _finish() still runs and hands the unfinished URLs back to the list.
            self._logger.warning("Download cancelled; %d URL(s) stay in the list.", len(remaining))
        except ShutdownRequested:
            self._logger.warning(
                "Download interrupted by shutdown; %d URL(s) kept in .processing.list for resume.", len(remaining)
            )
        except Exception:
            self._logger.critical("Unexpected fatal error in background thread.", exc_info=True)
        finally:
            # On shutdown keep .processing.list untouched: it is resumed on the next launch.
            if not ProcessManager.is_shutting_down():
                self._finish(remaining, queue_mgr)

    def _record_failure(self, url: str):
        # Listed once: the file used to gain another copy of a URL each time a batch retried it.
        try:
            failed = read_lines(Config.FAILED_FILE)
            if url not in failed:
                atomic_write_lines(Config.FAILED_FILE, failed + [url])
        except OSError as e:
            # The URL is not queued any more: the log is the only place left that names it.
            self._logger.error("Cannot record the failed URL in failed_urls.txt (%s): %s", e, url)

    def _finish(self, remaining: list[str], queue_mgr: QueueManager):
        # Hand unfinished URLs back to download_queue.txt (plus anything appended meanwhile), followed by
        # other_lines, and retire the processing queue.
        pending = remaining
        try:
            current = read_lines(Config.LIST_FILE)
            added = [u for u in current if u not in self._stale_list]
            pending = merge_unique(remaining, added)
            lines = merge_unique(pending, self._other_lines)
            # Rewriting replaces the file (temp file + fsync takes milliseconds): a URL appended by
            # another program in that window would be lost, so only rewrite when something changed.
            if lines != current:
                atomic_write_lines(Config.LIST_FILE, lines)
            queue_mgr.clear()
        except OSError as e:
            self._logger.error("Cannot update download_queue.txt: %s", e)
        self._on_finish(pending)
