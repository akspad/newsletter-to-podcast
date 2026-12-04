"""Scheduled TTS failures retain actionable, private-content-free causes."""
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from aiohttp import ClientResponseError, ServerDisconnectedError, ServerTimeoutError
from edge_tts import exceptions as edge

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import config
import main
import monitoring
import tts

PRIVATE = 'PRIVATE https://speech.invalid/signed?token=SECRET ::error::injected'


class SpeechDiagnosticsTests(unittest.TestCase):
    def test_scheduled_failure_correlates_attempts_and_keeps_retry(self):
        for error, reason, status in (
                (ClientResponseError(None, (), status=429, message=PRIVATE), 'rate_limited', ' http_status=429'),
                (ClientResponseError(None, (), status=503, message=PRIVATE), 'service_unavailable', ' http_status=503'),
                (ServerTimeoutError(PRIVATE), 'timeout', ''),
                (ServerDisconnectedError(PRIVATE), 'connection_error', ''),
                (edge.NoAudioReceived(PRIVATE), 'no_audio', ''),
                (edge.UnexpectedResponse(PRIVATE), 'invalid_provider_response', ''),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pub = {'name': 'Example', 'base': 'https://example.com', 'mode': 'summary'}
                post = {'id': 'private-item', 'title': PRIVATE, 'wordcount': 2000, 'audience': 'everyone',
                        'post_date': datetime.now(timezone.utc).isoformat(),
                        'canonical_url': 'https://example.com/article'}
                text = 'A fictional short passage.'
                source = types.SimpleNamespace(recent_posts=lambda _: [post], post_text=lambda *_: (post, text))

                async def stream():
                    if False:
                        yield None
                    raise error

                with patch.dict(os.environ, {'SITE_DIR': str(root / 'site'), 'STATE_DIR': str(root / 'state')},
                                clear=True), patch('main.refresh_descriptions'), \
                        patch('summarize.write_script', return_value=text), patch('tts.time.sleep'), \
                        patch('edge_tts.Communicate', return_value=types.SimpleNamespace(stream=stream)) as provider, \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main.run(config.Settings.from_env(), [pub], source), 0)

                ids = re.findall(r'speech_id=([0-9a-f]{32})', out.getvalue())
                self.assertEqual(len(ids), 3)
                self.assertEqual(len(set(ids)), 1)
                diagnostic = f'reason={reason} step=stream speech_id={ids[0]} attempt=3{status}'
                self.assertIn(f'{diagnostic} outcome=exhausted', out.getvalue())
                self.assertIn(f'Episode failed (stage=speech {diagnostic}); queued for retry.', err.getvalue())
                for secret in ('PRIVATE', 'speech.invalid', 'SECRET', 'injected', 'private-item'):
                    self.assertNotIn(secret, out.getvalue() + err.getvalue())
                self.assertEqual(provider.call_count, 3)
                state = json.loads((root / 'state/state.json').read_text())
                self.assertEqual(len(state['retry']), 1)
                self.assertFalse(state['episodes'])
                self.assertFalse(list((root / 'site/episodes').glob('*.mp3')))

    def test_local_probe_and_decode_failures_emit_only_fixed_fields(self):
        for tool, step in (('ffprobe', 'probe_clip'), ('ffmpeg', 'decode_clip')):
            error = subprocess.CalledProcessError(1, [tool, PRIVATE], stderr=PRIVATE)
            self.assertEqual(tts.speech_failure(error, 'validate_clip').fields(),
                             f'reason=subprocess_error step={step}')

    def test_allowlist_is_revalidated_at_output(self):
        failure = monitoring.SpeechFailure(PRIVATE, [PRIVATE], identity=PRIVATE,
                                           attempt=PRIVATE, http_status=PRIVATE)
        self.assertEqual(monitoring.EpisodeDiagnostic(stage='speech').fields(failure),
                         'stage=speech reason=unexpected_error step=stream')

    def test_split_recovery_reports_terminal_child_not_parent(self):
        with tempfile.TemporaryDirectory() as root:
            failures = [edge.NoAudioReceived(PRIVATE)] * 3 + [TimeoutError(PRIVATE)] * 3
            # A failed parent is split; a failed child has its own ID and cause.
            async def fail_one():
                if False:
                    yield None
                raise failures.pop(0)
            text = ' '.join(['example'] * 30)
            with patch('tts.time.sleep'), patch('edge_tts.Communicate',
                    return_value=types.SimpleNamespace(stream=fail_one)), \
                    contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(monitoring.SpeechFailure) as raised:
                tts.speak_pieces(text, Path(root), 'clip')
            ids = re.findall(r'speech_id=([0-9a-f]{32})', out.getvalue())
            self.assertEqual(len(ids), 6)
            self.assertNotEqual(ids[0], ids[-1])
            self.assertEqual(raised.exception.identity, ids[-1])
            self.assertEqual(raised.exception.reason, 'timeout')
            self.assertNotIn(PRIVATE, out.getvalue())
