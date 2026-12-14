"""Scheduled TTS failures retain actionable, private-content-free causes."""
import base64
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

from aiohttp import ClientResponseError, ServerDisconnectedError, ServerTimeoutError, WebSocketError
from edge_tts import exceptions as edge

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import config
import main
import monitoring
import tts

PRIVATE = 'PRIVATE https://speech.invalid/signed?token=SECRET ::error::injected'


class SpeechDiagnosticsTests(unittest.TestCase):
    def test_scheduled_failure_correlates_attempts_and_keeps_retry(self):
        for error, reason, status, end in (
                (ClientResponseError(None, (), status=429, message=PRIVATE), 'rate_limited', ' http_status=429', 'http_error'),
                (ClientResponseError(None, (), status=503, message=PRIVATE), 'service_unavailable', ' http_status=503', 'http_error'),
                (ServerTimeoutError(PRIVATE), 'timeout', '', 'timeout'),
                (ServerDisconnectedError(PRIVATE), 'connection_error', '', 'stream_error'),
                (edge.NoAudioReceived(PRIVATE), 'no_audio', '', 'provider_no_audio'),
                (edge.UnexpectedResponse(PRIVATE), 'invalid_provider_response', '', 'stream_error'),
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
                diagnostic = (f'reason={reason} step=stream speech_id={ids[0]} attempt=3{status}'
                              f' stream_end={end} audio_bytes=0')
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
                                           attempt=PRIVATE, http_status=PRIVATE, episode_id=PRIVATE, passage_id=PRIVATE,
                                           stream_end=PRIVATE, audio_bytes=PRIVATE, ws_close_code=PRIVATE)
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

    def test_public_retries_have_stable_keyed_ids_without_changing_queue(self):
        key = base64.urlsafe_b64encode(b'k' * 32).decode()
        pub = {'name': 'Fictional', 'base': 'https://fictional.invalid/private-feed', 'mode': 'summary'}
        post = {'id': 'concealed-input', 'title': PRIVATE, 'wordcount': 2000, 'audience': 'everyone',
                'post_date': datetime.now(timezone.utc).isoformat(), 'canonical_url': 'https://fictional.invalid/post'}
        text = PRIVATE + ' A fictional passage.'
        source = types.SimpleNamespace(recent_posts=lambda _: [post], post_text=lambda *_: (post, text))

        async def stream():
            if False:
                yield None
            raise edge.NoAudioReceived(PRIVATE)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {'SITE_DIR': str(root / 'site'), 'STATE_DIR': str(root / 'state'),
                   'PUBLISH_TO_PAGES': 'true', 'STATE_ENCRYPTION_KEY': key}
            runs = []
            with patch.dict(os.environ, env, clear=True), patch('main.refresh_descriptions'), \
                    patch('summarize.write_script', return_value=text), patch('tts.time.sleep'), \
                    patch('edge_tts.Communicate', return_value=types.SimpleNamespace(stream=stream)) as provider:
                for _ in range(2):
                    with contextlib.redirect_stdout(io.StringIO()) as out, \
                            contextlib.redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(main.run(config.Settings.from_env(), [pub], source), 0)
                    result = out.getvalue() + err.getvalue()
                    for private in (PRIVATE, 'fictional.invalid', 'concealed-input', key, main.post_key(pub, post)):
                        self.assertNotIn(private, result)
                    self.assertEqual(len(json.loads((root / 'state/state.json').read_text())['retry']), 1)
                    self.assertFalse(list((root / 'site/episodes').glob('*.mp3')))
                    self.assertEqual(tts.diagnostic_ids(text), (None, None))
                    runs.append(result)
                self.assertEqual(provider.call_count, 6)

        def ids(run, name):
            found = re.findall(rf'{name}=([0-9a-f]{{32}})', run)
            self.assertEqual(len(found), 4)  # three retries plus the terminal queued error
            self.assertEqual(len(set(found)), 1)
            return found[0]

        for name in ('episode_id', 'passage_id'):
            self.assertEqual(ids(runs[0], name), ids(runs[1], name))
        self.assertNotEqual(ids(runs[0], 'speech_id'), ids(runs[1], 'speech_id'))

    def test_passage_fingerprint_limited_to_episode_and_key(self):
        key_a = base64.urlsafe_b64encode(b'a' * 32).decode()
        key_b = base64.urlsafe_b64encode(b'b' * 32).decode()
        env = {'PUBLISH_TO_PAGES': 'true', 'STATE_ENCRYPTION_KEY': key_a}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(tts.diagnostic_ids('sensitive'), (None, None))
            with tts.episode_logging('episode-one'):
                e1, p1 = tts.diagnostic_ids('sensitive')
                e1again, p_changed = tts.diagnostic_ids('different text')
                self.assertEqual(e1, e1again)
                self.assertNotEqual(p1, p_changed)
                with tts.episode_logging('episode-two'):
                    self.assertNotEqual(tts.diagnostic_ids('sensitive')[0], e1)
                    self.assertNotEqual(tts.diagnostic_ids('sensitive')[1], p1)
                self.assertEqual(tts.diagnostic_ids('sensitive'), (e1, p1))
            self.assertEqual(tts.diagnostic_ids('sensitive'), (None, None))
        with patch.dict(os.environ, {**env, 'STATE_ENCRYPTION_KEY': key_b}, clear=True), \
                tts.episode_logging('episode-one'):
            self.assertNotEqual(tts.diagnostic_ids('sensitive')[0], e1)
            self.assertNotEqual(tts.diagnostic_ids('sensitive')[1], p1)

    def test_typed_websocket_close_reports_partial_bytes_without_raw_error(self):
        async def stream():
            yield {'type': 'audio', 'data': b'chunk!'}
            raise WebSocketError(1006, PRIVATE)

        with tempfile.TemporaryDirectory() as root, patch('tts.time.sleep'), \
                patch('edge_tts.Communicate', return_value=types.SimpleNamespace(stream=stream)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(tts.speak('fictional passage', Path(root) / 'clip.mp3', attempts=1))
        self.assertIn('reason=websocket_error step=stream', out.getvalue())
        self.assertIn('stream_end=websocket_error audio_bytes=6 ws_close_code=1006', out.getvalue())
        self.assertNotIn(PRIVATE, out.getvalue())

    def test_normal_stream_return_zero_bytes_is_not_a_provider_exception(self):
        async def stream():
            yield {'type': 'SentenceBoundary', 'text': 'test', 'offset': 0, 'duration': 100}

        with tempfile.TemporaryDirectory() as root, patch('tts.time.sleep'), \
                patch('edge_tts.Communicate', return_value=types.SimpleNamespace(stream=stream)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(tts.speak('test', Path(root) / 'clip.mp3', attempts=1))
        self.assertIn('reason=no_audio step=validate_clip', out.getvalue())
        self.assertIn('stream_end=returned audio_bytes=0', out.getvalue())

    def test_injected_stream_fields_are_omitted_individually(self):
        failure = monitoring.SpeechFailure('stream', 'websocket_error', stream_end='websocket_error',
                                           audio_bytes=-3, ws_close_code=99999,
                                           episode_id=PRIVATE, passage_id='1234')
        self.assertEqual(failure.fields(),
                         'reason=websocket_error step=stream stream_end=websocket_error')
