"""news_fetch.py: feed parsing, filtering and the edition it writes."""

import contextlib
import gzip
import io
import json
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import _support as T

nf = T.fetcher


def rss_fixture():
    now = datetime.now(timezone.utc)
    text = (T.FIXTURES / "feed_rss.xml").read_text("utf-8")
    text = (text.replace("{RECENT}", format_datetime(now - timedelta(hours=2)))
                .replace("{OLD}", format_datetime(now - timedelta(days=30)))
                .replace("{FUTURE}", format_datetime(now + timedelta(days=2))))
    return text.encode("utf-8")


def atom_fixture():
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (T.FIXTURES / "feed_atom.xml").read_text("utf-8").replace("{RECENT}", recent).encode("utf-8")


class ParseFeed(unittest.TestCase):
    def test_rss_fields(self):
        items = nf.parse_feed(rss_fixture())
        self.assertEqual(len(items), 6)
        first = items[0]
        self.assertEqual(first["title"], "Recent story with a picture")
        self.assertEqual(first["author"], "A. Reporter")
        # widest image wins, the video is skipped
        self.assertEqual(first["image"], "https://img.example.com/large.jpg")
        # headline repeat and "Continue reading" boilerplate are removed
        self.assertEqual(first["summary"], "The council voted late on Monday to fund the new library.")

    def test_image_from_body_html(self):
        undated = nf.parse_feed(rss_fixture())[3]
        self.assertEqual(undated["image"], "https://img.example.com/inline.png")

    def test_atom_prefers_alternate_link(self):
        items = nf.parse_feed(atom_fixture())
        self.assertEqual(items[0]["link"], "https://blog.example.com/posts/1")
        self.assertEqual(items[0]["author"], "Sam Author")

    def test_youtube_thumbnail(self):
        video = nf.parse_feed(atom_fixture())[1]
        self.assertEqual(video["image"], "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg")


class FakeFeedResponse:
    def __init__(self, body):
        self.buf = io.BytesIO(body)

    def read(self, n=-1):
        return self.buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FetchLimits(unittest.TestCase):
    def fetch(self, body):
        with mock.patch.object(nf.urllib.request, "urlopen", return_value=FakeFeedResponse(body)):
            return nf.fetch("https://feed.example/rss")

    def test_normal_and_gzip(self):
        feed = rss_fixture()
        self.assertEqual(self.fetch(feed), feed)
        self.assertEqual(self.fetch(gzip.compress(feed)), feed)

    def test_too_large(self):
        with self.assertRaisesRegex(ValueError, "larger than"):
            self.fetch(b"<rss>" + b" " * nf.MAX_FEED_BYTES)

    def test_gzip_bomb(self):
        bomb = gzip.compress(b"<rss>" + b"\0" * (nf.MAX_FEED_BYTES * 3))
        self.assertLess(len(bomb), nf.MAX_FEED_BYTES)   # small on the wire
        with self.assertRaisesRegex(ValueError, "unpacked"):
            self.fetch(bomb)

    def test_bad_gzip(self):
        with self.assertRaisesRegex(ValueError, "bad gzip"):
            self.fetch(b"\x1f\x8b" + b"not really gzip")

    def test_pull_reports_it_as_a_feed_error(self):
        with mock.patch.object(nf, "fetch", side_effect=ValueError("feed is larger than 10 MB")):
            self.assertEqual(nf.pull("Wire", "u", 48)[2], "feed is larger than 10 MB")


class Pull(unittest.TestCase):
    def pull(self, data, max_age=48):
        with mock.patch.object(nf, "fetch", return_value=data):
            return nf.pull("Wire", "https://feed.example/rss", max_age)

    def test_filters(self):
        source, items, err = self.pull(rss_fixture())
        self.assertIsNone(err)
        titles = [i["title"] for i in items]
        # old, future-dated, untitled and javascript: items are all dropped
        self.assertEqual(titles, ["Recent story with a picture", "Undated story"])
        self.assertTrue(all(i["link"].startswith("https://") for i in items))
        self.assertTrue(all(i["source"] == "Wire" for i in items))
        self.assertEqual(items[1]["ts"], 0)

    def test_non_web_links_dropped(self):
        for link in ("javascript:alert(1)", "data:text/html,x", "JAVASCRIPT:x", "/relative/path"):
            feed = ("<rss><channel><item><title>t</title><link>%s</link></item>"
                    "</channel></rss>" % link).encode()
            self.assertEqual(self.pull(feed)[1], [], link)

    def test_error_is_reported_not_raised(self):
        with mock.patch.object(nf, "fetch", side_effect=ValueError("bad feed")):
            source, items, err = nf.pull("Wire", "u", 48)
        self.assertEqual((items, err), ([], "bad feed"))


class Links(unittest.TestCase):
    def test_dedupe_key_drops_tracking(self):
        same = ["https://n.example/a?id=7",
                "https://n.example/a/?id=7&utm_source=rss",
                "https://N.example/a?utm_medium=feed&id=7&UTM_campaign=x#comments"]
        self.assertEqual({nf.dedupe_key(u) for u in same}, {"https://n.example/a?id=7"})

    def test_dedupe_key_keeps_real_params(self):
        self.assertNotEqual(nf.dedupe_key("https://n.example/a?id=7"),
                            nf.dedupe_key("https://n.example/a?id=8"))

    def test_reader_ok(self):
        for link in ("https://www.bbc.co.uk/news/x", "https://notyoutube.com/x"):
            self.assertTrue(nf.reader_ok(link), link)
        for link in ("http://www.bbc.co.uk/news/x", "https://www.youtube.com/watch?v=x",
                     "https://m.youtube.com/watch?v=x", "https://youtu.be/x",
                     "https://old.reddit.com/r/x", "https://redd.it/x", "https://github.com/a/b",
                     "https://gist.github.com/a", "https://news.ycombinator.com/item?id=1", "", None):
            self.assertFalse(nf.reader_ok(link), link)

    def test_items_carry_reader_flag(self):
        feed = (b"<rss><channel>"
                b"<item><title>a</title><link>https://n.example/a</link></item>"
                b"<item><title>v</title><link>https://www.youtube.com/watch?v=x</link></item>"
                b"</channel></rss>")
        with mock.patch.object(nf, "fetch", return_value=feed):
            items = nf.pull("Wire", "u", 48)[1]
        self.assertEqual([i["reader"] for i in items], [True, False])


class Catalog(unittest.TestCase):
    def test_ids_unique_and_defaults_exist(self):
        countries = [c[0] for c in nf.COUNTRIES]
        sports = [sp[0] for sp in nf.SPORTS]
        self.assertEqual(len(set(countries)), len(countries))
        self.assertEqual(len(set(sports)), len(sports))
        self.assertLessEqual(set(nf.DEFAULT_COUNTRIES), set(countries))
        self.assertLessEqual(set(nf.DEFAULT_SPORTS), set(sports))
        # a country desk must not clash with a fixed desk
        fixed = {s[0] for s in nf.DEFAULT_SECTIONS} - set(nf.DEFAULT_COUNTRIES)
        self.assertFalse(fixed & set(countries))

    def test_sport_feeds_can_share_one_desk(self):
        feeds = [f for _, _, fs in nf.SPORTS for f in fs]
        self.assertEqual(len({f[0].lower() for f in feeds}), len(feeds), "names clash")
        self.assertEqual(len({f[1] for f in feeds}), len(feeds), "URLs repeat")

    def test_default_sport_desk_has_the_default_sports(self):
        desk = next(s for s in nf.DEFAULT_SECTIONS if s[0] == nf.SPORT_DESK[0])
        want = [f for spid, _, fs in nf.SPORTS if spid in nf.DEFAULT_SPORTS for f in fs]
        self.assertEqual(desk[3], want)

    def test_feeds_are_https(self):
        cat = nf.catalog_json()
        urls = [f["url"] for c in cat["countries"] + cat["sports"] for f in c["feeds"]]
        urls += [f[1] for s in nf.DEFAULT_SECTIONS for f in s[3]]
        self.assertTrue(all(u.startswith("https://") for u in urls))

    def test_settings_view_offers_catalog(self):
        view = T.server._settings_view()
        self.assertEqual([c["id"] for c in view["catalog"]["countries"]], [c[0] for c in nf.COUNTRIES])
        self.assertEqual(view["catalog"]["sport_desk"]["id"], "sport")


class StripHtml(unittest.TestCase):
    def test_standfirst_without_full_stop_gets_one(self):
        # The Guardian's feed: standfirst paragraph, no full stop, then the article
        s = nf.strip_html("<p>Regulator acts as hundreds are launched in less than a year</p>"
                          "<p>The days of “tropes” may be numbered.</p> <a href=\"x\">Continue reading...</a>")
        self.assertEqual(s, "Regulator acts as hundreds are launched in less than a year. "
                            "The days of “tropes” may be numbered. Continue reading...")

    def test_existing_punctuation_is_kept(self):
        self.assertEqual(nf.strip_html("<p>Done?</p><p>Yes.</p>"), "Done? Yes.")
        self.assertEqual(nf.strip_html("<p>He said “no.”</p><p>Next</p>"), "He said “no.” Next")

    def test_line_breaks_and_list_items_are_separated(self):
        self.assertEqual(nf.strip_html("One<br>Two"), "One. Two")
        self.assertEqual(nf.strip_html("<ul><li>One</li><li>Two</li></ul>"), "One. Two")

    def test_inline_tags_do_not_add_full_stops(self):
        self.assertEqual(nf.strip_html("A <b>bold</b> claim and <a href='x'>a link</a>"),
                         "A bold claim and a link")


class CleanSummary(unittest.TestCase):
    def test_too_short_is_dropped(self):
        self.assertEqual(nf.clean_summary("Short.", "Title"), "")

    def test_boilerplate_cut(self):
        s = nf.clean_summary("A useful first sentence about the story itself. Sign up for our newsletter",
                             "Title")
        self.assertEqual(s, "A useful first sentence about the story itself.")


class Main(unittest.TestCase):
    """End to end: settings.json feeds in, edition.json out."""

    def setUp(self):
        T.clear_news_dir()
        settings = {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": "https://ok.example/rss", "max_age_hours": 48},
                {"name": "Mearsheimer: Offensive Realism", "url": "https://broken.example/rss",
                 "max_age_hours": 48}]},
            {"id": "watch", "title": "Watch", "kind": "curated", "cap": 5, "feeds": [
                {"name": "Channel", "url": "https://yt.example/feed", "max_age_hours": 48}]},
        ]}
        (T.NEWS_DIR / "settings.json").write_text(json.dumps(settings), "utf-8")

    def run_main(self):
        feeds = {"https://ok.example/rss": rss_fixture(), "https://yt.example/feed": atom_fixture()}

        def fake_fetch(url, timeout=25):
            if url not in feeds:
                raise ValueError("HTTP Error 404: Not Found")
            return feeds[url]

        with mock.patch.object(nf, "fetch", side_effect=fake_fetch), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(nf.main(), 0)
        return json.loads((T.NEWS_DIR / "edition.json").read_text("utf-8"))

    def test_tracking_variants_deduped_across_sections(self):
        settings = json.loads((T.NEWS_DIR / "settings.json").read_text("utf-8"))
        settings["sections"].append({"id": "more", "title": "More", "kind": "news", "cap": 5, "feeds": [
            {"name": "Mirror", "url": "https://mirror.example/rss", "max_age_hours": 48}]})
        (T.NEWS_DIR / "settings.json").write_text(json.dumps(settings), "utf-8")
        mirror = (b"<rss><channel><item><title>Same story</title>"
                  b"<link>https://news.example.com/recent?utm_campaign=x&amp;utm_source=y</link>"
                  b"</item></channel></rss>")

        def fake_fetch(url, timeout=25):
            return {"https://ok.example/rss": rss_fixture(), "https://mirror.example/rss": mirror,
                    "https://yt.example/feed": atom_fixture()}[url]

        with mock.patch.object(nf, "fetch", side_effect=fake_fetch), \
                contextlib.redirect_stdout(io.StringIO()):
            nf.main()
        ed = json.loads((T.NEWS_DIR / "edition.json").read_text("utf-8"))
        # "More" only had the duplicate, so it is left out entirely
        self.assertEqual([s["id"] for s in ed["sections"]], ["world"])

    def test_edition_shape(self):
        ed = self.run_main()
        self.assertEqual([s["id"] for s in ed["sections"]], ["world"])
        self.assertEqual(len(ed["sections"][0]["items"]), 2)
        # curated desks are collected but kept out of the page sections
        self.assertEqual(ed["curated"]["title"], "Watch")
        self.assertEqual(len(ed["curated"]["items"]), 2)

    def test_feed_errors_are_structured(self):
        ed = self.run_main()
        self.assertEqual(ed["feed_errors"], [{
            "section": "world", "source": "Mearsheimer: Offensive Realism",
            "error": "HTTP Error 404: Not Found"}])
        # the settings page matches errors to feeds by "section/source"
        view = T.server._settings_view()
        self.assertEqual(view["feed_errors"],
                         {"world/Mearsheimer: Offensive Realism": "HTTP Error 404: Not Found"})

    def test_old_string_errors_still_read(self):
        T.write_edition({"errors": ["world/Wire: timed out"]})
        self.assertEqual(T.server._settings_view()["feed_errors"], {"world/Wire": "timed out"})

    def test_invalid_settings_fall_back_to_defaults(self):
        (T.NEWS_DIR / "settings.json").write_text('{"sections": [{"nope": 1}]}', "utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(nf.load_sections(), nf.DEFAULT_SECTIONS)


if __name__ == "__main__":
    unittest.main()


class DefaultNewsDir(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_install_uses_daily_marrow(self):
        self.assertEqual(nf.default_news_dir(self.home), self.home / ".daily-marrow")
        self.assertEqual(T.server.default_news_dir(self.home), self.home / ".daily-marrow")

    def _both(self):
        a, b = nf.default_news_dir(self.home), T.server.default_news_dir(self.home)
        self.assertEqual(a, b)
        return a

    def _put(self, folder, name="settings.json"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("{}", encoding="utf-8")

    def test_older_hermes_folder_is_kept(self):
        self._put(self.home / ".hermes" / "news")
        self.assertEqual(self._both(), self.home / ".hermes" / "news")

    def test_older_folder_with_only_an_edition_is_kept(self):
        self._put(self.home / ".hermes" / "news", "edition.json")
        self.assertEqual(self._both(), self.home / ".hermes" / "news")

    def test_empty_new_folder_does_not_hide_older_data(self):
        self._put(self.home / ".hermes" / "news")
        (self.home / ".daily-marrow").mkdir()
        self.assertEqual(self._both(), self.home / ".hermes" / "news")

    def test_empty_older_folder_is_ignored(self):
        (self.home / ".hermes" / "news").mkdir(parents=True)
        self.assertEqual(self._both(), self.home / ".daily-marrow")

    def test_new_folder_wins_once_it_holds_data(self):
        self._put(self.home / ".hermes" / "news")
        self._put(self.home / ".daily-marrow")
        self.assertEqual(self._both(), self.home / ".daily-marrow")
