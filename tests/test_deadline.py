"""A deadline must defer unfinished work without losing completed episodes."""
import contextlib
import io
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import config
import deadline
import feed
import main
import storage
import test_monitoring

PUB = {"base": "https://private.example", "name": "PRIVATE SOURCE", "mode": "full"}


class DeadlineTests(unittest.TestCase):
    def fixture(self):
        now = datetime.now(timezone.utc).isoformat()
        return [dict(id=i, slug=str(i), title="PRIVATE TITLE", post_date=now, audience="everyone",
                     canonical_url=f"https://private.example/{i}") for i in range(1, 4)]

    def environment(self, root):
        return {
            "SITE_DIR": str(root / "site"), "STATE_DIR": str(root / "state"),
            "GITHUB_OUTPUT": str(root / "outputs"), "GITHUB_EVENT_NAME": "schedule",
            "EPISODE_MODE": "full", "PODCAST_DEADLINE_EPOCH": "1060",
        }

    def test_workflow_cutoff_reserves_time_from_first_step_and_logs_unbuffered(self):
        job = test_monitoring.workflow(Path(__file__).resolve().parents[1] /
                                       ".github/workflows/daily.yml")["jobs"]["build"]
        self.assertEqual(job["timeout-minutes"], 90)
        self.assertIn("PODCAST_DEADLINE_EPOCH", job["steps"][0]["run"])
        self.assertIn("+ 3600", job["steps"][0]["run"])
        generation = next(step for step in job["steps"] if step.get("id") == "generation")
        self.assertEqual(generation["run"], "python -u src/main.py")
        self.assertIn("deadline_reached", job["outputs"])

    def test_monotonic_cutoff_is_not_affected_by_wall_clock_changes(self):
        # Patch the wall clock only in the deadline module; the deadline is
        # translated once and the remaining budget uses a monotonic clock.
        with patch.dict(os.environ, {"PODCAST_DEADLINE_EPOCH": "1060"}, clear=True), \
                patch("deadline.time.time", return_value=1000) as wall, \
                patch("deadline.time.monotonic", return_value=10) as mono:
            with deadline.run_limit():
                self.assertEqual(deadline.remaining(), 60)
                wall.return_value = 3000
                mono.return_value = 69
                self.assertEqual(deadline.remaining(), 1)
                mono.return_value = 70
                with self.assertRaises(deadline.Expired):
                    deadline.check()
            self.assertIsNone(deadline.remaining())

    @unittest.skipUnless(hasattr(signal, "setitimer"), "POSIX runner")
    def test_real_timer_escapes_provider_retry_and_restores_handler(self):
        old_handler = signal.getsignal(signal.SIGALRM)
        with patch.dict(os.environ, {"PODCAST_DEADLINE_EPOCH": str(time.time() + 0.15)}, clear=True):
            with deadline.run_limit(), self.assertRaises(deadline.Expired):
                with deadline.guard():
                    try:
                        time.sleep(3)
                    except Exception:
                        self.fail("provider's broad retry handler swallowed deadline")
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))
        self.assertEqual(signal.getsignal(signal.SIGALRM), old_handler)

    def test_mid_article_expiration_keeps_completed_and_queues_remaining(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempts = []
            clock = [10.0]
            posts = self.fixture()
            source = types.SimpleNamespace(recent_posts=lambda _: posts,
                post_text=lambda _, post: (post, "An original article about an experiment."))
            def synthesize(text, path, limit, intro):
                attempts.append(path)
                path.write_bytes(b"fixture audio")
                if len(attempts) == 2:
                    part = path.with_name(path.stem + "-part-001.mp3")
                    part.write_bytes(b"incomplete")
                    clock[0] = 70
                    deadline.check()
                return [path]
            with patch.dict(os.environ, self.environment(root), clear=True), \
                    patch("deadline.time.time", return_value=1000), \
                    patch("deadline.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("tts.synthesize_full", side_effect=synthesize), \
                    patch("tts.duration", return_value=2), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                settings = config.Settings.from_env()
                self.assertEqual(main.run(settings, [PUB], source), 0)
                state = storage.load(settings)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(len(state["episodes"]), 1)
            self.assertEqual(len(feed.read(settings.site / "feed.xml")), 1)
            self.assertEqual([row["post"]["id"] for row in state["retry"]], [2, 3])
            self.assertEqual(list((settings.site / "episodes").glob("*.mp3")), [attempts[0]])
            self.assertNotIn("last_scheduled_run", state)
            self.assertIn("catchup_since", state)
            self.assertIn("deadline_reached=1", (root / "outputs").read_text())
            self.assertIn("deferred_articles=2", (root / "outputs").read_text())
            self.assertIn("failed_articles=0", (root / "outputs").read_text())
            self.assertIn("generation_finalize event=end", out.getvalue())
            self.assertIn("episode_stage event=start stage=speech", out.getvalue())
            self.assertNotIn("PRIVATE", err.getvalue())
            self.assertNotIn("PRIVATE", out.getvalue())
            self.assertNotIn("private.example", out.getvalue())
            counts = dict(line.split("=", 1) for line in (root / "outputs").read_text().splitlines())
            health = test_monitoring.GenerationMonitoringTests().health(root, counts)
            self.assertEqual(health.returncode, 0)
            self.assertIn("deadline", health.stdout)

            # Next invocation resumes saved posts before new work, without
            # republishing the first completed episode or retaining partial audio.
            later = {k: v for k, v in self.environment(root).items() if k not in
                     ("PODCAST_DEADLINE_EPOCH", "GITHUB_EVENT_NAME")}
            with patch.dict(os.environ, later, clear=True), \
                    patch("tts.synthesize_full", side_effect=synthesize), \
                    patch("tts.duration", return_value=2), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main.run(settings, [PUB], source), 0)
                recovered = storage.load(settings)
            self.assertEqual(len(attempts), 4)
            self.assertEqual(len(recovered["episodes"]), 3)
            self.assertEqual(len({row["guid"] for row in recovered["episodes"]}), 3)
            self.assertEqual(recovered["retry"], [])

    def test_deadline_during_source_scan_stops_later_sources_and_preserves_catchup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pub2 = {**PUB, "base": "https://private2.example"}
            pub3 = {**PUB, "base": "https://private3.example"}
            calls = []
            clock = [10.0]
            posts = self.fixture()
            def recent(pub):
                calls.append(pub)
                if pub == pub2:
                    clock[0] = 70
                    deadline.check()
                return posts
            source = types.SimpleNamespace(recent_posts=recent)
            with patch.dict(os.environ, self.environment(root), clear=True), \
                    patch("deadline.time.time", return_value=1000), \
                    patch("deadline.time.monotonic", side_effect=lambda: clock[0]), \
                    patch("main.make_episode") as generate, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                settings = config.Settings.from_env()
                self.assertEqual(main.run(settings, [PUB, pub2, pub3], source), 0)
                state = storage.load(settings)
            self.assertEqual(calls, [PUB, pub2])
            generate.assert_not_called()
            self.assertEqual([row["post"]["id"] for row in state["retry"]], [1, 2, 3])
            self.assertIn("catchup_since", state)
            self.assertNotIn("last_scheduled_run", state)
            self.assertIn("deadline_reached=1", (root / "outputs").read_text())

    def test_real_source_error_then_deadline_does_not_mask_total_outage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pub2 = {**PUB, "base": "https://private2.example"}
            clock = [10.0]
            def recent(pub):
                if pub == PUB:
                    raise RuntimeError("PRIVATE provider response")
                clock[0] = 70
                deadline.check()
            source = types.SimpleNamespace(recent_posts=recent)
            with patch.dict(os.environ, self.environment(root), clear=True), \
                    patch("deadline.time.time", return_value=1000), \
                    patch("deadline.time.monotonic", side_effect=lambda: clock[0]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                settings = config.Settings.from_env()
                settings.site.mkdir()
                feed.write(settings.site / "feed.xml", feed.build(settings.site_url, [], "Existing"))
                original = (settings.site / "feed.xml").read_bytes()
                self.assertEqual(main.run(settings, [PUB, pub2], source), 1)
                self.assertEqual((settings.site / "feed.xml").read_bytes(), original)

    def test_expired_before_any_source_does_not_publish_new_empty_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = types.SimpleNamespace(recent_posts=lambda _: self.fail("deadline already passed"))
            with patch.dict(os.environ, self.environment(root), clear=True), \
                    patch("deadline.time.time", return_value=1100), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                settings = config.Settings.from_env()
                self.assertEqual(main.run(settings, [PUB], source), 1)
                self.assertFalse((settings.site / "feed.xml").exists())


if __name__ == "__main__":
    unittest.main()
