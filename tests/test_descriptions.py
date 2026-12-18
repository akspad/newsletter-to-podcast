"""Description regressions using fictional sources and synthetic audio only."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import config
import feed
import main

PUB = {"base": "https://fictional.example/feed", "name": "Fictional Source", "mode": "full", "rss": True}
POST = {"id": 123, "title": "Fictional title", "canonical_url": "https://fictional.example/article",
        "audience": "everyone", "post_date": datetime.now(timezone.utc).isoformat()}
ARTICLE = "First paragraph with <literal tags> & punctuation.\nSecond paragraph: café."
SOURCE_LINK = '<p>Original article: <a href="https://fictional.example/article">https://fictional.example/article</a></p>'


class DescriptionTests(unittest.TestCase):
    def settings(self, root):
        with patch.dict(os.environ, {"SITE_DIR": str(root / "site"), "STATE_DIR": str(root / "state")}, clear=True):
            return config.Settings.from_env()

    def old_episode(self, **changes):
        key = main.post_key(PUB, POST)
        return {"guid": key, "source_key": key, "title": "Fictional title",
                "description": main.FULL_PLACEHOLDER, "link": POST["canonical_url"],
                "published": "2026-01-01T12:00:00+00:00", "file": "old.mp3", "bytes": 3,
                "duration": 12, **changes}

    def test_new_split_full_episodes_include_entire_article_and_escape_html(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            settings = self.settings(Path(tmp))
            (settings.site / "episodes").mkdir(parents=True)
            def narrate(script, path, maximum, title):
                self.assertEqual(maximum, 600)
                self.assertIn(ARTICLE, script)
                self.assertEqual(title, "Fictional Source. Fictional title. By Fictional Source.")
                self.assertEqual(script, ARTICLE)
                parts = [path.with_name(path.stem + f"-part-{i:03d}.mp3") for i in (1, 2)]
                for part in parts:
                    part.write_bytes(b"synthetic part")
                return parts
            state = {"episodes": []}
            source = types.SimpleNamespace(post_text=lambda pub, post: (post, ARTICLE))
            with patch("tts.synthesize_full", side_effect=narrate), \
                    patch("tts.duration", return_value=12), contextlib.redirect_stdout(io.StringIO()) as logs:
                main.make_episode(source, PUB, POST, datetime.now(timezone.utc), state, settings)
            items = ET.fromstring(feed.build(settings.site_url, state["episodes"])).findall("channel/item")
            self.assertEqual(len(items), 2)
            for item in items:
                self.assertEqual(item.findtext("description"), SOURCE_LINK + feed.html(ARTICLE))
                self.assertNotIn(main.FULL_PLACEHOLDER, item.findtext("description"))
            for value in (ARTICLE, PUB["name"], PUB["base"], POST["title"]):
                self.assertNotIn(value, logs.getvalue())

    def test_new_summary_description_uses_spoken_script_and_escapes_html(self):
        script = "Fictional Source. A concise summary with <literal tags> & café.\nA conclusion."
        for preview in (False, True):
            with self.subTest(preview=preview), tempfile.TemporaryDirectory() as tmp:
                settings = self.settings(Path(tmp))
                (settings.site / "episodes").mkdir(parents=True)
                source_post = {**POST, "audience": "only_paid" if preview else "everyone"}
                source = types.SimpleNamespace(post_text=lambda pub, post: (source_post, ARTICLE))
                state = {"episodes": []}

                def narrate(text, path, maximum):
                    self.assertEqual(text, script)
                    path.write_bytes(b"synthetic summary")

                with patch("summarize.write_script", return_value=script) as writer, \
                        patch("tts.synthesize", side_effect=narrate), patch("tts.duration", return_value=12), \
                        contextlib.redirect_stdout(io.StringIO()):
                    main.make_episode(source, {**PUB, "mode": "summary"}, POST,
                                      datetime.now(timezone.utc), state, settings)
                self.assertEqual(writer.call_args.args[-1], preview)
                expected = (main.RESTRICTED_NOTICE + "\n" if preview else "") + script
                self.assertEqual(state["episodes"][0]["description"], expected)
                rss = feed.build(settings.site_url, state["episodes"])
                item = ET.fromstring(rss).find("channel/item")
                self.assertEqual(item.findtext("description"), SOURCE_LINK + feed.html(expected))
                self.assertNotIn(ARTICLE, rss)

    def test_restricted_article_text_keeps_notice(self):
        self.assertEqual(main.episode_description(ARTICLE, True), main.RESTRICTED_NOTICE + "\n" + ARTICLE)

    def test_existing_notes_are_repaired_without_changing_audio_or_rss_identity(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            settings = self.settings(Path(tmp))
            (settings.site / "episodes").mkdir(parents=True)
            (settings.site / "episodes" / "old.mp3").write_bytes(b"old")
            settings.state_dir.mkdir()
            old = self.old_episode()
            state = {"episodes": [old], "seen": [old["guid"]], "retry": [], "last_run": None}
            (settings.state_dir / "state.json").write_text(json.dumps(state))
            (settings.site / "feed.xml").write_text(feed.build(settings.site_url, [old]))
            before = ET.parse(settings.site / "feed.xml").getroot().find("channel/item")
            # Completed articles are repaired even outside generation's lookback window.
            old_post = {**POST, "post_date": (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()}
            text = Mock(return_value=(POST, ARTICLE))
            source = types.SimpleNamespace(recent_posts=lambda pub: [old_post], post_text=text)
            with patch("tts.synthesize_full", side_effect=AssertionError("Existing audio must not regenerate")), \
                    contextlib.redirect_stdout(io.StringIO()) as logs:
                self.assertEqual(main.run(settings, [PUB], source), 0)
                self.assertEqual(main.run(settings, [PUB], source), 0)
            after = ET.parse(settings.site / "feed.xml").getroot().find("channel/item")
            self.assertEqual(after.findtext("description"), SOURCE_LINK + feed.html(ARTICLE))
            for tag in ("guid", "title", "pubDate", "link"):
                self.assertEqual(before.findtext(tag), after.findtext(tag))
            self.assertEqual(before.find("enclosure").attrib, after.find("enclosure").attrib)
            self.assertEqual((settings.site / "episodes" / "old.mp3").read_bytes(), b"old")
            self.assertEqual(text.call_count, 1)
            saved = json.loads((settings.state_dir / "state.json").read_text())
            self.assertEqual(saved["seen"], [old["guid"]])
            self.assertEqual(saved["retry"], [])
            page = (settings.site / "index.html").read_text()
            for value in (ARTICLE, PUB["base"], POST["title"]):
                self.assertNotIn(value, logs.getvalue())
                self.assertNotIn(value, page)

    def test_backfill_updates_all_parts_and_legacy_link_but_preserves_summary(self):
        key = main.post_key(PUB, POST)
        episodes = [self.old_episode(guid=key + "-part-001"), self.old_episode(guid=key + "-part-002"),
                    self.old_episode(guid="substack-123", source_key="substack-123"),
                    self.old_episode(guid="summary", description="Spoken summary of the text available from the source.")]
        text = Mock(return_value=(POST, ARTICLE))
        with contextlib.redirect_stdout(io.StringIO()):
            main.refresh_descriptions(types.SimpleNamespace(post_text=text), PUB, [POST], {"episodes": episodes})
        self.assertEqual(text.call_count, 1)
        for episode in episodes[:3]:
            self.assertEqual(episode["description"], ARTICLE)
        self.assertEqual(episodes[3]["description"], "Spoken summary of the text available from the source.")

    def test_failed_or_empty_refresh_preserves_old_notes_and_sanitizes_errors(self):
        private = "PRIVATE_SOURCE_URL COOKIE PRIVATE_ARTICLE"
        for response in (RuntimeError(private), (POST, " \n")):
            episode = self.old_episode(description_html=feed.html(main.FULL_PLACEHOLDER))
            original = dict(episode)
            text = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                main.refresh_descriptions(types.SimpleNamespace(post_text=text), PUB, [POST], {"episodes": [episode]})
            self.assertEqual(episode, original)
            self.assertIn("will retry", errors.getvalue())
            self.assertNotIn(private, errors.getvalue())

    def test_existing_article_notes_and_unmatched_posts_are_left_alone(self):
        episodes = [self.old_episode(description=ARTICLE),
                    self.old_episode(source_key="unmatched", link="https://fictional.example/older")]
        original = [dict(e) for e in episodes]
        text = Mock(side_effect=AssertionError("No text fetch expected"))
        main.refresh_descriptions(types.SimpleNamespace(post_text=text), PUB, [POST], {"episodes": episodes})
        self.assertEqual(episodes, original)
        text.assert_not_called()

    def test_existing_html_notes_gain_one_link_across_repeated_feed_reloads(self):
        notes = '<p>Existing <em>formatted</em> summary.</p>'
        episode = self.old_episode(description_html=notes)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed.xml"
            for _ in range(3):
                original = dict(episode)
                document = feed.build("https://fictional.example", [episode])
                self.assertEqual(episode, original)
                item = ET.fromstring(document).find("channel/item")
                self.assertEqual(item.findtext("description"), SOURCE_LINK + notes)
                path.write_text(document)
                episode = feed.read(path)[0]

    def test_explicit_correction_matches_id_and_source_and_preserves_audio_identity(self):
        original = self.old_episode(description_html="<p>Old summary</p>",
                                    rss_guid="https://fictional.example/id",
                                    enclosure_url="https://fictional.example/audio.mp3")
        key = (original["guid"], original["link"])
        similar = dict(original, guid="other-id", rss_guid="https://fictional.example/other")
        before = ET.fromstring(feed.build("https://fictional.example", [original])).find("channel/item")
        with patch.dict(feed.NOTES_CORRECTIONS, {key: "Correction: eligibility was not confirmed."}):
            after, untouched = ET.fromstring(feed.build("https://fictional.example", [original, similar])).findall("channel/item")
        self.assertIn("Correction: eligibility was not confirmed.", after.findtext("description"))
        self.assertNotIn("Old summary", after.findtext("description"))
        self.assertIn(SOURCE_LINK, after.findtext("description"))
        self.assertIn("Old summary", untouched.findtext("description"))
        for tag in ("guid", "title", "pubDate", "link"):
            self.assertEqual(before.findtext(tag), after.findtext(tag))
        self.assertEqual(before.find("enclosure").attrib, after.find("enclosure").attrib)
        self.assertEqual(original["description_html"], "<p>Old summary</p>")

    def test_source_link_escapes_html_and_skips_non_web_urls(self):
        link = 'https://fictional.example/article?a=1&b="<tag>"'
        for source_url in (link, "", "javascript:alert(1)", "//fictional.example/article", "https://["):
            with self.subTest(link=source_url):
                episode = self.old_episode(description=ARTICLE, link=source_url)
                notes = ET.fromstring(feed.build("https://fictional.example", [episode])).findtext("channel/item/description")
                if source_url == link:
                    markup = ET.fromstring("<notes>" + notes + "</notes>")
                    anchor = markup.find("p/a")
                    self.assertEqual(anchor.attrib, {"href": link})
                    self.assertEqual(anchor.text, link)
                    self.assertIsNone(markup.find(".//tag"))
                else:
                    self.assertEqual(notes, feed.html(ARTICLE))

    def test_recovered_placeholder_with_source_link_can_still_be_repaired(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed.xml"
            path.write_text(feed.build("https://fictional.example", [self.old_episode()]))
            episodes = feed.read(path)
        text = Mock(return_value=(POST, ARTICLE))
        with contextlib.redirect_stdout(io.StringIO()):
            main.refresh_descriptions(types.SimpleNamespace(post_text=text), PUB, [POST], {"episodes": episodes})
        text.assert_called_once()
        notes = ET.fromstring(feed.build("https://fictional.example", episodes)).findtext("channel/item/description")
        self.assertEqual(notes, SOURCE_LINK + feed.html(ARTICLE))


if __name__ == "__main__":
    unittest.main()
