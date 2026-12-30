"""Cost controls use synthetic adapters/transports; no keys or paid APIs are used."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import config
import main
import summarize
import summary_budget
from summary_budget_fixture import SyntheticAdmission


class SummaryBudgetTests(unittest.TestCase):
    def setUp(self):
        self.provider = Mock(return_value="synthetic-result")
        self.client = SimpleNamespace(models=SimpleNamespace(generate_content=self.provider))
        self.config = SimpleNamespace(system_instruction="Synthetic instruction", max_output_tokens=32)

    def call(self):
        return summary_budget.generate(self.client, model="synthetic-model", contents="Synthetic text", config=self.config)

    def test_default_pause_precedes_sdk_initialization(self):
        with patch.dict(sys.modules, {"google": None, "google.genai": None}), \
             patch.dict(os.environ, {"GEMINI_BUDGET_APPROVED": "true", "GEMINI_PROJECT_FREE": "true"}, clear=True), \
             redirect_stderr(StringIO()), self.assertRaises(summary_budget.SummaryPaused):
            summarize.write_script("Fixture", "Author", "Title", "Synthetic article")
        self.provider.assert_not_called()

    def test_missing_stale_or_incomplete_evidence_never_calls_provider(self):
        invalid = [{flag: False} for flag in ("api_key_project_verified", "price_verified",
                   "all_billable_units_bounded", "coverage_complete", "pending_and_ambiguous_included")]
        invalid += [{"project_id": ""}, {"price_revision": ""}, {"model": "other"},
                    {"currency": "EUR"}, {"period": "2000-01"}, {"accounted_microusd": None},
                    {"accounted_microusd": True}, {"max_charge_microusd": 0},
                    {"observed_at": "invalid"},
                    {"observed_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()},
                    {"observed_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}]
        for change in invalid:
            admission = SyntheticAdmission(overrides=change)
            with self.subTest(change=change), summary_budget.use(admission), self.assertRaises(summary_budget.SummaryPaused):
                self.call()
            self.assertEqual(admission.reservations, [])
        self.provider.assert_not_called()

    def test_exact_four_dollar_boundary_and_stricter_current_balance(self):
        admission = SyntheticAdmission(current=3_999_000, charge=1000)
        with summary_budget.use(admission):
            self.assertEqual(self.call(), "synthetic-result")
            with self.assertRaises(summary_budget.SummaryPaused):
                self.call()
        self.assertEqual(admission.current, 4_000_000)
        self.assertEqual(self.provider.call_count, 1)
        self.assertEqual(admission.reservations[0]["cutoff_microusd"], 4_000_000)

    def test_concurrent_requests_cannot_spend_the_same_remaining_allowance(self):
        admission = SyntheticAdmission(charge=100_000)
        def attempt(_):
            with summary_budget.use(admission):
                try:
                    self.call()
                    return True
                except summary_budget.SummaryPaused:
                    return False
        with ThreadPoolExecutor(12) as executor:
            self.assertEqual(sum(executor.map(attempt, range(80))), 40)
        self.assertEqual(admission.current, 4_000_000)
        self.assertEqual(self.provider.call_count, 40)
        self.assertEqual(len({r["identity"] for r in admission.reservations}), 40)

    def test_uncertain_reservation_or_provider_failure_does_not_refund(self):
        admission = SyntheticAdmission()
        reserve = admission.reserve
        def lost_receipt(**request):
            reserve(**request)
            raise TimeoutError("untrusted private provider detail")
        with summary_budget.use(admission), patch.object(admission, "reserve", side_effect=lost_receipt), \
             self.assertRaises(summary_budget.SummaryPaused) as caught:
            self.call()
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(admission.current, 1000)
        self.provider.assert_not_called()
        self.provider.side_effect = TimeoutError("synthetic provider timeout")
        with summary_budget.use(admission), self.assertRaises(TimeoutError):
            self.call()
        self.assertEqual(admission.current, 2000)

    def test_unverified_free_tier_and_invalid_receipt_fail_closed(self):
        admission = SyntheticAdmission(charge=0, overrides={"zero_cost_verified": True})
        with summary_budget.use(admission):
            self.call()
        self.assertEqual(self.provider.call_count, 1)
        for receipt in ({"admitted": True}, {"admitted": True, "durable": False, "atomic": True}):
            with summary_budget.use(SyntheticAdmission()), patch.object(SyntheticAdmission, "reserve", return_value=receipt), \
                 self.assertRaises(summary_budget.SummaryPaused):
                self.call()
        self.assertEqual(self.provider.call_count, 1)

    def test_unpriced_summary_is_deferred_while_cached_and_full_content_continue(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                "SITE_DIR": folder + "/site", "STATE_DIR": folder + "/state"}, clear=True), \
             redirect_stdout(StringIO()), redirect_stderr(StringIO()) as logs:
            settings = config.Settings.from_env()
            now = datetime.now(timezone.utc).isoformat()
            first = {"base": "https://fixture.example", "name": "Fixture", "mode": "full"}
            second = {"base": "https://other.example", "name": "Other", "mode": "full"}
            old = {"id": "old", "title": "Old fixture", "slug": "old", "post_date": now, "audience": "everyone", "wordcount": 2000}
            new = {**old, "id": "new", "slug": "new", "title": "New fixture"}
            posts = {first["base"]: [old], second["base"]: [new]}
            source = SimpleNamespace(recent_posts=lambda pub: posts[pub["base"]],
                post_text=lambda pub, post: (post, "A short original synthetic article for the fixture."))
            def full(script, path, maximum, intro):
                path.write_bytes(b"synthetic-audio")
                return [path]
            with patch("tts.synthesize_full", side_effect=full) as full_speech, \
                 patch("tts.synthesize") as summary_speech, patch("tts.duration", return_value=10):
                self.assertEqual(main.run(settings, [first], source), 0)
                original = {p.name: p.read_bytes() for p in (settings.site / "episodes").glob("*.mp3")}
                posts[first["base"]].append(new)
                self.assertEqual(main.run(settings, [{**first, "mode": "summary"}, second], source), 0)
                self.assertEqual(full_speech.call_count, 2)
                summary_speech.assert_not_called()
            state = json.loads((settings.state_dir / "state.json").read_text())
            self.assertEqual(len(state["retry"]), 1)
            self.assertEqual(len(state["episodes"]), 2)
            for name, data in original.items():
                self.assertEqual((settings.site / "episodes" / name).read_bytes(), data)
            self.assertIn("Optional summary cost admission is paused", logs.getvalue())
            self.assertNotIn("synthetic article", logs.getvalue())

    def test_configuration_check_does_not_require_a_key_for_paused_summaries(self):
        with patch.dict(os.environ, {"PUBLICATIONS": "https://example.com Example"}, clear=True), \
             patch.object(sys, "argv", ["main", "--check"]), \
             patch("main.shutil.which", return_value="/fixture/ffmpeg"), redirect_stdout(StringIO()) as output:
            self.assertEqual(main.main(), 0)
        self.assertIn("Optional summaries are paused", output.getvalue())


if __name__ == "__main__":
    unittest.main()
