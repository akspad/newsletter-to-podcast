"""Private-content-free generation diagnostics and workflow health counts."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
import json
import os
from pathlib import Path
import subprocess
import re
import sys
import time
import uuid


EPISODE_STAGES = frozenset({'unknown', 'extract', 'prepare', 'summary', 'speech', 'audio_metadata'})
EXTRACTION_STEPS = frozenset({'load_article', 'validate_destination', 'download_article',
    'decode_response', 'validate_response', 'convert_html', 'validate_text'})
EXTRACTION_SOURCES = frozenset({'unknown', 'feed', 'page', 'substack'})
EXTRACTION_REASONS = frozenset({'empty_article_text', 'invalid_article_text',
    'invalid_post_response', 'missing_article_body', 'invalid_article_body'})
_episode_diagnostic = ContextVar('episode_diagnostic', default=None)


class ExtractionError(ValueError):
    """A known validation failure, without storing any source content."""
    def __init__(self, reason):
        super().__init__('Article extraction failed')
        self.reason = reason if type(reason) is str and reason in EXTRACTION_REASONS else 'invalid_value'


class IncompleteNarrationError(RuntimeError):
    """A speech stream or assembled file omitted expected narration."""


SPEECH_STEPS = frozenset({'configure', 'stream', 'validate_clip', 'split_passage',
    'join_audio', 'probe_clip', 'decode_clip', 'pack_parts'})
SPEECH_REASONS = frozenset({'timeout', 'connection_error', 'dns_error', 'tls_error',
    'no_audio', 'invalid_provider_response', 'websocket_error', 'clock_skew_error',
    'rate_limited', 'authentication_failed', 'permission_denied', 'service_unavailable',
    'request_rejected', 'configuration_error', 'incomplete_narration',
    'missing_file', 'io_error', 'subprocess_error', 'invalid_value', 'runtime_error',
    'unexpected_error', 'unsplittable_passage', 'duration_limit', 'attempts_exhausted'})


class SpeechFailure(RuntimeError):
    """Speech failure carrying only allowlisted diagnostic metadata."""
    def __init__(self, step, reason, *, identity=None, attempt=0, http_status=None,
                 episode_id=None, passage_id=None, stream_end=None, audio_bytes=None, ws_close_code=None):
        super().__init__('Could not fit the spoken introduction or narration within the part duration'
                         if step == 'pack_parts' else 'TTS could not voice a passage; episode will be retried')
        self.step = step
        self.reason = reason
        self.identity = identity
        self.attempt = attempt
        self.http_status = http_status
        self.episode_id = episode_id
        self.passage_id = passage_id
        self.stream_end = stream_end
        self.audio_bytes = audio_bytes
        self.ws_close_code = ws_close_code

    def fields(self):
        step = self.step if type(self.step) is str and self.step in SPEECH_STEPS else 'stream'
        reason = (self.reason if type(self.reason) is str and self.reason in SPEECH_REASONS
                  else 'unexpected_error')
        identity = (f' speech_id={self.identity}' if type(self.identity) is str
                    and re.fullmatch(r'[0-9a-f]{32}', self.identity) else '')
        attempt = f' attempt={self.attempt}' if type(self.attempt) is int and 1 <= self.attempt <= 3 else ''
        status = (f' http_status={self.http_status}' if type(self.http_status) is int
                  and 100 <= self.http_status <= 599 else '')
        ids = ''.join(f' {name}={value}' for name, value in
                      (('episode_id', self.episode_id), ('passage_id', self.passage_id))
                      if type(value) is str and re.fullmatch(r'[0-9a-f]{32}', value))
        end = (f' stream_end={self.stream_end}' if type(self.stream_end) is str and self.stream_end in
               {'returned', 'provider_no_audio', 'timeout', 'http_error', 'websocket_error', 'stream_error'}
               else '')
        size = (f' audio_bytes={self.audio_bytes}' if type(self.audio_bytes) is int
                and 0 <= self.audio_bytes <= 2**31 - 1 and end else '')
        close = (f' ws_close_code={self.ws_close_code}' if type(self.ws_close_code) is int
                 and 1000 <= self.ws_close_code <= 4999 and end else '')
        return f'reason={reason} step={step}{identity}{attempt}{status}{ids}{end}{size}{close}'


def failure_reason(error):
    """Return only fixed codes, never provider messages or exception class names."""
    categories = ((TimeoutError, 'timeout'), (subprocess.TimeoutExpired, 'timeout'),
                  (ConnectionError, 'connection_error'), (FileNotFoundError, 'missing_file'),
                  (PermissionError, 'permission_denied'), (OSError, 'io_error'),
                  (subprocess.SubprocessError, 'subprocess_error'), (ValueError, 'invalid_value'),
                  (IncompleteNarrationError, 'incomplete_narration'), (RuntimeError, 'runtime_error'))
    return next((code for kind, code in categories if isinstance(error, kind)), 'unexpected_error')


def source_failure_fields(error):
    """Expose only validated transport labels, never source URLs or response text."""
    from substack import SourceDownloadError

    if not isinstance(error, SourceDownloadError):
        return f'reason={failure_reason(error)}'
    fields = ['reason=source_download_error']
    status = error.status_code
    if type(status) is int and 100 <= status <= 599:
        fields.append(f'http_status={status}')
    diagnostic = error.diagnostics
    # Revalidate at the output boundary rather than trusting mutable attributes.
    pattern = (r'server=(?:vercel|cloudflare|cloudfront|fastly|nginx|other|unknown) '
               r'protection=(?:none|vercel_challenge|cloudflare_challenge) '
               r'retry_after=(?:[0-9]{1,6}|present|none)')
    if type(diagnostic) is str and re.fullmatch(pattern, diagnostic):
        fields.append(diagnostic)
    return ' '.join(fields)


SUMMARY_REASONS = frozenset({'none', 'authentication_failed', 'permission_denied', 'model_unavailable',
    'request_rejected', 'rate_limited', 'service_unavailable', 'provider_error', 'response_blocked',
    'truncated_response', 'empty_response', 'fidelity_rejected', 'fidelity_unavailable', 'numeric_unit_rejected', 'timeout', 'connection_error', 'missing_file', 'io_error',
    'subprocess_error', 'invalid_value', 'runtime_error', 'unexpected_error', 'budget_exceeded'})


@dataclass
class SummaryDiagnostic:
    identity: str = field(default_factory=lambda: uuid.uuid4().hex)
    reason: str = 'none'
    model_slot: int = 0
    attempt: int = 0
    http_status: int | None = None

    def fields(self):
        reason = self.reason if type(self.reason) is str and self.reason in SUMMARY_REASONS else 'unexpected_error'
        identity = self.identity if type(self.identity) is str and re.fullmatch(r'[0-9a-f]{32}', self.identity) else 'unknown'
        slot = self.model_slot if type(self.model_slot) is int and 0 <= self.model_slot <= 2 else 0
        attempt = self.attempt if type(self.attempt) is int and 0 <= self.attempt <= 3 else 0
        status = f' http_status={self.http_status}' if type(self.http_status) is int and 100 <= self.http_status <= 599 else ''
        return f'reason={reason} summary_id={identity} model_slot={slot} attempt={attempt}{status}'

    def log(self, event):
        event = event if type(event) is str and event in {'attempt', 'retry', 'exhausted', 'completed', 'failed', 'review'} else 'failed'
        print(f'summary_request event={event} {self.fields()}', file=sys.stderr, flush=True)


def summary_diagnostic():
    diagnostic = SummaryDiagnostic()
    if episode := _episode_diagnostic.get():
        episode.summary = diagnostic
    return diagnostic


@dataclass
class EpisodeDiagnostic:
    stage: str = 'unknown'
    summary: SummaryDiagnostic | None = None
    extraction_step: str = 'load_article'
    extraction_source: str = 'unknown'
    stage_started: float | None = None

    def end_stage(self):
        if self.stage_started is not None:
            stage = self.stage if type(self.stage) is str and self.stage in EPISODE_STAGES else 'unknown'
            print(f'episode_stage event=end stage={stage} elapsed_seconds={time.monotonic() - self.stage_started:.1f}',
                  flush=True)
            self.stage_started = None

    def fields(self, error):
        stage = self.stage if type(self.stage) is str and self.stage in EPISODE_STAGES else 'unknown'
        if stage == 'summary' and type(self.summary) is SummaryDiagnostic:
            return f'stage={stage} {self.summary.fields()}'
        if stage == 'speech' and type(error) is SpeechFailure:
            return f'stage=speech {error.fields()}'
        if stage == 'extract':
            step = (self.extraction_step if type(self.extraction_step) is str and
                    self.extraction_step in EXTRACTION_STEPS else 'load_article')
            source = (self.extraction_source if type(self.extraction_source) is str and
                      self.extraction_source in EXTRACTION_SOURCES else 'unknown')
            # Reuse the validated HTTP/challenge fields; never inspect messages or causes.
            reason = source_failure_fields(error)
            if isinstance(error, ExtractionError):
                code = error.reason if type(error.reason) is str and error.reason in EXTRACTION_REASONS else 'invalid_value'
                reason = f'reason={code}'
            elif step == 'decode_response' and isinstance(error, json.JSONDecodeError):
                reason = 'reason=invalid_json_response'
            return f'stage=extract {reason} step={step} source_kind={source}'
        return f'stage={stage} reason={failure_reason(error)}'


@contextmanager
def episode_attempt():
    """Scope stage tracking to one attempt; preserve the original exception and retry policy."""
    diagnostic = EpisodeDiagnostic()
    token = _episode_diagnostic.set(diagnostic)
    try:
        yield diagnostic
    finally:
        diagnostic.end_stage()
        _episode_diagnostic.reset(token)


def set_episode_stage(stage):
    diagnostic = _episode_diagnostic.get()
    if diagnostic is not None:
        diagnostic.end_stage()
        diagnostic.stage = stage if type(stage) is str and stage in EPISODE_STAGES else 'unknown'
        diagnostic.stage_started = time.monotonic()
        print(f'episode_stage event=start stage={diagnostic.stage}', flush=True)


def set_extraction_step(step, *, source_kind=None):
    """Instrument extraction only; discovery and description refreshes have no episode context."""
    diagnostic = _episode_diagnostic.get()
    if diagnostic is not None and diagnostic.stage == 'extract':
        diagnostic.extraction_step = step if type(step) is str and step in EXTRACTION_STEPS else 'load_article'
        if source_kind is not None:
            diagnostic.extraction_source = (source_kind if type(source_kind) is str and
                                            source_kind in EXTRACTION_SOURCES else 'unknown')


@dataclass
class GenerationReport:
    attempted_articles: int = 0
    created_articles: int = 0
    created_audio_files: int = 0
    failed_articles: int = 0
    deferred_articles: int = 0
    skipped_articles: int = 0
    queued_articles: int = 0
    deadline_reached: int = 0

    def emit(self):
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        if any(type(value) is not int or value < 0 for value in values.values()):
            raise ValueError("Generation report counts must be nonnegative integers")
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with Path(output).open("a", encoding="utf-8") as target:
                target.write("".join(f"{name}={value}\n" for name, value in values.items()))
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with Path(summary).open("a", encoding="utf-8") as target:
                target.write("## Episode generation\n\n| Result | Articles/files |\n| --- | --- |\n")
                for name, value in values.items():
                    target.write(f"| {name.replace('_', ' ').capitalize()} | {value} |\n")
                if self.deadline_reached:
                    target.write("\nGeneration reached its deadline; completed output is saved and unfinished work is deferred.\n")
                if self.failed_articles:
                    target.write("\nUnrecovered generation errors will fail the final health check after output is saved/published.\n")
