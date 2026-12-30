"""Build a personal RSS podcast from explicitly configured newsletter sources."""
import security
import deadline
import time
from itertools import islice
import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feed
import checkpoints
import summarize
import summary_budget
import storage
import tts
import website
from schedule import scheduled_run_due
from config import Settings, load_env
from monitoring import ExtractionError, GenerationReport, episode_attempt, set_episode_stage, set_extraction_step, source_failure_fields
from substack import Substack, has_audio, html_to_text

MAX_EMPTY_FEED_ATTEMPTS = 3

FULL_PLACEHOLDER = "Full narration of the text available from the source."
RESTRICTED_NOTICE = "The source has restricted access; the returned text may be a preview."


def episode_description(text, preview):
    return (RESTRICTED_NOTICE + "\n" if preview else "") + text


def refresh_descriptions(sub, pub, posts, state):
    """Repair legacy full-narration notes using configured sources, without regenerating audio."""
    pending = []
    for episode in state["episodes"]:
        description = (html_to_text(episode["description_html"]) if episode.get("description_html")
                       else episode.get("description", ""))
        if description in (FULL_PLACEHOLDER, FULL_PLACEHOLDER + " " + RESTRICTED_NOTICE,
                           FULL_PLACEHOLDER + "\n" + RESTRICTED_NOTICE):
            pending.append(episode)
    updated = 0
    for post in posts:
        key = post_key(pub, post)
        link = post.get("canonical_url")
        matches = [e for e in pending if e.get("source_key", e["guid"].split("-part-")[0]) == key
                   or (link and e.get("link") == link)]
        if not matches:
            continue
        try:
            full, text = sub.post_text(pub, post)
            security.check_text(text)
            if not text.strip():
                raise ValueError("Source returned no article text")
            description = episode_description(text, full.get("audience") not in (None, "everyone"))
        except Exception as error:
            # Provider messages and URLs may reveal private source configuration.
            print(f"Description refresh failed ({type(error).__name__}); will retry.", file=sys.stderr)
            continue
        for episode in matches:
            episode["description"] = description
            episode.pop("description_html", None)
            pending.remove(episode)
            updated += 1
    if updated:
        print(f"Updated {updated} full-narration description(s).")


def post_key(pub, post):
    identity = f"{pub['base']}\n{post['id']}"
    return "post-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def episode_mode(pub, settings):
    return pub.get("mode") or ("full" if pub.get("full") else settings.mode)


def eligible(pub, post, since, seen, settings):
    if storage.was_seen(pub, post, seen, post_key(pub, post)):
        return False
    published = datetime.fromisoformat(post["post_date"].replace("Z", "+00:00"))
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if since is not None and published < since:
        return False
    only = pub.get("only")
    if only and only.lower() not in post["title"].lower():
        return False
    if only or episode_mode(pub, settings) == "full":
        return True
    return not has_audio(post) and (pub.get("any_length") or (post.get("wordcount") or 0) >= settings.min_words)


def make_episode(sub, pub, post, now, state, settings):
    try:
        with deadline.guard():
            episodes = _build_episode(sub, pub, post, now, settings)
    except deadline.Expired:
        # An interrupt may arrive after assembly but before the guard disarms.
        # Keep verified speech checkpoints, never publish partially built files.
        key = post_key(pub, post)
        for incomplete in (settings.site / "episodes").glob(f"{key}*.mp3"):
            incomplete.unlink(missing_ok=True)
        raise
    state["episodes"].extend(episodes)  # Commit only after the deadline guard exits.
    print(f"Created {len(episodes)} audio file(s)." + (f" {security.log_field(pub['name'])}: {security.log_field(post['title'])}" if settings.verbose else ""))


def _build_episode(sub, pub, post, now, settings):
    set_episode_stage('extract')
    set_extraction_step('load_article', source_kind='feed' if pub.get('rss') else 'page' if pub.get('page') else 'substack')
    full, text = sub.post_text(pub, post)
    set_extraction_step('validate_text')
    if not isinstance(text, str):
        raise ExtractionError('invalid_article_text')
    security.check_text(text)
    security.charge("article_bytes", len(text.encode("utf-8")))
    if not text.strip():
        raise ExtractionError('empty_article_text')
    set_episode_stage('prepare')
    author = ", ".join(b.get("name", "") for b in full.get("publishedBylines", [])) or pub["name"]
    mode = episode_mode(pub, settings)
    # We cannot reliably infer entitlement from an unofficial endpoint's response.
    preview = full.get("audience") not in (None, "everyone")
    if mode == "full":
        intro = f"{pub['name']}. {post['title']}. By {author}."
        script = text
        body = full.get("body_html") or ""
        if "<table" in body.lower() and tts.english_voice():
            context = (dict(title=post.get("title", ""), url=post.get("canonical_url", ""))
                       if pub.get("rss") or pub.get("page") else {})
            script = html_to_text(body, for_speech=True, **context)
        if preview:
            script = f"This source has restricted access; reading the text available from the source.\n{script}"
    else:
        set_episode_stage('summary')
        script = summarize.write_script(pub["name"], author, post["title"], text,
                                        settings.max_seconds, settings.max_script_words, preview)
    set_episode_stage('prepare')
    security.check_text(script, security.MAX_ARTICLE_BYTES + 8192)
    description = episode_description(text if mode == "full" else script, preview)
    key = post_key(pub, post)
    path = settings.site / "episodes" / f"{key}.mp3"
    try:
        set_episode_stage('speech')
        with checkpoints.use(settings.state_dir), tts.episode_logging(key):
            if mode == "full":
                paths = tts.synthesize_full(script, path, settings.max_seconds, intro)
            else:
                tts.synthesize(script, path, settings.max_seconds)
                paths = [path]
        set_episode_stage('audio_metadata')
        if len(paths) > security.MAX_AUDIO_PARTS:
            raise security.BudgetExceeded("Article produces too many audio parts")
        if len(description.encode("utf-8")) * len(paths) > 2 * 1024 * 1024:
            raise security.BudgetExceeded("Article descriptions exceed the size limit")
        episodes = []
        for index, part in enumerate(paths, 1):
            suffix = f" (part {index} of {len(paths)})" if len(paths) > 1 else ""
            episodes.append({
                "guid": key + (f"-part-{index:03d}" if len(paths) > 1 else ""),
                "source_key": key,
                "title": f"{pub['name']}: {post['title']}{suffix}",
                "description": description,
                "link": post.get("canonical_url") or (pub['base'] if pub.get('rss') or pub.get('page')
                                                      else f"{pub['base']}/p/{post['slug']}"),
                # Keep split parts ordered in podcast apps that sort by date.
                "published": (now + timedelta(seconds=index - 1)).isoformat(),
                "file": part.name,
                "bytes": part.stat().st_size,
                "duration": tts.duration(part),
            })
        return episodes
    except (Exception, deadline.Expired):
        for incomplete in path.parent.glob(f"{key}*.mp3"):
            incomplete.unlink(missing_ok=True)
        raise


def load_state(settings):
    return storage.load(settings)


def save_state(settings, state):
    storage.save(settings, state)


def bounded_post(post):
    if not isinstance(post, dict) or not isinstance(post.get("id"), (int, str)):
        raise ValueError("Invalid article metadata")
    # Keep the fields required for selection and recovery, excluding provider extras.
    fields = {"id", "slug", "title", "post_date", "wordcount", "canonical_url", "audience", "type",
              "podcast_url", "podcast_upload_id", "audio_items", "body_html", "publishedBylines", "subtitle"}
    result = {k: v for k, v in post.items() if k in fields}
    for key in ("slug", "title", "post_date", "canonical_url", "audience", "type", "subtitle"):
        value = result.get(key)
        if value is not None and (not isinstance(value, str) or len(value.encode("utf-8")) > 8192):
            raise security.BudgetExceeded("Article metadata exceeds the field limit")
    if 'post_date' in result:
        if not isinstance(result['post_date'], str):
            raise ValueError("Article publication date is missing")
        datetime.fromisoformat(result['post_date'].replace('Z', '+00:00'))
    if len(json.dumps(result).encode("utf-8")) > 256_000:
        raise security.BudgetExceeded("Article metadata exceeds the payload limit")
    return result


def bounded_retries(retries):
    result, size = [], 2
    rejected = 0
    for retry in retries:
        try:
            candidate = {"pub": retry["pub"], "post": bounded_post(retry["post"])}
            attempts = retry.get('empty_feed_attempts')
            if type(attempts) is int and 0 < attempts < MAX_EMPTY_FEED_ATTEMPTS:
                candidate['empty_feed_attempts'] = attempts
            count = len(json.dumps(candidate).encode("utf-8")) + 2
            if len(result) >= security.MAX_RETRY_COUNT or size + count > security.MAX_RETRY_BYTES:
                rejected += 1
                continue
            result.append(candidate)
            size += count
        except (ValueError, KeyError, TypeError):
            rejected += 1
    if rejected:
        print("Retry queue security limit reached; excess payloads omitted. "
              "They can be rediscovered while available at their sources.", file=sys.stderr)
    return result


def run(settings, publications, sub):
    with security.run_budget(), deadline.run_limit():
        return _run(settings, publications, sub)


def state_timestamp(value):
    """Read saved times in UTC, matching the scheduler's naive-time convention."""
    parsed = datetime.fromisoformat(value)
    return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc))


def _run(settings, publications, sub):
    sub.download_bytes = 0
    state = load_state(settings)
    now = datetime.now(timezone.utc)
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        if not scheduled_run_due(state, now, settings.runs_per_day):
            print("Scheduled run skipped: this scheduling window already completed.")
            # Persist migrated state even when generation is skipped on its first run.
            if settings.site.exists():
                website.write(settings.site)
                save_state(settings, state)
            return 0

    since = now - timedelta(hours=settings.lookback_hours)
    if state.get("last_run") and not settings.explicit_lookback:
        since = min(state_timestamp(state["last_run"]) - timedelta(hours=48), since)
    if state.get("catchup_since"):
        since = min(state_timestamp(state["catchup_since"]), since)
    seen = set(state.get("seen", []))
    configured = {pub["base"]: pub for pub in publications}
    # Drop queued posts from removed sources and use current mode/filter settings on retries.
    candidates = {}  # Insertion order keeps saved retries ahead of new discoveries.
    empty_attempts = {}
    exhausted = set(state.get('empty_feed_keys', []))
    overflow = False
    for retry in bounded_retries(state.get("retry", [])):
        pub = configured.get(retry["pub"]["base"])
        post = retry["post"]
        if pub is None:
            continue
        key = post_key(pub, post)
        if not storage.was_seen(pub, post, seen, key) and key not in candidates:
            only = pub.get("only")
            if only and only.lower() not in post["title"].lower():
                continue
            candidates[key] = (pub, post)
            if retry.get('empty_feed_attempts') and pub.get('rss'):
                empty_attempts[key] = retry['empty_feed_attempts']
    previous_retries = set(candidates)
    source_failed = False
    time_exhausted = False
    unavailable_before_deadline = False
    sources_available = 0
    for index, pub in enumerate(publications, 1):
        started = time.monotonic()
        print(f"source_scan event=start source={index}", flush=True)
        try:
            with deadline.guard():
                posts = []
                discovered = sub.recent_posts(pub)
                complete = getattr(discovered, 'complete', True)
                if not complete:
                    source_failed = unavailable_before_deadline = True
                    print(f"Source {index} scan incomplete; keeping its catch-up window open for retry.", file=sys.stderr)
                for post in islice(discovered, security.MAX_SOURCE_ENTRIES):
                    try:
                        entry = bounded_post(post)
                        if 'post_date' not in entry:
                            raise ValueError("Article publication date is missing")
                        posts.append(entry)
                    except (ValueError, TypeError, KeyError):
                        print("An article entry exceeded its limits or had invalid metadata; skipping it.", file=sys.stderr)
                refresh_descriptions(sub, pub, posts, state)
                for post in posts:
                    key = post_key(pub, post)
                    # Feed discovery counts words after the same cleanup used for narration.
                    if key in candidates:
                        if pub.get('rss') and key in previous_retries and post.get('wordcount'):
                            if eligible(pub, post, None, seen, settings):
                                candidates[key] = (pub, post)
                            else:
                                del candidates[key]
                        continue  # An empty update cannot displace a readable saved copy.
                    waiting_for_text = pub.get('rss') and key in exhausted
                    if waiting_for_text and not post.get('wordcount'):
                        continue
                    if not eligible(pub, post, None if waiting_for_text else since, seen, settings):
                        continue
                    if len(candidates) >= security.MAX_CANDIDATES:
                        overflow = True
                        continue  # Later entries may still refresh work already in the queue.
                    candidates[key] = (pub, post)
                if complete or posts:
                    sources_available += 1
        except deadline.Expired:
            source_failed = time_exhausted = True
            print(f"source_scan event=deadline source={index}", file=sys.stderr, flush=True)
            break
        except Exception as error:
            source_failed = unavailable_before_deadline = True
            print(f"Source {index} unavailable ({source_failure_fields(error)}); will retry.",
                  file=sys.stderr, flush=True)
        finally:
            print(f"source_scan event=end source={index} elapsed_seconds={time.monotonic() - started:.1f}", flush=True)
    source_failed = source_failed or overflow
    if source_failed and not sources_available and not (
            time_exhausted and not unavailable_before_deadline and (settings.site / "feed.xml").exists()):
        if time_exhausted:
            print("Generation deadline reached before any source completed; retained output left unchanged.",
                  file=sys.stderr, flush=True)
        else:
            print("All sources unavailable. Existing feed, audio and processing state were left unchanged; "
                  "retry when source access is restored.", file=sys.stderr)
        return 1
    print(f"Found {len(candidates)} article(s) to process from {len(publications)} source(s).")
    state["retry"] = []
    failed_retries = []
    (settings.site / "episodes").mkdir(parents=True, exist_ok=True)
    completed = []
    report = GenerationReport()
    ordered = list(candidates.values())
    next_index = 0
    for pub, post in ordered[:settings.max_episodes]:
        if time_exhausted or deadline.remaining() == 0:
            time_exhausted = True
            break
        next_index += 1
        key = post_key(pub, post)
        report.attempted_articles += 1
        before = len(state["episodes"])
        with episode_attempt() as diagnostic:
            try:
                make_episode(sub, pub, post, now, state, settings)
                report.created_articles += 1
                report.created_audio_files += len(state["episodes"]) - before
                exhausted.discard(key)
                seen.add(key)
                completed.append(key)
            except deadline.Expired:
                time_exhausted = True
                report.deferred_articles += 1
                state["retry"].append({"pub": pub, "post": post})
                print("Generation deadline reached during article processing; article deferred.",
                      file=sys.stderr, flush=True)
                break
            except security.BudgetExceeded:
                report.skipped_articles += 1
                print("Article exceeds a security limit; skipped without queuing its payload.", file=sys.stderr)
            except summary_budget.SummaryPaused:
                report.deferred_articles += 1
                print("Optional summary cost admission is paused; article deferred. Existing feed remains available.", file=sys.stderr)
                state["retry"].append({"pub": pub, "post": post})
            except security.RunBudgetExceeded:
                report.deferred_articles += 1
                print("Run work budget exhausted; article deferred for a later run.", file=sys.stderr)
                state["retry"].append({"pub": pub, "post": post})
            except Exception as error:
                if (pub.get('rss') and diagnostic.stage == 'extract' and isinstance(error, ExtractionError)
                        and error.reason == 'empty_article_text'):
                    empty_attempts[key] = empty_attempts.get(key, 0) + 1
                    if empty_attempts[key] >= MAX_EMPTY_FEED_ATTEMPTS:
                        exhausted.add(key)
                        report.skipped_articles += 1
                        print(f"Episode skipped ({diagnostic.fields(error)}); empty feed attempt limit reached.",
                              file=sys.stderr)
                        continue
                else:
                    empty_attempts.pop(key, None)
                report.failed_articles += 1
                # Fixed codes only: messages, names and provider identifiers can reveal private data.
                print(f"Episode failed ({diagnostic.fields(error)}); queued for retry.", file=sys.stderr)
                failed_retries.append({"pub": pub, "post": post})
    state["retry"].extend({"pub": pub, "post": post} for pub, post in ordered[next_index:])
    report.deferred_articles += len(ordered[next_index:])
    if time_exhausted:
        # Unscanned sources and queue overflow must be rediscoverable, and the
        # scheduling window should stay eligible for a follow-up.
        source_failed = True
        report.deadline_reached = 1
        print("Generation deadline reached; saving completed output and queued work.", flush=True)
    # Preserve saved work and newly failed payloads when selecting a bounded
    # queue, then move attempted failures behind work still awaiting a turn.
    pending = failed_retries + state["retry"]
    for row in pending:
        attempts = empty_attempts.get(post_key(row['pub'], row['post']))
        if attempts:
            row['empty_feed_attempts'] = attempts
    if exhausted or 'empty_feed_keys' in state:
        state['empty_feed_keys'] = sorted(exhausted)
    pending.sort(key=lambda row: post_key(row['pub'], row['post']) not in previous_retries)
    retained_retries = bounded_retries(pending)
    failed_keys = {post_key(row['pub'], row['post']) for row in failed_retries}
    retained_retries.sort(key=lambda row: post_key(row['pub'], row['post']) in failed_keys)
    state["retry"] = retained_retries

    # Retain whole articles together, including every part of a long narration.
    state["episodes"].sort(key=feed.published_time)
    groups = list(dict.fromkeys(e.get("source_key", e["guid"]) for e in state["episodes"]))
    keep = set(groups[-settings.keep_episodes:] if settings.keep_episodes else groups)
    retained = []
    expired = []
    for episode in state["episodes"]:
        if episode.get("source_key", episode["guid"]) in keep:
            retained.append(episode)
        else:
            expired.append(settings.site / "episodes" / Path(episode["file"]).name)
    state["episodes"] = retained
    state["seen"] = list(dict.fromkeys(state.get("seen", []) + completed))
    if not source_failed:
        state["last_run"] = now.isoformat()
        state.pop("catchup_since", None)
    else:
        # Preserve explicit backfills as well as automatic catch-up, even if
        # the next run uses the default lookback instead of the manual input.
        state["catchup_since"] = since.isoformat()
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not source_failed:
        state["last_scheduled_run"] = now.isoformat()
    print("generation_finalize event=start", flush=True)
    finalized_at = time.monotonic()
    title = os.environ.get("FEED_TITLE") or state.get("feed_title") or "Newsletter Podcast"
    feed.write(settings.site / "feed.xml", feed.build(settings.site_url, retained, title))
    for path in expired:
        path.unlink(missing_ok=True)
    website.write(settings.site)
    # Public output contains audio and RSS only; runtime metadata stays outside SITE_DIR.
    save_state(settings, state)
    print(f"Feed ready: {len(retained)} audio file(s), {len(state['retry'])} article(s) waiting for retry.")
    report.queued_articles = len(state["retry"])
    report.emit()
    print(f"generation_finalize event=end elapsed_seconds={time.monotonic() - finalized_at:.1f}", flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", help="Read a local KEY=value file (existing environment takes precedence)")
    parser.add_argument("--check", action="store_true", help="Validate configuration without network calls or generation")
    parser.add_argument("--demo", action="store_true", help="Create a separate offline podcast with bundled sample audio")
    parser.add_argument("--demo-dir", default="site-demo", help="Output directory for --demo (default: site-demo)")
    args = parser.parse_args()
    try:
        if args.demo:
            from demo import build
            build(Path(args.demo_dir))
            return 0
        if args.env_file:
            load_env(args.env_file)
        settings = Settings.from_env()
        if os.environ.get("PUBLISH_TO_PAGES") == "true":
            storage.validate_key()
        if (settings.site / "state.json").exists():
            raise ValueError("Legacy state.json is inside SITE_DIR. Move it outside the served directory before running")
        sub = Substack(os.environ.get("SUBSTACK_SID", ""))
        publications = sub.publications()
        summaries = any(episode_mode(pub, settings) == "summary" for pub in publications)
        if summaries and summary_budget.configured() and not os.environ.get("GEMINI_API_KEY"):
            raise ValueError("Summary mode needs GEMINI_API_KEY; full mode does not")
        if summaries and not summary_budget.configured():
            print("Optional summaries are paused pending verified project, prices and monthly cost admission.")
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise ValueError("Install ffmpeg (including ffprobe) first")
        if args.check:
            print(f"Configuration valid: {len(publications)} source(s), default mode {settings.mode}.")
            return 0
        required = ["curl_cffi", "bs4", "edge_tts"]
        if os.environ.get("PUBLISH_TO_PAGES") == "true" or (settings.site / storage.PUBLIC_STATE).exists():
            required.append("cryptography")
        if summaries and summary_budget.configured():
            required.append("google.genai")
        for module in required:
            try:
                installed = importlib.util.find_spec(module)
            except ModuleNotFoundError:
                installed = None
            if installed is None:
                raise ValueError("Missing dependencies: run python -m pip install -r requirements.txt")
        return run(settings, publications, sub)
    except (ValueError, FileNotFoundError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception as error:
        print(f"Run failed ({type(error).__name__}); check local setup and state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

