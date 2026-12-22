"""Regression cases for numbers and data tables in full narration."""
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import main
import tts
from substack import Substack, html_to_text


class NarrationTests(unittest.TestCase):
    def test_mixed_numbers_and_fraction_sum(self):
        text = "8 1/2, 5 2/3, 1 8/9. 1/2 + 1/3 + 1/9 = 17/18."
        expected = ("eight and one half, five and two thirds, one and eight ninths. "
                    "one half plus one third plus one ninth equals seventeen eighteenths.")
        self.assertEqual(tts.narration_text(text), expected)
        self.assertEqual(tts.narration_text(expected), expected)
        self.assertEqual(tts.narration_text("3⁄4 of 1/2"), "three quarters of one half")

    def test_dates_paths_and_unrelated_operators(self):
        text = ("1/2/2026, 2026/1/2, on 1/2, due 2/3, 1/2–2/3, 3/4, 2026. "
                "https://example.org/1/3/ 24/7 C++ a=b 1/0")
        self.assertEqual(tts.narration_text(text), text)
        with patch.dict(os.environ, TTS_VOICE="fr-FR-DeniseNeural"):
            self.assertEqual(tts.narration_text("1/2 + 1/3"), "1/2 + 1/3")

    def test_rankings_in_audio_only(self):
        body = ("<p>Before.</p><table><thead><tr><th>Rank</th><th>Sector</th>"
                "<th>Cost</th><th>Benefit</th></tr></thead><tbody>"
                "<tr><td>1</td><td>Urban rail</td><td>Very high</td><td>High</td></tr>"
                "<tr><td>2</td><td>Water</td><td>Medium</td><td>Very high</td></tr>"
                "</tbody></table><p>After.</p>")
        post = dict(id=42, title="Report", body_html=body, canonical_url="https://example.org/report")
        pub = dict(base="https://example.org", name="News", rss=True, mode="full")
        state = {"episodes": []}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SITE_DIR=tmp), \
                patch("tts.synthesize_full") as render, patch("tts.duration", return_value=5):
            audio = Path(tmp) / "test.mp3"
            audio.write_bytes(b"test")
            render.return_value = [audio]
            main.make_episode(Substack(""), pub, post, datetime.now(timezone.utc), state, main.Settings.from_env())
            self.assertEqual(render.call_args.args[0],
                             "Before.\nSector.\nNumber 1, Urban rail. Cost, Very high; Benefit, High.\n"
                             "Number 2, Water. Cost, Medium; Benefit, Very high.\nAfter.")
            self.assertEqual(state["episodes"][0]["description"], html_to_text(body))

    def test_paired_costs_and_ranges(self):
        body = ("<table><caption>Annual spending</caption><tr><th>Source</th><th>Cost</th></tr>"
                "<tr><th>Operations</th><td>$231–241 billion</td></tr>"
                "<tr><td>Other</td><td>$12 billion</td></tr></table>")
        self.assertEqual(tts.narration_text(html_to_text(body, for_speech=True)),
                         "Annual spending.\nCost by Source.\nOperations, 231 billion to 241 billion dollars.\n"
                         "Other, $12 billion.")

    def test_no_invented_columns_for_layout_or_irregular_tables(self):
        for table in ('<table role="presentation"><tr><th>A</th><th>B</th></tr><tr><td>X</td><td>Y</td></tr></table>',
                      '<table><tr><td>A</td><td>B</td></tr><tr><td>X</td><td>Y</td></tr></table>',
                      '<table><tr><th>A</th><th>B</th></tr><tr><td colspan="2">Both</td></tr></table>'):
            self.assertEqual(html_to_text(table, for_speech=True), html_to_text(table))
