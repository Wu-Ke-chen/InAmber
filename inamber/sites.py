"""Supported sites and URL helpers.

Every http(s) URL can be downloaded: yt-dlp knows the site or answers "Unsupported URL", which is not retried. A site
that needs more than that (its URLs normalised, its login found in the browsers, its own errors or format) gets a
`Site(...)` appended to SITES - URL filtering, normalisation, login-cookie detection and error handling are all driven
by its fields. Every other URL is downloaded as one of GENERIC.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

# Splits glued pastes such as "https://a/1https://b/2" before every scheme (in any case, like Site.matches).
_URL_START_RE = re.compile(r"(?=https?://)", re.IGNORECASE)
# "?u=", "&u=" or "#u=" at the end of a URL: a parameter still without a value, so a URL right behind it is its value.
# The "=" that ends a value ("?igsh=MWx4NmE5==") is not one.
_EMPTY_PARAMETER = re.compile(r"[?&#][^=&#?/]*=$")
# Copied along from web pages (zero-width spaces and joiners, byte order marks); never part of a URL.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))
# Punctuation of the text around a URL: "(https://t.co/x),", "see https://t.co/x.", "「https://x.com/u/status/1」<...".
# Not "…": it marks a URL cut short in display text, and without it that would be another, shorter one.
_TRAILING_PUNCTUATION = ".,;:!?'\"()[]{}<>，。、；：！？（）「」『』【】《》〈〉“”‘’・"
# In no URL anyone can download: control characters (subprocess refuses a NUL in an argument) and "…", which display
# text puts where it cut a link short.
_NOT_IN_A_URL = re.compile(r"[\x00-\x1f\x7f\u2026]")
_ASCII = re.compile(r"[!-~]*")
# What ends a URL also without a space behind it: the quotes and angle brackets of markup (<a href="…">, JSON)...
_MARKUP = re.compile(r'["<>`]')
# ... and Chinese punctuation ("https://a.example/1，很好看"). A URL that holds such a mark itself (".../wiki/甲（乙）") is
# cut short there; from the address bar of a browser it comes encoded. What stays whole: a media file name
# (".../影片（完整版）.mp4"), and "。" in a host and quotes in a path in front of an ASCII character, which are in some
# real URLs ("www.example。com", ".../the-kids’-show").
_MARKS = "，！？；：、「」『』【】《》〈〉（）～｜。“”‘’"
# The extensions yt-dlp takes for those of media (MEDIA_EXTENSIONS and its manifests).
_MEDIA = (
    "3g2|3gp|aac|aiff|alac|ape|asf|avi|divx|f4a|f4b|f4f|f4m|f4v|flac|flv|m3u8|m4a|m4b|m4p|m4r|m4v|mk3d|mka|mkv|mov|mp3"
    "|mp4|mpd|mpeg|mpg|oga|ogg|ogv|ogx|opus|smil|spx|ts|vorbis|wav|weba|webm|wma|wmv"
)
_URL_WITHOUT_TEXT = re.compile(
    rf"https?://(?:[^/?#{_MARKS}]+|。(?=[!-~]))*"
    rf"(?:[/?#](?:.*\.(?:{_MEDIA})(?![0-9a-z]))?(?:[^{_MARKS}]+|[“”‘’](?=[!-~]))*)?",
    re.IGNORECASE,
)


def _hostname(url: str) -> str:
    """The host of *url* in lowercase, without port and trailing dot; "" if it has none or cannot be parsed."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:  # an unbalanced "[" in the host part
        return ""
    return host.rstrip(".")  # "x.com." is x.com


@dataclass(frozen=True)
class Site:
    name: str
    url_prefixes: tuple[str, ...]
    cookie_domains: tuple[str, ...]  # cookies of these domains (and subdomains) are used
    login_cookie: str  # cookie whose presence proves "logged in"
    required_cookies: tuple[str, ...]  # cookies a cookies file must contain to be useful
    probe_url: str  # cheap URL used to test cookie extraction
    cookies_name: str  # this site's cookies file in the project folder (one per site)
    # group(1) = the URL to keep, the rest is stripped. A URL of the site that it does not match (a profile page, the
    # home page) is not one the site can download, so it does not count. None: every URL with a prefix counts.
    canonical_url: re.Pattern | None = None
    non_retryable: tuple[str, ...] = ()  # yt-dlp messages that retrying cannot fix
    login_error: str = ""  # yt-dlp message that means "not logged in"
    login_hint: str = ""  # actionable remediation advice displayed to the user
    ytdlp_format: str | None = None  # yt-dlp's -f for this site; None: Config.FORMAT

    def __post_init__(self):
        # Browsers are searched for login_cookie on cookie_domains, and what is found is kept in cookies_name.
        if self.login_cookie and not (self.cookie_domains and self.cookies_name):
            raise ValueError(f"Site {self.name!r}: a login_cookie needs cookie_domains and cookies_name")

    def matches(self, url: str) -> bool:
        """True if this site can download *url*."""
        # A scheme or host in capitals is the same URL (typed, or capitalised by a phone); url_prefixes are lowercase.
        if not url.lower().startswith(self.url_prefixes):
            return False
        if self.canonical_url is not None:
            if not self.canonical_url.match(url):
                return False
            # An ellipsis in the text behind the URL does not cut it short: "https://x.com/u/status/1太好笑了…"
            url = url[: _ASCII.match(url).end() + 1]
        # No downloadable URL has a character of _NOT_IN_A_URL, whatever the site says. Nothing else tells which of its
        # URLs a site without a canonical_url can download: any with a host.
        return bool(_hostname(url)) and not _NOT_IN_A_URL.search(url)

    def claims(self, url: str) -> bool:
        """True if *url* is on a host of url_prefixes or a subdomain of one (x.com, pic.x.com, t.co): a page there that
        this site cannot download (a profile) does not count, instead of being downloaded as one of GENERIC."""
        host = _hostname(url)
        return bool(host) and any(host == h or host.endswith("." + h) for h in self._hosts())

    def _hosts(self) -> set[str]:
        return {_hostname(prefix) for prefix in self.url_prefixes} - {""}

    def normalize(self, url: str) -> str:
        """The form of *url* that is downloaded and de-duplicated on: scheme and host in lowercase. With a canonical_url
        also without query, fragment and trailing slash, and cut after the canonical URL. Without one nothing else
        changes: on other sites the query can be the video itself (YouTube's watch?v=)."""
        cleaned = url.strip()
        if self.canonical_url:
            cleaned = cleaned.split("?")[0].split("#")[0].rstrip("/")
            m = self.canonical_url.match(cleaned)
            if m:
                # Match only what follows the status id. A substring search on the whole URL
                # would also cut user names, e.g. "x.com/likesbot/status/1" -> "x.com".
                cleaned = m.group(1)
        scheme, sep, rest = cleaned.partition("://")
        if sep:  # the path keeps its case: a t.co code is case-sensitive
            # The host ends at the path, the query or the fragment ("https://a.example?v=AbC" keeps its "AbC"); a
            # user name before an "@" keeps its case.
            authority = re.match(r"[^/?#]*", rest).group()
            userinfo, at, host = authority.rpartition("@")
            cleaned = f"{scheme.lower()}://{userinfo}{at}{host.lower()}{rest[len(authority) :]}"
        return cleaned


X = Site(
    name="X (Twitter)",
    url_prefixes=(
        "https://x.com/",
        "https://www.x.com/",
        "https://mobile.x.com/",
        "https://m.x.com/",
        "https://twitter.com/",
        "https://www.twitter.com/",
        "https://mobile.twitter.com/",
        "https://m.twitter.com/",
        # Short links are passed through unchanged: yt-dlp's twitter:shortener extractor
        # follows the redirect (to an X post or to any other site the link points to).
        "https://t.co/",
    ),
    cookie_domains=("x.com", "twitter.com"),
    login_cookie="auth_token",
    required_cookies=("auth_token", "ct0"),
    probe_url="https://x.com/x/status/1",
    cookies_name="cookies.txt",  # the file name documented for X (README); keep it
    # What the X extractors of yt-dlp take (measured), and only that: a post (/<user>/status/<id>, /i/web/status/<id>,
    # /statuses/<id>; /video/1, /photo/1 ... are stripped), a broadcast or Space, a card or video page, a t.co short
    # link. Other pages of X (the home page, a profile, a search) go to yt-dlp's generic extractor and fail. The id or
    # code must end there: before a letter, a digit, "-", "_", "%", "." or "⋯" it goes on or was cut short, and the
    # part in front of it would be another post or short link. Anything else is text written straight behind the URL
    # ("https://x.com/u/status/1和", "**https://t.co/AbC**").
    canonical_url=re.compile(
        r"^(https?://(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/"
        r"(?:(?:i/web|[^/]+)/status(?:es)?/\d+|statuses/\d+|i/(?:broadcasts|spaces)/[0-9a-z]+"
        r"|i/cards/tfw/v1/\d+|i/videos(?:/tweet)?/\d+)"
        r"|https?://t\.co/[0-9a-z]+)(?![0-9a-z_%.\u22ef-])",
        re.IGNORECASE | re.ASCII,  # ASCII: "１０分鐘" behind an id is not part of it
    ),
    non_retryable=(
        "No video could be found",
        "This tweet is unavailable",
        "Account suspended",
        "does not exist",
        "Private video",
        "Requested content is not available",
        "has been withheld",
    ),
    login_error="No video could be found",
    login_hint="Please log into x.com in your browser, then restart the downloader.",
    # X serves every resolution as one progressive mp4 over https ("http-<bitrate>"): taken first, it needs no merge and
    # no HLS. Only from X's own host: a post or t.co link can lead to another site, where a progressive file is often only
    # a small one (YouTube's 360p, Vimeo's "http-720p").
    ytdlp_format="best[format_id^=http][url*=.twimg.com]/bv*+ba/b",
)

SITES: list[Site] = [X]

# Every other http(s) URL: yt-dlp knows the site, or says "Unsupported URL", which is not retried (Config). Not in
# SITES, so that a Site appended there still comes first. Nothing tells whether a browser is logged into an arbitrary
# site (no login_cookie): its URLs get the cookies of the browser chosen in Settings (Config.OTHER_SITES_BROWSER), or
# none.
GENERIC = Site(
    name="this site",  # as in "not logged into this site"
    url_prefixes=("https://", "http://"),
    cookie_domains=(),
    login_cookie="",
    required_cookies=(),
    # Any page: the probe only checks that yt-dlp reads the chosen browser's cookies, which it does before its first
    # request. .invalid never resolves (RFC 2606): nothing is sent anywhere, and no cookie is for that domain.
    probe_url="https://example.invalid/",
    cookies_name="",  # none: BrowserCookieManager never looks for a cookies file of such a site
    # As yt-dlp writes them for every site (yt_dlp/extractor/common.py, YoutubeDL.py), not as one site words them.
    non_retryable=(
        "for how to manually pass cookies",  # the end of each "log in" message, YouTube's "Sign in to confirm" too
        "This video is DRM protected",
        "You might want to use a VPN or a proxy server",  # added to every geo restriction error
    ),
    login_error="for how to manually pass cookies",
    login_hint="Log into the site in your browser, then choose that browser under Settings → Advanced.",
)


def find_site(url: str) -> Site | None:
    """The site that downloads *url*: the first entry of SITES that can. None for a page on the hosts of an entry that
    none of them can download (X's profile pages: yt-dlp cannot either), and for what is not a URL; GENERIC for the
    rest."""
    url = url.strip()
    site = next((s for s in SITES if s.matches(url)), None)
    if site or any(s.claims(url) for s in SITES):
        return site
    return GENERIC if GENERIC.matches(url) else None


def normalize_url(url: str) -> str:
    """The canonical form of *url*, a URL of a supported site (see Site.normalize)."""
    return find_site(url).normalize(url)


def _split_glued(token: str) -> list[str]:
    """*token* cut before every "http(s)://", except where it is the value of a parameter of the URL before it, as in
    "?u=https://b.example/v": it stays part of that URL. (Text before a URL is not one: "url=https://..." is still
    cut.)"""
    parts: list[str] = []
    last = ""  # the piece before this one: a parameter at the end of parts[-1] is all in it
    for piece in _URL_START_RE.split(token):
        if parts and _EMPTY_PARAMETER.search(last) and parts[-1].lower().startswith(("http://", "https://")):
            parts[-1] += piece
        else:
            parts.append(piece)
        last = piece
    return parts


def extract_urls(text: str) -> list[str]:
    """Returns the supported URLs found in *text*, de-duplicated by normalized form.

    - A line starting with "#" is a note, as in yt-dlp's batch files: nothing on it counts. Lines are split where the
      queue box splits them (str.splitlines()), which keeps the lines without a URL through a batch.
    - Tokens are split on whitespace, so notes after a URL are not passed to yt-dlp.
    - URLs pasted back-to-back without a separator are split apart; a URL in the query of another stays in it.
    - Punctuation and markup around a URL, Chinese text behind it from a punctuation mark on, and invisible characters
      copied from a web page are not part of it.
    - ".../status/1", ".../status/1/video/1" and ".../status/1?s=20" count as one URL (an X post); on other sites the
      query is part of the URL (".../watch?v=A" and ".../watch?v=B" are two).
    """
    urls: list[str] = []
    seen: set[str] = set()
    # "……" is punctuation of Chinese text; where a link is cut short, there is one "…" (see _NOT_IN_A_URL). It is
    # taken out before anything else, so that no file name named in a remark behind it (".mp3") takes the remark along.
    for line in text.translate(_INVISIBLE).replace("……", " ").replace("⋯⋯", " ").splitlines():
        if line.lstrip().startswith("#"):
            continue
        for token in line.split():
            for part in _split_glued(token):
                part = _MARKUP.split(part, maxsplit=1)[0]
                if url := _URL_WITHOUT_TEXT.match(part):
                    part = url[0]
                part = part.rstrip(_TRAILING_PUNCTUATION)
                site = find_site(part)  # once: normalize_url() looks it up again, and this runs on every key press
                if site:
                    key = site.normalize(part)
                    if key not in seen:
                        seen.add(key)
                        urls.append(part)
    return urls
