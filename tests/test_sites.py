"""sites.py: which URLs are accepted, and how they are normalized."""

import unittest

from common import Base, DownloaderCore, merge_unique, sites


class TestNormalizeAndExtract(Base):
    def test_normalize(self):
        n = sites.normalize_url
        cases = {
            "https://x.com/u/status/123": "https://x.com/u/status/123",
            "https://x.com/u/status/123/": "https://x.com/u/status/123",
            "https://x.com/u/status/123?s=20&t=abc": "https://x.com/u/status/123",
            "https://x.com/u/status/123/video/1": "https://x.com/u/status/123",
            "https://x.com/u/status/123/photo/2#frag": "https://x.com/u/status/123",
            "https://twitter.com/u/status/123/analytics": "https://twitter.com/u/status/123",
            "https://x.com/i/web/status/555": "https://x.com/i/web/status/555",
            # Regressions: the old substring search truncated these to "https://x.com"
            "https://x.com/likesbot/status/42": "https://x.com/likesbot/status/42",
            "https://x.com/video/status/42": "https://x.com/video/status/42",
            "https://x.com/historyfan/status/42/video/1": "https://x.com/historyfan/status/42",
            "https://x.com/hiddengem/status/7": "https://x.com/hiddengem/status/7",
            # Non-status URLs are left alone (minus query/fragment/trailing slash)
            "https://x.com/i/spaces/1abc?x=1": "https://x.com/i/spaces/1abc",
        }
        for src, want in cases.items():
            self.assertEqual(n(src), want, src)

    def test_extract_urls(self):
        text = (
            "https://x.com/a/status/1\n"
            "https://x.com/a/status/1/video/1\n"  # duplicate after normalisation
            "https://x.com/b/status/2https://x.com/c/status/3\n"  # glued paste
            "https://x.com/d/status/4   my note here\n"  # trailing note
            "[2026-09-28 17:50:24] https://twitter.com/e/status/5\n"  # an old format of the failed URLs
            "http://evil.example/https://x.com/g/status/7\n"
            "ftp://x.com/a\n"
            "just text\n"
            "https://www.x.com/f/status/6\n"
        )
        self.assertEqual(
            sites.extract_urls(text),
            [
                "https://x.com/a/status/1",
                "https://x.com/b/status/2",
                "https://x.com/c/status/3",
                "https://x.com/d/status/4",
                "https://twitter.com/e/status/5",
                "http://evil.example/",  # another site: yt-dlp decides
                "https://x.com/g/status/7",
                "https://www.x.com/f/status/6",
            ],
        )

    def test_merge_unique(self):
        self.assertEqual(merge_unique(["a", "b", " "], ["b", "c", "a"]), ["a", "b", "c"])

    def test_tco_short_links_are_accepted_unchanged(self):
        self.assertIs(sites.find_site("https://t.co/AbC123xyz"), sites.X)
        self.assertEqual(sites.normalize_url("https://t.co/AbC123xyz?amp=1/"), "https://t.co/AbC123xyz")
        self.assertIsNone(sites.find_site("http://t.co/AbC123xyz"))
        self.assertIs(sites.find_site("https://t.com/AbC123xyz"), sites.GENERIC)  # another site, not X
        self.assertEqual(
            sites.extract_urls("see https://t.co/AbC123xyz\nhttps://t.co/AbC123xyz/"), ["https://t.co/AbC123xyz"]
        )
        cmd = DownloaderCore(self.log)._base_cmd("https://t.co/AbC123xyz", [])
        self.assertEqual(cmd[-2:], ["--", "https://t.co/AbC123xyz"])


class TestUrlsAsPeopleWriteThem(Base):
    """Real spellings of X post URLs that the queue did not count (measured): a host or scheme in capitals (typed, or
    capitalised by a phone), and the m. hosts that X and yt-dlp use. They stayed out of the batch without a word."""

    def test_capitals_in_the_scheme_or_host_are_accepted_and_written_small(self):
        text = "https://X.com/User/status/1\nHTTPS://Twitter.COM/u/status/2\nHttps://T.co/AbC123xyz"
        self.assertEqual(
            [sites.normalize_url(u) for u in sites.extract_urls(text)],
            ["https://x.com/User/status/1", "https://twitter.com/u/status/2", "https://t.co/AbC123xyz"],
        )

    def test_the_m_hosts_are_accepted(self):
        text = "https://m.twitter.com/u/status/3/video/1 https://m.x.com/u/status/4?s=20"
        self.assertEqual(
            [sites.normalize_url(u) for u in sites.extract_urls(text)],
            ["https://m.twitter.com/u/status/3", "https://m.x.com/u/status/4"],
        )

    def test_the_same_post_written_differently_is_one_url(self):
        self.assertEqual(len(sites.extract_urls("https://x.com/u/status/5 https://X.COM/u/status/5/")), 1)

    def test_punctuation_of_the_text_around_a_url_is_not_part_of_it(self):
        # yt-dlp got "https://t.co/AbC123xyz)," and the like: a short link that no longer exists.
        text = (
            "(https://t.co/AbC123xyz), see https://t.co/Def456uvw. 「https://x.com/a/status/1」"
            '<https://t.co/Ghi789rst> "https://t.co/Jkl012mno"; https://t.co/Pqr345stu!'
        )
        self.assertEqual(
            sites.extract_urls(text),
            [
                "https://t.co/AbC123xyz",
                "https://t.co/Def456uvw",
                "https://x.com/a/status/1",
                "https://t.co/Ghi789rst",
                "https://t.co/Jkl012mno",
                "https://t.co/Pqr345stu",
            ],
        )

    def test_text_written_straight_behind_an_x_url_does_not_hide_it(self):
        # Chinese is written without spaces. The first URL of such a line did not count, and the line left the list once
        # the second one was downloaded.
        first, second = "https://x.com/a/status/1", "https://x.com/b/status/2"
        for between in ("和", "很好看", "。太好看了", "」和「", "`和`", "**", "|", "……", "⋯⋯", "１０分鐘"):
            with self.subTest(between):
                found = sites.extract_urls(f"看{first}{between}{second}")
                self.assertEqual([sites.normalize_url(u) for u in found], [first, second])
        for tail in ("真的", "真的好笑…", "……"):
            with self.subTest(tail=tail):
                found = sites.extract_urls("https://t.co/AbC123xyz" + tail)
                self.assertEqual([sites.normalize_url(u) for u in found], ["https://t.co/AbC123xyz"])
        # What may be part of the id or code, or says that it was cut short, is not text behind it.
        for tail in ("a", "Z", "-", "_b", "%20", ".5", "\u22ef"):
            with self.subTest(tail=tail):
                self.assertIsNone(sites.find_site(first + tail))

    def test_a_url_cut_short_with_an_ellipsis_does_not_count(self):
        # Display text shortens links ("https://t.co/AbC12…"): taken without the "…", it is another short link (or
        # another post), which can lead anywhere.
        self.assertEqual(sites.extract_urls("https://t.co/AbC12… https://x.com/u/status/12…"), [])
        self.assertEqual(sites.extract_urls("https://x.com/u/status/1?s=2…"), [])  # also with a canonical_url

    def test_urls_glued_together_are_split_whatever_their_case(self):
        self.assertEqual(
            sites.extract_urls("https://x.com/a/status/1HTTPS://x.com/b/status/2"),
            ["https://x.com/a/status/1", "HTTPS://x.com/b/status/2"],
        )

    def test_pages_of_x_that_are_not_a_post_do_not_count(self):
        # They were counted as valid URLs, went to yt-dlp, which hands them to its generic extractor (measured), and
        # ended in failed_urls.txt as "Unsupported URL".
        for url in (
            "https://x.com/",
            "https://x.com/someone",
            "https://x.com/someone/media",
            "https://twitter.com/home",
            "https://x.com/search?q=cats",
            "https://x.com/i/bookmarks",
            "https://t.co/",
        ):
            with self.subTest(url):
                self.assertIsNone(sites.find_site(url))
                self.assertEqual(sites.extract_urls(url), [])

    def test_an_id_or_code_followed_by_something_else_is_not_cut_short(self):
        # Cut at the NUL, the short link below would have become https://t.co/AbC, another link.
        for url in ("https://t.co/AbC\x00def", "https://t.co/AbC-def", "https://x.com/u/status/12abc"):
            with self.subTest(url=url):
                self.assertIsNone(sites.find_site(url))

    def test_everything_the_x_extractors_of_yt_dlp_take_still_counts(self):
        for url in (
            "https://x.com/u/status/1",
            "https://x.com/i/web/status/2",
            "https://x.com/i/status/3",
            "https://twitter.com/statuses/4",
            "https://x.com/i/broadcasts/1ABCdefGHIjkl",
            "https://x.com/i/spaces/1ABCdefGHIjkl",
            "https://twitter.com/i/cards/tfw/v1/5",
            "https://twitter.com/i/videos/tweet/6",
            "https://t.co/AbC123xyz",
        ):
            with self.subTest(url):
                self.assertIs(sites.find_site(url), sites.X)
                self.assertEqual(sites.normalize_url(url + "/?s=20"), url)

    def test_invisible_characters_copied_from_a_web_page_are_dropped(self):
        text = "https://t.co/AbC123xyz\u200b\nhttps://x.com/a/status/2\ufeff https://t.co/Def\u200d456uvw"
        self.assertEqual(
            sites.extract_urls(text), ["https://t.co/AbC123xyz", "https://x.com/a/status/2", "https://t.co/Def456uvw"]
        )

    def test_chinese_text_and_markup_behind_a_url_are_not_part_of_it(self):
        # A share text of an app, a sentence, copied HTML: all of it went to yt-dlp as the URL, and failed_urls.txt kept
        # it that way.
        url = "http://xhslink.com/a/AbC123"
        for text in (
            f"{url}，复制本条信息，打开【小红书】App查看精彩内容！",
            f"看{url}，很好看",
            f"{url}。很好看",
            f"{url}！超讚",
            f"「{url}」很棒",
            f"“{url}”很棒",
            f"{url}（附字幕）",
            f'<a href="{url}">影片</a>',
            f"<a href='{url}'>影片</a>",
            f'{{"url":"{url}","n":1}}',
            f"`{url}`嗎",
        ):
            with self.subTest(text):
                self.assertEqual(sites.extract_urls(text), [url])

    def test_a_url_of_chinese_words_ends_at_chinese_punctuation_too(self):
        # It cannot be told whether ".../wiki/甲（乙）" holds the mark itself: taken for text, as it mostly is.
        for url, behind in (
            ("https://a.example/影片/第一集", "，很好看"),
            ("https://a.example/影片/第一集", "。很好看，推薦"),
            ("https://a.example/影片/第一集", "～好看"),
            ("https://a.example/影片/第一集", "｜下一集"),
            ("https://a.example/影片/第一集", "……"),
            ("https://a.example/影片/第一集", "⋯⋯好看"),
            ("https://a.example", "……"),
            ("https://a.example/アニメ・第一話", "・"),
            ("https://zh.wikipedia.org/wiki/甲", "（乙）丙"),
        ):
            with self.subTest(url + behind):
                self.assertEqual(sites.extract_urls(url + behind), [url])

    def test_a_file_name_or_host_with_such_a_mark_stays_whole(self):
        for url in (
            "https://a.example/uploads/進め！むじな-instrumental.mp3",
            "https://a.example/影片（完整版）.mp4?t=1",
            "https://a.example/歌曲（現場版）.flac",  # every extension yt-dlp takes for media, not only those of videos
            "https://a.example/第（1）話.ogv",
            "https://a.example/it’s-here",
            "https://a.example/the-kids’-show",
            "https://www.example。com/v",
        ):
            with self.subTest(url):
                self.assertEqual(sites.extract_urls(url), [url])
                self.assertEqual(sites.extract_urls(url + "，很好看"), [url])

    def test_a_remark_that_names_a_file_does_not_take_the_url_with_it(self):
        # Taken for the end of a file name in the URL, it made one URL with "…" in it, which does not count.
        for url in ("https://x.com/u/status/1", "https://youtu.be/dQw4w9WgXcQ"):
            for mark in ("……", "⋯⋯"):
                with self.subTest(url + mark):
                    self.assertEqual(sites.extract_urls(f"{url}{mark}配樂是晴天.mp3"), [url])


class TestNotesInTheList(Base):
    """A line starting with "#" is a note, as in yt-dlp's batch files: it is how a URL is kept for later. Without the
    rule the only notes were lines without a URL of a supported site, and with every site supported a note that names
    a link would be downloaded."""

    def test_a_line_starting_with_a_hash_is_a_note(self):
        text = (
            "# https://x.com/a/status/1\n"
            "   #https://x.com/b/status/2 kept for later\n"
            "\u200b# https://x.com/c/status/3\n"  # invisible characters do not hide the "#"
            "https://x.com/d/status/4 #not-a-note https://x.com/e/status/5\n"
        )
        self.assertEqual(sites.extract_urls(text), ["https://x.com/d/status/4", "https://x.com/e/status/5"])

    def test_lines_are_split_where_the_queue_box_splits_them(self):
        # The box keeps the lines without a URL through a batch, split with str.splitlines(), which also breaks at
        # U+2028: had the note rule seen one line here, the URL would be neither downloaded nor kept.
        self.assertEqual(sites.extract_urls("# note\u2028https://x.com/a/status/1"), ["https://x.com/a/status/1"])


class TestOtherSites(Base):
    """Only X URLs counted: a URL of any other site stayed in the box as a note, although yt-dlp downloads from more than
    a thousand sites. Now every http(s) URL counts, and yt-dlp decides; X's own rules stay as they were."""

    def test_any_other_http_url_counts_as_written(self):
        urls = [
            "https://www.youtube.com/watch?v=AbC123xyz",
            "https://youtu.be/AbC123xyz?si=Q",
            "http://video.example/clip.mp4",
            "https://www.bilibili.com/video/BV1xx411c7mD/?p=2",
        ]
        for url in urls:
            with self.subTest(url):
                self.assertIs(sites.find_site(url), sites.GENERIC)
        self.assertEqual(sites.extract_urls("\n".join(urls)), urls)

    def test_the_query_of_another_site_is_part_of_its_url(self):
        # On YouTube the query is the video: dropped as for X, two videos were one URL, and yt-dlp got no video id.
        self.assertEqual(
            sites.extract_urls("https://www.youtube.com/watch?v=A https://www.youtube.com/watch?v=B"),
            ["https://www.youtube.com/watch?v=A", "https://www.youtube.com/watch?v=B"],
        )
        self.assertEqual(
            sites.normalize_url("HTTPS://WWW.YouTube.COM/watch?v=AbC#t=5"), "https://www.youtube.com/watch?v=AbC#t=5"
        )
        self.assertEqual(sites.normalize_url("https://Video.Example?v=AbC"), "https://video.example?v=AbC")
        self.assertEqual(sites.normalize_url("https://Me@Video.Example/v/1/"), "https://Me@video.example/v/1/")

    def test_pages_on_the_hosts_of_x_are_still_for_x_alone(self):
        # yt-dlp has no extractor for them: as one of GENERIC they would fail as "Unsupported URL".
        for url in (
            "https://pic.x.com/AbC123",
            "https://help.twitter.com/en",
            "https://x.com./u/status/1",
            "http://x.com/u/status/1",
            "https://x.com/someone",
        ):
            with self.subTest(url):
                self.assertIsNone(sites.find_site(url))

    def test_a_url_in_the_query_of_another_stays_part_of_it(self):
        self.assertEqual(
            sites.extract_urls("https://a.example/r?u=https://b.example/v"),
            ["https://a.example/r?u=https://b.example/v"],
        )
        # Also behind other parameters, in the fragment, and twice over.
        nested = "https://a.example/r?x=1&url=https://b.example/#next=https://c.example/v"
        self.assertEqual(sites.extract_urls(nested), [nested])
        # Text before a URL is not a URL: these are still cut off, as before.
        self.assertEqual(
            sites.extract_urls("url=https://x.com/a/status/1 [url=https://x.com/b/status/2]"),
            ["https://x.com/a/status/1", "https://x.com/b/status/2"],
        )

    def test_a_url_that_ends_in_equals_does_not_take_in_the_next_one(self):
        # A share URL of Instagram, pasted twice in a row: the two were one URL, of which yt-dlp takes the first only,
        # and the line left the list as downloaded.
        for first, second in (
            ("https://www.instagram.com/reel/AAA/?igsh=MWx4NmE5==", "https://www.instagram.com/reel/BBB/?igsh=Zm9v=="),
            ("https://a.example/v?a=1&sig=YWI=", "https://a.example/w"),
            ("https://a.example/v/YWI=", "https://a.example/w"),
        ):
            with self.subTest(first):
                self.assertEqual(sites.extract_urls(first + second), [first, second])

    def test_what_no_site_can_download_does_not_count(self):
        for url in (
            "https://",
            "https:///v/1",
            "https://video.example/a\x00b",
            "https://video.example/a\x7fb",
            "https://youtu.be/AbC12\u2026",
            "https://x.com/a\x00b/status/1",
            "ftp://video.example/clip.mp4",
        ):
            with self.subTest(url=url):
                self.assertIsNone(sites.find_site(url))


if __name__ == "__main__":
    unittest.main()
