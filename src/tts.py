from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import base64
import hmac
import math
import re
import security
import checkpoints
import asyncio
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from unicodedata import normalize

from narration import spoken_numbers
from monitoring import IncompleteNarrationError, SpeechFailure, failure_reason

# Microsoft Edge's free neural voices; list others with `edge-tts --list-voices`.
VOICE = os.environ.get("TTS_VOICE", "en-US-AndrewNeural")
RATE = os.environ.get("TTS_RATE", "+0%")
MAX_SECONDS = 5 * 60  # default only; callers pass the configured limit
CHUNK_CHARS = 3000  # small requests are less likely to be dropped by the free endpoint
# Older checkpoints were validated by duration alone.
VERIFIED_AUDIO_PREFIX = b"audio-v2:"


def speech_text(text: str) -> str:
    """Remove invisible source artifacts that make the voice split ordinary words."""
    # Delete rather than replace with spaces: these can appear inside a word.
    text = text.translate(dict.fromkeys(map(ord, "\u00ad\u200b\u2060\ufeff")))
    # Joiners next to ASCII are obfuscation in English sources. Keep joiners
    # inside other scripts (e.g. Persian and Indic), where they are meaningful.
    return re.sub(r"(?<=[\x00-\x7f])[\u200c\u200d]+|[\u200c\u200d]+(?=[\x00-\x7f])", "", text)


def english_voice():
    return (os.environ.get("TTS_VOICE") or VOICE).lower().startswith("en-")


def narration_text(text):
    text = speech_text(text)
    return spoken_numbers(text) if english_voice() else text


@dataclass
class AudioBudget:
    calls: int = 0
    bytes: int = 0
    seconds: float = 0


_audio_budget = ContextVar("article_audio_budget", default=None)


@contextmanager
def narration_budget():
    if _audio_budget.get() is not None:
        yield
        return
    token = _audio_budget.set(AudioBudget())
    try:
        yield
    finally:
        _audio_budget.reset(token)


def boundary_text(text):
    """Compare spoken text across changes in spacing, punctuation and casing."""
    return "".join(char for char in normalize("NFKC", text).casefold() if char.isalnum())


_diagnostic_episode_key = ContextVar("diagnostic_episode_key", default=None)


@contextmanager
def episode_logging(episode_key: str):
    # Public Actions already requires a site-specific high-entropy state key.
    # Derive a separate log domain; never use the public episode ID or a bare
    # content hash, and never give Preview inputs persistent log identifiers.
    key = None
    if os.environ.get("PUBLISH_TO_PAGES") == "true":
        from storage import validate_key
        secret = base64.urlsafe_b64decode(validate_key())
        log_key = hmac.digest(secret, b"newsletter-podcast/speech-diagnostics/v1", "sha256")
        key = hmac.digest(log_key, b"episode:" + episode_key.encode(), "sha256")
    token = _diagnostic_episode_key.set(key)
    try:
        yield
    finally:
        _diagnostic_episode_key.reset(token)


def diagnostic_ids(text):
    key = _diagnostic_episode_key.get()
    if key is None:
        return None, None
    episode = hmac.digest(key, b"episode-id", "sha256")[:16].hex()
    passage = hmac.digest(key, b"passage:" + text.encode(), "sha256")[:16].hex()
    return episode, passage


@dataclass
class StreamObservation:
    audio_bytes: int = 0
    returned: bool = False


async def save_audio(communication, path, text, *, observation=None):
    budget = _audio_budget.get()
    count = 0
    expected = boundary_text(text)
    covered = end_ticks = 0
    with path.open("wb") as output:
        async for item in communication.stream():
            if item["type"] == "SentenceBoundary":
                fragment = boundary_text(item["text"])
                offset, length = item["offset"], item["duration"]
                if (not expected.startswith(fragment, covered)
                        or type(offset) is not int or type(length) is not int or offset < 0 or length <= 0):
                    raise IncompleteNarrationError("Speech boundary does not match the requested passage")
                covered += len(fragment)
                end_ticks = max(end_ticks, offset + length)
                continue
            if item["type"] != "audio":
                continue
            data = item["data"]
            count += len(data)
            if observation is not None:
                observation.audio_bytes = count
            if budget is not None:
                budget.bytes += len(data)
            if count > security.MAX_AUDIO_BYTES or (budget and budget.bytes > security.MAX_AUDIO_BYTES):
                raise security.BudgetExceeded("Narration exceeds the temporary audio byte limit")
            output.write(data)
        if observation is not None:
            observation.returned = True
    if covered != len(expected) or not end_ticks:
        raise IncompleteNarrationError("The speech stream did not reach the end of the passage")
    return end_ticks / 10_000_000  # Edge metadata uses 100 ns ticks.


def chunks(text):
    out, cur = [], ""
    for para in text.split("\n"):
        para = para.strip()
        while para:
            if len(para) > CHUNK_CHARS:
                cut = para.rfind(". ", 0, CHUNK_CHARS) + 1
                cut = cut or para.rfind(" ", 0, CHUNK_CHARS)
                cut = cut if cut > 0 else CHUNK_CHARS
                piece, para = para[:cut].strip(), para[cut:].strip()
            else:
                piece, para = para, ""
            if cur and len(cur) + len(piece) + 1 > CHUNK_CHARS:
                out.append(cur)
                cur = ""
            cur = f"{cur}\n{piece}".strip()
    if cur:
        out.append(cur)
    return out


def duration(path, *, verify=False) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, check=True, timeout=15)
    seconds = float(r.stdout.strip())
    if verify:
        # A readable MP3 header can hide damaged frames later in the stream.
        # Check complete provider/cache clips before accepting or joining them.
        decoded = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                                  "-map", "0:a:0", "-af", "asetpts=N/SR/TB", "-progress", "pipe:1",
                                  "-nostats", "-f", "null", "-"], check=True, timeout=30,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        # Some decoder versions silently resynchronize after missing frames.
        # Reset timestamps to the decoded sample count so a gap cannot count as
        # speech. Allow encoder padding and conservative duration estimation.
        clocks = re.findall(r'^out_time_us=(\d+)$', decoded.stdout, re.M)
        rendered = int(clocks[-1]) / 1_000_000 if clocks else 0
        if rendered <= 0 or rendered + max(0.25, seconds * 0.02) < seconds:
            raise ValueError("Audio decoding omitted part of the stream")
    return seconds


# Pass the final allowlisted failure to the chunk splitter without changing the
# public boolean contract of speak(). Scope it to one call, not the episode.
_speech_result = ContextVar('speech_result', default=None)


def speech_failure(error, step, identity=None, attempt=0, *,
                   observation=None, episode_id=None, passage_id=None):
    from aiohttp import (ClientConnectionError, ClientConnectorCertificateError, ClientConnectorDNSError,
                         ClientResponseError, ClientSSLError, WebSocketError as TransportWebSocketError)
    try:
        from edge_tts.exceptions import (NoAudioReceived, SkewAdjustmentError,
                                         UnexpectedResponse, UnknownResponse, WebSocketError)
    except ImportError:
        # Keep the original error classifiable even if Edge's optional import fails.
        NoAudioReceived = SkewAdjustmentError = UnexpectedResponse = UnknownResponse = WebSocketError = ()

    status = None
    if type(error) is SpeechFailure:
        reason = error.reason
    elif isinstance(error, ClientResponseError):
        status = error.status
        reason = {401: 'authentication_failed', 403: 'permission_denied',
                  429: 'rate_limited'}.get(status if type(status) is int else None)
        if reason is None:
            reason = 'service_unavailable' if type(status) is int and 500 <= status <= 599 else 'request_rejected'
    elif isinstance(error, ClientConnectorDNSError):
        reason = 'dns_error'
    elif isinstance(error, (ClientConnectorCertificateError, ClientSSLError)):
        reason = 'tls_error'
    elif isinstance(error, ClientConnectionError) and not isinstance(error, TimeoutError):
        reason = 'connection_error'
    elif isinstance(error, NoAudioReceived):
        reason = 'no_audio'
    elif isinstance(error, UnknownResponse) or isinstance(error, UnexpectedResponse):
        reason = 'invalid_provider_response'
    elif isinstance(error, WebSocketError) or isinstance(error, TransportWebSocketError):
        reason = 'websocket_error'
    elif isinstance(error, SkewAdjustmentError):
        reason = 'clock_skew_error'
    elif step == 'configure' and isinstance(error, (ValueError, TypeError)):
        reason = 'configuration_error'
    else:
        reason = failure_reason(error)
    # Only classify known local tools, never render a command or its stderr.
    if step == 'validate_clip' and isinstance(error, subprocess.SubprocessError):
        command = getattr(error, 'cmd', None)
        if type(command) in (tuple, list) and command and type(command[0]) is str:
            step = {'ffprobe': 'probe_clip', 'ffmpeg': 'decode_clip'}.get(command[0], step)
    end = size = close = None
    if observation is not None:
        size = observation.audio_bytes
        # Report only what we saw; older Edge releases sometimes provide no
        # transport close code at all. Do not parse their exception messages.
        if observation.returned:
            end = 'returned'
        elif isinstance(error, NoAudioReceived):
            end = 'provider_no_audio'
        elif reason == 'timeout':
            end = 'timeout'
        elif status is not None:
            end = 'http_error'
        elif reason == 'websocket_error':
            end = 'websocket_error'
            if isinstance(error, TransportWebSocketError):
                close = error.code
        else:
            end = 'stream_error'
    return SpeechFailure(step, reason, identity=identity, attempt=attempt, http_status=status,
                         episode_id=episode_id, passage_id=passage_id,
                         stream_end=end, audio_bytes=size, ws_close_code=close)


def speak(text: str, path: Path, attempts=3) -> bool:
    import edge_tts

    text = narration_text(text)
    if not text.strip():
        raise ValueError("Cannot narrate empty text")
    # The Edge endpoint is unofficial and sometimes returns no audio for a request, so retry with backoff.
    limit = min(attempts, 3)
    speech_id = uuid.uuid4().hex
    episode_id, passage_id = diagnostic_ids(text)
    for n in range(limit):
        security.charge("tts_calls", 1)
        budget = _audio_budget.get()
        if budget is not None:
            budget.calls += 1
            if budget.calls > 240:
                raise security.BudgetExceeded("Narration exceeds the TTS call limit")
        step = 'configure'
        observation = None
        try:
            # --env-file is loaded after imports, so read voice options at call time.
            voice = os.environ.get("TTS_VOICE") or VOICE
            rate = os.environ.get("TTS_RATE") or RATE
            communication = edge_tts.Communicate(text, voice, rate=rate, boundary="SentenceBoundary")
            step = 'stream'
            observation = StreamObservation()
            speech_end = asyncio.run(asyncio.wait_for(
                save_audio(communication, path, text, observation=observation), timeout=60))
            step = 'validate_clip'
            if path.stat().st_size > 0:
                seconds = duration(path, verify=True)
                speed = max(0.1, 1 + int(rate.rstrip("%")) / 100)
                minimum = len(text.split()) / (10 * speed)
                # Allow small timing differences from encoder padding while
                # requiring audio through the reported end of speech.
                if math.isfinite(seconds) and seconds > 0 and seconds >= minimum and seconds + 0.25 >= speech_end:
                    return True
            else:
                raise SpeechFailure(step, 'no_audio')
            raise IncompleteNarrationError("The audio ends before the reported speech")
        except security.BudgetExceeded:
            raise
        except Exception as error:
            diagnostic = speech_failure(error, step, speech_id, n + 1, observation=observation,
                                        episode_id=episode_id, passage_id=passage_id)
            if (result := _speech_result.get()) is not None:
                result[:] = [diagnostic]
            outcome = 'retry' if n + 1 < limit else 'exhausted'
            print(f"TTS retry {n + 1} {diagnostic.fields()} outcome={outcome}", flush=True)
        path.unlink(missing_ok=True)
        time.sleep(2 ** (n + 1))
    return False


def speak_pieces(text: str, tmp: Path, name: str) -> list[Path]:
    with narration_budget():
        return _speak_pieces(text, tmp, name)


def _speak_pieces(text: str, tmp: Path, name: str) -> list[Path]:
    """Voices text, splitting a chunk that keeps failing into halves rather than losing the episode."""
    # Normalize before cache lookup so old speech for corrupted text is not reused.
    text = narration_text(text)
    if not text.strip():
        raise ValueError("Cannot narrate empty text")
    path = tmp / f"{name}.mp3"
    cache = checkpoints.current()
    key = cache.key(text, os.environ.get("TTS_VOICE") or VOICE,
                    os.environ.get("TTS_RATE") or RATE) if cache else None
    saved = cache.get(key) if cache else None
    split = saved == b"split"
    reused = False
    if saved and saved.startswith(VERIFIED_AUDIO_PREFIX):
        path.write_bytes(saved[len(VERIFIED_AUDIO_PREFIX):])
        try:
            seconds = duration(path, verify=True)
            rate = os.environ.get("TTS_RATE") or RATE
            minimum = len(text.split()) / (10 * max(0.1, 1 + int(rate.rstrip("%")) / 100))
            reused = math.isfinite(seconds) and seconds > 0 and seconds >= minimum
        except (ValueError, subprocess.SubprocessError):
            pass
        if not reused:
            path.unlink(missing_ok=True)
    result = []
    narrated = reused
    if not reused and not split:
        token = _speech_result.set(result)
        try:
            narrated = speak(text, path)
        finally:
            _speech_result.reset(token)
    if narrated:
        budget = _audio_budget.get()
        if budget is not None:
            if reused:
                budget.bytes += path.stat().st_size
            budget.seconds += duration(path)
            if budget.bytes > security.MAX_AUDIO_BYTES:
                raise security.BudgetExceeded("Narration exceeds the temporary audio byte limit")
            if not math.isfinite(budget.seconds) or budget.seconds > security.MAX_AUDIO_SECONDS:
                raise security.BudgetExceeded("Narration exceeds the total duration limit")
        if cache and not reused:
            cache.put(key, VERIFIED_AUDIO_PREFIX + path.read_bytes())
        return [path]
    if len(text) <= 200:
        raise (result[0] if result else SpeechFailure('stream', 'attempts_exhausted')) from None
    try:
        left, right = divide_text(text)
    except RuntimeError:
        raise (result[0] if result else SpeechFailure('split_passage', 'unsplittable_passage')) from None
    if cache:
        cache.put(key, b"split")
    return speak_pieces(left, tmp, name + "a") + speak_pieces(right, tmp, name + "b")


def synthesize(script: str, out_path: Path, max_seconds: float | None = MAX_SECONDS) -> float:
    with narration_budget():
        return _synthesize(script, out_path, max_seconds)


def _synthesize(script: str, out_path: Path, max_seconds: float | None) -> float:
    """Renders script to a mono MP3, cut at max_seconds if given; returns its duration in seconds."""
    security.check_text(script, security.MAX_ARTICLE_BYTES + 8192)
    script = narration_text(script)
    pieces = chunks(script)
    if len(pieces) > security.MAX_TTS_CHUNKS:
        raise security.BudgetExceeded("Narration exceeds the chunk limit")
    if not script.strip():
        raise ValueError("Cannot narrate empty text")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        parts = []
        for i, chunk in enumerate(pieces):
            parts += speak_pieces(chunk, Path(tmp), f"{i:03d}")
        if not parts:
            raise SpeechFailure('stream', 'no_audio')
        return join_audio(parts, out_path, max_seconds)


def join_audio(parts, out_path, max_seconds=None):
    """Join complete clips; only summary callers request a hard duration cap."""
    parts = tuple(parts)
    expected = sum(duration(part) for part in parts) if max_seconds is None else None
    with tempfile.TemporaryDirectory() as tmp:
        listing = Path(tmp) / "list.txt"
        # All clip paths are generated internally, not from article metadata.
        names = [str(p.resolve()).replace("'", "'\\''") for p in parts]
        listing.write_text("".join(f"file '{name}'\n" for name in names), encoding='utf-8')
        limit = ["-t", str(max(0.01, max_seconds - 0.08))] if max_seconds else []
        try:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                            *limit, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "44100", "-ac", "1", "-b:a", "64k",
                            str(out_path)], check=True, timeout=180, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            raise speech_failure(error, 'join_audio') from None
    try:
        seconds = duration(out_path, verify=True)
        if not math.isfinite(seconds) or seconds > security.MAX_AUDIO_SECONDS or out_path.stat().st_size > security.MAX_AUDIO_BYTES:
            raise security.BudgetExceeded("Narration exceeds its output budget")
        # MP3 input durations include encoder padding which concat may remove.
        if expected is not None and seconds + 0.25 + 0.08 * len(parts) < expected:
            raise IncompleteNarrationError("Assembled audio is shorter than its source clips")
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
    return seconds


def text_breaks(text):
    """Sentence/paragraph boundaries, with conservative abbreviation handling."""
    result = []
    for match in re.finditer(r"""[.!?][”’"'\)\]]*(?:\s+|$)|[。！？][”’"'\)\]]*\s*|\n+""", text):
        prefix = text[:match.start() + 1]
        if prefix.endswith(".") and re.search(
                r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|[A-Z])\.$", prefix, re.I):
            continue
        if 0 < match.end() < len(text):
            result.append(match.end())
    return result


def divide_text(text):
    """Prefer a sentence, then a clause, then whitespace; never discard words."""
    choices = text_breaks(text)
    if not choices:
        choices = [m.end() for m in re.finditer(r"[,;:—–]\s+", text)]
    if not choices:
        choices = [m.end() for m in re.finditer(r"\s+", text)]
    choices = [n for n in choices if text[:n].strip() and text[n:].strip()]
    if not choices:
        raise RuntimeError("A spoken passage cannot fit the episode duration limit")
    cut = min(choices, key=lambda n: abs(n - len(text) / 2))
    return text[:cut].strip(), text[cut:].strip()


def article_chunks(text):
    """Bound initial requests without cutting a sentence that fits a request."""
    pending, result = [text.strip()], []
    while pending:
        piece = pending.pop()
        if len(piece) <= CHUNK_CHARS:
            result.append(piece)
        else:
            left, right = divide_text(piece)
            pending.extend((right, left))
        if len(pending) + len(result) > security.MAX_TTS_CHUNKS:
            raise security.BudgetExceeded("Narration exceeds the chunk limit")
    return result


def pack_clips(clips, capacity):
    groups, current, seconds = [], [], 0.0
    for clip in clips:
        if clip[2] > capacity:
            raise SpeechFailure('pack_parts', 'duration_limit')
        if current and seconds + clip[2] > capacity:
            groups.append(current)
            current, seconds = [], 0.0
        current.append(clip)
        seconds += clip[2]
    if current:
        groups.append(current)
    if len(groups) > security.MAX_AUDIO_PARTS:
        raise security.BudgetExceeded("Article produces too many audio parts")
    return groups


def synthesize_full(script: str, out_path: Path, max_seconds: float | None, intro: str) -> list[Path]:
    """Assemble measured text passages with a spoken introduction and accurate part count."""
    security.check_text(f"{intro}\n{script}", security.MAX_ARTICLE_BYTES + 8192)
    script, intro = narration_text(script), narration_text(intro)
    if not script.strip() or not intro.strip():
        raise ValueError("Full narration needs an introduction and nonempty text")
    if max_seconds is not None and (not math.isfinite(max_seconds) or max_seconds < 1):
        raise ValueError("Audio part duration must be at least one second")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    outputs = [out_path]
    try:
        with narration_budget(), tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            serial = 0

            def render(text):
                nonlocal serial
                serial += 1
                path = tmp / f"clip-{serial:04d}.mp3"
                seconds = synthesize(text, path, None)
                return text, path, seconds

            clips = [render(piece) for piece in article_chunks(script)]
            heading = render(intro)
            total = join_audio([heading[1], *(c[1] for c in clips)], out_path)
            if max_seconds is None or total <= max_seconds:
                return [out_path]

            # Reserve measured space for numbering, then verify the actual
            # headings once the number of parts is known. Cache all speech.
            probe = render(f"{intro} Part 1 of 2.")
            reserve = probe[2] + 0.15  # MP3 encoder padding margin
            headings = {}
            for _ in range(8):
                capacity = max_seconds - reserve
                if capacity <= 0:
                    raise SpeechFailure('pack_parts', 'duration_limit')
                pending, fitted = list(reversed(clips)), []
                while pending:
                    clip = pending.pop()
                    if clip[2] <= capacity:
                        fitted.append(clip)
                    else:
                        left, right = divide_text(clip[0])
                        pending.extend(reversed([render(left), render(right)]))
                    if len(fitted) + len(pending) > security.MAX_AUDIO_PARTS:
                        raise security.BudgetExceeded("Article produces too many audio passages")
                clips = fitted
                groups = pack_clips(clips, capacity)
                count = len(groups)
                for index in range(1, count + 1):
                    key = index, count
                    if key not in headings:
                        headings[key] = render(f"{intro} Part {index} of {count}.")
                actual_reserve = max(headings[i, count][2] for i in range(1, count + 1)) + 0.15
                if actual_reserve > reserve:
                    reserve = actual_reserve
                    continue
                break
            else:
                raise SpeechFailure('pack_parts', 'duration_limit')

            total_seconds = total_bytes = 0
            for index, group in enumerate(groups, 1):
                part = out_path.with_name(f"{out_path.stem}-part-{index:03d}.mp3")
                outputs.append(part)
                seconds = join_audio([headings[index, count][1], *(c[1] for c in group)], part)
                if seconds > max_seconds:
                    raise SpeechFailure('pack_parts', 'duration_limit')
                total_seconds += seconds
                total_bytes += part.stat().st_size
                if total_seconds > security.MAX_AUDIO_SECONDS or total_bytes > security.MAX_AUDIO_BYTES:
                    raise security.BudgetExceeded("Narration exceeds its output budget")
            out_path.unlink()
            return outputs[1:]
    except Exception:
        for path in outputs:
            path.unlink(missing_ok=True)
        raise
