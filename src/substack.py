"""Reads posts from Substack publications (their unofficial web API), plain RSS feeds and plain web pages."""
import json
import codecs
from copy import deepcopy
import hashlib
import os
import re
import time
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from email.utils import parseaddr, parsedate_to_datetime
from html import escape
from itertools import groupby
from urllib.parse import urlencode, urljoin, urlparse

from pathlib import Path
import security
from monitoring import ExtractionError, set_extraction_step
from article_scope import FOOTNOTE_NAV, abseil_tip_byline, article_scope, belongs_to_scope, editorial, explicitly_hidden, heading_matches, heading_text, remove_nieman_footnote_controls, remove_resolved_footnote_backlinks, remove_substack_footnote_controls, url_identity
from imported_content import (
    COLOSSAL_HOSTS, GUARDIAN_HOSTS, HARVARD_HOSTS, OUTSIDE_HOSTS, WYOFILE_HOSTS, clean_imported_widgets, earth_observatory_writer,
    freebsd_report_writer, guardian_author_label, harvard_account_name, harvard_feed_writer, mit_news_author_label,
    open_culture_writer, outside_account_name,
    remove_outside_newsletter, universal_hub_writer, wyofile_feed_authors,
)

# Substack sits behind Cloudflare, which challenges non-browser TLS fingerprints;
# curl_cffi impersonates Chrome (including its user agent).
HEADERS = {"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9"}

# Fields that indicate a post already ships with audio (podcast upload or voiceover).
AUDIO_FIELDS = ("podcast_url", "podcast_upload_id", "podcast_duration", "voiceover_upload_id", "audio_items")

# The archive API rejects a single 50-entry request. Keep the discovery window
# by using small pages, with a fixed request ceiling as well as the entry cap.
ARCHIVE_PAGE_SIZE = 20


def feed_date(value, *, rss=False):
    """Return a usable timestamp, or skip an entry whose date cannot be parsed."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        if rss:
            try:
                published = parsedate_to_datetime(value)
            except (ValueError, TypeError, OverflowError):
                published = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        else:
            published = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except (ValueError, TypeError, OverflowError):
        return None
    return published.replace(tzinfo=timezone.utc) if published.tzinfo is None else published


def feed_url(value, base=''):
    """Resolve optional feed metadata without fetching it or failing the source."""
    if not isinstance(value, str) or not value.strip():
        return ''
    value = value.strip()
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        return ''
    try:
        # An absolute link remains usable even if an inherited XML base is bad.
        parsed = urlparse(value)
        target = value if parsed.scheme else urljoin(base, value)
        parsed = urlparse(target)
        if (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port != 0 and
                parsed.username is None and parsed.password is None):
            return target
    except ValueError:
        pass
    return ''


class SourcePosts(list):
    """Usable discoveries, with a signal that some source work needs retrying."""
    def __init__(self, posts, *, complete=True):
        super().__init__(posts)
        self.complete = complete


def page_date(soup, title, url):
    """Prefer publication metadata, then dates inside the selected article."""
    scope = article_scope(soup, title, url)
    def in_article(node):
        if not editorial(node):
            return False
        header = (node if node.name == 'header' else node.find_parent('header')) if scope is soup else None
        return header is None or any(heading_matches(heading_text(h), title) for h in header.select('h1'))
    for node in soup.select('meta[property="article:published_time"], meta[itemprop~="datePublished"]'):
        if belongs_to_scope(node, scope) and (published := feed_date(node.get('content'))):
            return published
    for node in scope.select('[itemprop~="datePublished"], time[datetime]'):
        if not in_article(node) or 'dateModified' in node.get('itemprop', '').split():
            continue
        if published := feed_date(node.get('datetime') or node.get('content') or node.get_text(' ', strip=True)):
            return published
    # Keep legacy English-date layouts, excluding site chrome and hidden text.
    # An unmarked layout's header needs a matching headline to be article evidence.
    text = ' '.join(str(value) for value in scope.strings if in_article(value.parent) and
                    not value.find_parent(['head', 'script', 'style', 'template', 'noscript']))
    for date in re.finditer(r"\b([A-Z][a-z]+ \d{1,2}, \d{4})\b", text):
        try:
            return datetime.strptime(date.group(1), '%B %d, %Y').replace(hour=12, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def page_body(soup, title, url):
    """Read body sections from the selected article, excluding other cards."""
    scope = article_scope(soup, title, url)
    sections = [node for node in scope.select('.w-richtext') if belongs_to_scope(node, scope)]
    if not sections:
        if scope is soup:
            return None
        sections = [scope]
    identities = {id(node) for node in sections}
    output = []
    for section in sections:
        if any(id(parent) in identities for parent in section.parents):
            continue
        fragment = deepcopy(section)
        for node in list(fragment.find_all(True)):
            if node.parent is not None and (not editorial(node) or node.name == 'article'):
                node.decompose()
        if fragment.get_text(strip=True):
            output.append(str(fragment))
    return ''.join(output) or None


def atom_content(node):
    """Normalize inline Atom text constructs to HTML without fetching src URLs."""
    if node is None or node.get('src'):
        return ''
    kind = node.get('type', 'text').split(';', 1)[0].strip().lower()
    if kind in ('html', 'text/html'):
        return node.text or ''
    if kind in ('xhtml', 'application/xhtml+xml'):
        fragment = deepcopy(node)
        namespace = '{http://www.w3.org/1999/xhtml}'
        for element in fragment.iter():
            if isinstance(element.tag, str) and element.tag.startswith(namespace):
                element.tag = element.tag[len(namespace):]
        return (fragment.text or '') + ''.join(ET.tostring(child, encoding='unicode') for child in fragment)
    if kind == 'text' or kind.startswith('text/'):
        return escape(node.text or '', quote=False)
    return ''


def decode_source(body, headers):
    """Decode bounded raw HTML/XML using a BOM, HTTP charset or page declaration."""
    from bs4 import UnicodeDammit

    content_type = next((value for key, value in headers.items() if key.lower() == 'content-type'), '')
    charset = re.search(r'\bcharset\s*=\s*[\"\']?([^\s;\"\']+)', content_type, re.I)
    encodings = []
    if charset:
        try:
            encodings.append(codecs.lookup(charset[1]).name)
        except LookupError:
            pass  # A bad header must not mask a valid page-level declaration.
    data = bytes(body)
    if data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE,
                        codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encodings = []  # Let the detector's BOM take precedence over headers.
    decoded = UnicodeDammit(data, known_definite_encodings=encodings, is_html=True)
    return decoded.unicode_markup if decoded.unicode_markup is not None else data.decode('utf-8', errors='replace')


class SourceDownloadError(RuntimeError):
    def __init__(self, message, status_code, *, headers=None, body=b""):
        super().__init__(message)
        self.status_code = status_code
        # Only fixed labels and numeric delays can leave the download worker.
        # Never retain response bodies, cookies, challenge tokens, or URLs.
        headers = {key.lower(): str(value) for key, value in (headers or {}).items()}
        server = headers.get("server", "").lower()
        server = next((name for name in ("vercel", "cloudflare", "cloudfront", "fastly", "nginx")
                       if name in server), "other" if server else "unknown")
        text = bytes(body[:128_000]).lower()
        protection = "none"
        html_page = ('text/html' in headers.get('content-type', '').lower() or
                     'application/xhtml+xml' in headers.get('content-type', '').lower() or
                     text.lstrip().startswith((b'<!doctype html', b'<html', b'<head', b'<title')))
        vercel_page = html_page and re.search(rb'<title\b[^>]*>\s*vercel security checkpoint\s*</title\s*>', text)
        cloudflare_page = (html_page and re.search(rb'<title\b[^>]*>\s*just a moment[^<]*</title\s*>', text) and
                           (b'/cdn-cgi/challenge-platform/' in text or b'_cf_chl_opt' in text))
        if (headers.get("x-vercel-mitigated", "").lower() == "challenge" or vercel_page or
                status_code >= 400 and b"vercel security checkpoint" in text):
            protection = "vercel_challenge"
        elif headers.get("cf-mitigated", "").lower() == "challenge" or cloudflare_page:
            protection = "cloudflare_challenge"
        self.protection = protection
        delay = headers.get("retry-after", "")
        delay = delay if re.fullmatch(r"[0-9]{1,6}", delay) else "present" if delay else "none"
        self.diagnostics = f"server={server} protection={protection} retry_after={delay}"


class Substack:
    def __init__(self, sid: str, *, request_timeout=30):
        sid = sid.strip().strip('"')
        if sid.startswith("substack.sid="):  # tolerate pasting the whole cookie pair
            sid = sid[len("substack.sid="):]
        self.download_bytes = 0
        self.request_timeout = request_timeout
        self.last_url = None
        self.cookie = f"substack.sid={sid}" if sid else None
        self.auth_hosts = {h.strip().lower() for h in os.environ.get("SUBSTACK_AUTH_HOSTS", "").split(",") if h.strip()}

    def auth_headers(self, url):
        parsed = urlparse(url)
        if (self.cookie and parsed.scheme == "https" and parsed.hostname in self.auth_hosts
                and parsed.port in (None, 443) and not parsed.username):
            return {"Cookie": self.cookie}
        return {}

    def get(self, url, raw=False, **params):
        from curl_cffi import CurlOpt, requests

        self.last_url = None  # Failed requests must not retain a previous destination.
        # Pin an authorized address: a second DNS lookup must not enable rebinding.
        for _ in range(5):
            set_extraction_step('validate_destination')
            host, port, address = security.public_destination(url)
            target = f"[{address}]" if ":" in address else address
            body = bytearray()
            exceeded = False

            def receive(data):
                nonlocal exceeded
                self.download_bytes += len(data)
                if (len(body) + len(data) > security.MAX_RESPONSE_BYTES
                        or self.download_bytes > security.MAX_DOWNLOAD_BYTES):
                    exceeded = True
                    return 0xFFFFFFFF  # CURL_WRITEFUNC_ERROR; 0 is ignored by older curl_cffi callbacks
                body.extend(data)
                return len(data)

            try:
                set_extraction_step('download_article')
                r = requests.get(
                    url, params=params,
                    headers={**HEADERS, "Accept-Encoding": "identity", **self.auth_headers(url)},
                    allow_redirects=False, timeout=self.request_timeout, impersonate="chrome",
                    accept_encoding="identity", content_callback=receive,
                    curl_options={CurlOpt.RESOLVE: [f"{host}:{port}:{target}".encode()],
                                  CurlOpt.PROXY: b"", CurlOpt.MAXFILESIZE_LARGE: security.MAX_RESPONSE_BYTES})
            except Exception as error:
                if exceeded or getattr(error, "code", None) == 63:  # CURLE_FILESIZE_EXCEEDED
                    raise security.BudgetExceeded("Source download budget exceeded") from None
                raise
            if exceeded:
                raise security.BudgetExceeded("Source download budget exceeded")
            if r.is_redirect:
                destination = urljoin(url, r.headers["Location"])
                if urlparse(url).scheme == "https" and urlparse(destination).scheme != "https":
                    raise ValueError("Source redirect cannot downgrade HTTPS")
                url, params = destination, None
                continue
            error = SourceDownloadError(f"Source returned HTTP {r.status_code}", r.status_code,
                                        headers=getattr(r, "headers", {}), body=body)
            if r.status_code >= 400 or error.protection != "none":
                # A browser challenge cannot be completed by repeating this request.
                if r.status_code == 429 and error.protection == "none":
                    time.sleep(5)
                    continue
                raise error
            # libcurl's write callback receives decoded bytes; no whole-response buffer is used.
            set_extraction_step('decode_response')
            if raw:
                result = decode_source(body, getattr(r, "headers", {}))
                # Follow immediate HTML navigation through this same bounded,
                # pinned redirect loop. Never execute scripts or follow canonical links.
                if '<meta' in result.lower():
                    from bs4 import BeautifulSoup
                    page = BeautifulSoup(result, 'html.parser')
                    refresh = page.find('meta', attrs={'http-equiv': re.compile(r'^refresh$', re.I)})
                    match = re.fullmatch(r'\s*0(?:\.0+)?\s*;\s*url\s*=\s*(.+?)\s*',
                                         refresh.get('content', '') if refresh else '', re.I)
                    if match and not refresh.find_parent(['template', 'noscript']):
                        destination = match[1]
                        if destination[:1] in ('"', "'") and destination[-1:] == destination[:1]:
                            destination = destination[1:-1]
                        base = page.find('base', href=True)
                        destination = urljoin(urljoin(url, base['href']) if base else url, destination)
                        if urlparse(url).scheme == 'https' and urlparse(destination).scheme != 'https':
                            raise ValueError("Source redirect cannot downgrade HTTPS")
                        url, params = destination, None
                        continue
            else:
                result = json.loads(body.decode(getattr(r, "encoding", None) or "utf-8", errors="replace"))
            self.last_url = url
            return result
        raise SourceDownloadError("Source exceeded redirect/retry limit", r.status_code,
                                  headers=getattr(r, "headers", {}), body=body)

    def publications(self):
        # An explicit list prevents silently importing an account's subscriptions.
        if os.environ.get("PUBLICATIONS", "").strip():
            return self.publications_from_text(os.environ["PUBLICATIONS"])
        return self.publications_from_file(os.environ.get("PUBLICATIONS_FILE") or "publications.txt")

    @staticmethod
    def publications_from_file(path):
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ValueError("No publication list: copy publications.example.txt to publications.txt or set PUBLICATIONS") from None
        return Substack.publications_from_text(text)

    @staticmethod
    def publications_from_text(text):
        pubs = []
        for number, line in enumerate(text.splitlines(), 1):
            # "<url> [display name] [| only: <title text>] [| full] [| rss] [| page: <article path>] [| any length]"
            main, *opts = [part.strip() for part in line.split("#")[0].split("|")]
            parts = main.split(maxsplit=1)
            if parts:
                url = parts[0].rstrip("/")
                parsed = urlparse(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
                    raise ValueError(f"Publication line {number}: expected an HTTP(S) URL without credentials")
                host = parsed.hostname
                unknown = [o for o in opts if o not in ("full", "summary", "rss", "any length")
                           and not o.startswith(("only:", "page:"))]
                if unknown or ("full" in opts and "summary" in opts):
                    raise ValueError(f"Publication line {number}: unknown or conflicting options")
                only = next((o.removeprefix("only:").strip() for o in opts if o.startswith("only:")), None)
                page = next((o.removeprefix("page:").strip() for o in opts if o.startswith("page:")), None)
                rss = not page and ("rss" in opts or url.endswith(("/feed", ".xml", "/rss")))
                pubs.append({"id": host, "name": parts[1].strip() if len(parts) > 1 else host, "base": url,
                             "only": only, "mode": "full" if "full" in opts else "summary" if "summary" in opts else None,
                             "rss": rss, "page": page,
                             "any_length": "any length" in opts})
        if not pubs:
            raise ValueError("Publication list is empty")
        return pubs

    def recent_posts(self, pub, limit=50):
        if pub.get("rss"):
            return self.rss_posts(pub, security.MAX_SOURCE_ENTRIES)
        if pub.get("page"):
            return self.page_posts(pub, 30)
        return self.archive_posts(pub, limit)

    def archive_posts(self, pub, limit):
        """Read bounded cursor pages, retaining older list/offset API support."""
        limit = max(0, min(limit, security.MAX_SOURCE_ENTRIES))
        posts, seen, cursors = [], set(), set()
        complete = True
        offset, cursor = 0, None
        for _ in range((limit + ARCHIVE_PAGE_SIZE - 1) // ARCHIVE_PAGE_SIZE):
            count = min(ARCHIVE_PAGE_SIZE, limit - offset)
            params = {"sort": "new", "limit": count}
            if cursor is not None:
                params["cursor"] = cursor
            elif offset:
                params["offset"] = offset
            try:
                page = self.get(f"{pub['base']}/api/v1/archive", **params)
                entries = page.get("posts") if isinstance(page, dict) else page
                next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
                if (not isinstance(entries, list) or isinstance(page, dict) and "nextCursor" not in page or
                        next_cursor is not None and (not isinstance(next_cursor, str) or
                                                     not next_cursor.strip() or len(next_cursor) > 4096)):
                    raise ValueError("Invalid archive page")
            except (security.BudgetExceeded, security.RunBudgetExceeded):
                raise
            except (RuntimeError, OSError, ValueError):
                if not posts:
                    raise
                # Usable first pages must not advance the catch-up checkpoint
                # past older articles that could not yet be discovered.
                return SourcePosts(posts, complete=False)
            previous = len(posts)
            for post in entries[:count]:
                identity = post.get("id") if isinstance(post, dict) else None
                if type(identity) in (int, str):
                    if identity in seen:
                        complete = False
                        continue
                    seen.add(identity)
                posts.append(post)
            offset += min(len(entries), count)
            if len(entries) > count:
                return SourcePosts(posts, complete=False)
            if isinstance(page, dict):
                if next_cursor is None:
                    return SourcePosts(posts, complete=complete)
                if not entries or next_cursor in cursors:
                    return SourcePosts(posts, complete=False)
                cursors.add(next_cursor)
                cursor = next_cursor
            elif len(entries) < count:
                return SourcePosts(posts, complete=complete)
            if offset >= limit:
                return SourcePosts(posts, complete=complete and len(posts) >= limit)
            if len(posts) == previous:
                return SourcePosts(posts, complete=False)
        return SourcePosts(posts, complete=not limit)

    def rss_posts(self, pub, limit):
        """Reads an RSS feed into the same shape as Substack's archive entries."""
        ns = {"content": "http://purl.org/rss/1.0/modules/content/", "dc": "http://purl.org/dc/elements/1.1/",
              "rss": "http://purl.org/rss/1.0/", "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"}
        posts = []
        root = ET.fromstring(self.get(pub["base"], raw=True))
        if root.tag == "{http://www.w3.org/2005/Atom}feed":
            return self.atom_posts(pub, root, limit, base_url=self.last_url or pub['base'])
        base_url = self.last_url or pub['base']
        google_research_feed = url_identity(base_url) == url_identity('https://research.google/blog/rss/')
        items = (node for node in root.iter() if node.tag in ('item', '{' + ns['rss'] + '}item'))
        for index, item in enumerate(items):
            if index >= min(limit or security.MAX_SOURCE_ENTRIES, security.MAX_SOURCE_ENTRIES):
                break
            prefix = 'rss:' if item.tag.startswith('{') else ''
            link = item.findtext(prefix + 'link', namespaces=ns) or ''
            guid = (item.get('{' + ns['rdf'] + '}about') if prefix else item.findtext('guid')) or link
            if not guid.strip():
                guid = link
            # Capture identity before resolving/omitting optional link metadata.
            link = feed_url(link, base_url)
            guid_node = item.find('guid')
            if not link and guid_node is not None and guid_node.get('isPermaLink', 'true').strip().casefold() == 'true':
                link = feed_url(guid)  # Opaque or malformed GUIDs remain identities only.
            content = item.findtext("content:encoded", namespaces=ns)
            description_node = item.find(prefix + 'description', namespaces=ns)
            html = content or (description_node.text if description_node is not None else '') or ''
            enclosure = item.find("enclosure")
            podcast_url = (feed_url(enclosure.get("url"), base_url)
                           if enclosure is not None and enclosure.get("type", "").startswith("audio/") else None)
            if (google_research_feed and not content and not podcast_url
                    and description_node is not None and len(description_node) == 0
                    and (article_url := url_identity(link))):
                # This feed can repeat a category verbatim as the description.
                # A bare category is metadata and has no article text to read.
                description = ' '.join(html.split())
                if (article_url[1] == 'research.google' and article_url[2].startswith('/blog/')
                        and description and description in
                        {' '.join((node.text or '').split()) for node in item.findall('category')}):
                    continue
            title = item.findtext(prefix + 'title', namespaces=ns) or ''
            text = html_to_text(html, title=title, url=link)
            published = feed_date(item.findtext("pubDate") or item.findtext("dc:date", namespaces=ns), rss=True)
            if published is None:
                continue  # undated entries cannot be filtered reliably by lookback
            if not guid:
                # No optional GUID/link: fingerprint the content, independent of
                # feed order and HTML layout, rather than hashing the empty string.
                guid = 'rss-fallback:' + json.dumps([
                    title,
                    published.astimezone(timezone.utc).isoformat(), ' '.join(text.split())], ensure_ascii=False)
            bylines = [node.text.strip() for node in item.findall('dc:creator', ns) if node.text and node.text.strip()]
            bylines = [name for name in bylines if not outside_account_name(name, link)]
            if (identity := url_identity(link)) and identity[1] in WYOFILE_HOSTS:
                bylines = wyofile_feed_authors(bylines)
            if identity and identity[1] in GUARDIAN_HOSTS:
                bylines = [guardian_author_label(name) for name in bylines]
            if not bylines:
                for node in item.findall('author'):
                    value = (node.text or '').strip()
                    name, _ = parseaddr(value)
                    name = name.strip() or (value if '@' not in value else '')
                    if name and name not in bylines:
                        bylines.append(name)
            if identity and identity[1] == 'news.mit.edu':
                bylines = [mit_news_author_label(name) for name in bylines]
            if identity and identity[1] in HARVARD_HOSTS:
                bylines = [name for name in bylines if not harvard_account_name(name)]
            if writer := harvard_feed_writer(html, link, title):
                bylines = [writer]
            elif not bylines and (writer := earth_observatory_writer(html, link)):
                bylines = [writer]
            posts.append({
                "id": int(hashlib.sha1(guid.encode()).hexdigest()[:10], 16),
                "slug": urlparse(link).path.strip("/").split("/")[-1] or "post",
                "title": title,
                "post_date": published.isoformat(),
                "podcast_url": podcast_url,
                "canonical_url": link,
                "audience": "everyone",
                "wordcount": len(text.split()),
                "body_html": html,
                "publishedBylines": [{"name": name} for name in bylines],
            })
        return posts[:limit]

    @staticmethod
    def atom_posts(pub, root, limit, *, base_url=None):
        ns = {"a": "http://www.w3.org/2005/Atom"}
        xml_base = '{http://www.w3.org/XML/1998/namespace}base'
        base_url = base_url or pub['base']
        root_base = feed_url(root.get(xml_base) or base_url, base_url)
        posts = []
        for index, entry in enumerate(root.findall("a:entry", ns)):
            if index >= min(limit or security.MAX_SOURCE_ENTRIES, security.MAX_SOURCE_ENTRIES):
                break
            published = feed_date(entry.findtext("a:published", namespaces=ns) or entry.findtext("a:updated", namespaces=ns))
            if published is None:
                continue
            links = entry.findall("a:link", ns)
            entry_base = feed_url(entry.get(xml_base) or root_base, root_base)
            def link_url(node):
                link_base = feed_url(node.get(xml_base) or entry_base, entry_base)
                return feed_url(node.get('href'), link_base)
            link = next((value for e in links if e.get('href') and e.get("rel", "alternate") == "alternate"
                         and (value := link_url(e))), "")
            body = atom_content(entry.find('a:content', ns))
            if not body.strip():
                body = atom_content(entry.find('a:summary', ns))
            authors = entry.findall('a:author', ns) or entry.findall('a:source/a:author', ns) or root.findall('a:author', ns)
            bylines = [name.strip() for author in authors if (name := author.findtext('a:name', namespaces=ns)) and name.strip()]
            if (identity := url_identity(link)) and identity[1] == 'news.mit.edu':
                bylines = [mit_news_author_label(name) for name in bylines]
            if not bylines and (writer := earth_observatory_writer(body, link)):
                bylines = [writer]
            guid = entry.findtext("a:id", namespaces=ns) or link
            title = ' '.join(html_to_text(atom_content(entry.find('a:title', ns))).split()) or 'Untitled'
            text = html_to_text(body, title=title, url=link)
            if not guid.strip():
                guid = link
            if not guid:
                guid = 'atom-fallback:' + json.dumps([
                    title, published.astimezone(timezone.utc).isoformat(), ' '.join(text.split())], ensure_ascii=False)
            posts.append({"id": int(hashlib.sha1(guid.encode()).hexdigest()[:10], 16),
                          "slug": urlparse(link).path.strip("/").split("/")[-1] or "post",
                          "title": title,
                          "post_date": published.isoformat(), "canonical_url": link, "audience": "everyone",
                          "wordcount": len(text.split()), "body_html": body,
                          "publishedBylines": [{"name": name} for name in bylines],
                          "podcast_url": next((value for e in links if e.get('href') and e.get("rel") == "enclosure"
                                               and e.get("type", "").startswith("audio/") and (value := link_url(e))), None)})
        return posts[:limit]

    def page_posts(self, pub, limit):
        """Reads a site with no feed: its listing page links to articles under pub["page"] (e.g. /stories/),
        and each article page carries its title, a "Month D, YYYY" date and a rich-text body (Webflow)."""
        from bs4 import BeautifulSoup

        listing = self.get(pub["base"], raw=True)
        base = self.last_url or pub['base']
        parsed_base = urlparse(base)
        origin = (parsed_base.scheme, parsed_base.hostname,
                  parsed_base.port if parsed_base.port is not None else (443 if parsed_base.scheme == 'https' else 80))
        prefix = urlparse(urljoin(base, pub['page'])).path
        links, seen = [], set()
        for anchor in BeautifulSoup(listing, 'html.parser').select('a[href]'):
            href = anchor.get('href', '').strip()
            if not href or href.startswith('#') or any(ord(char) <= 32 or ord(char) == 127 for char in href):
                continue
            try:
                parsed = urlparse(urljoin(base, href))
                target = (parsed.scheme, parsed.hostname,
                          parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80))
                if (target != origin or parsed.username is not None or parsed.password is not None or
                        not parsed.path.startswith(prefix) or parsed.path.rstrip('/') == prefix.rstrip('/')):
                    continue
                identity = url_identity(parsed.geturl())
                if identity is None or identity == url_identity(base) or identity in seen:
                    continue
                parsed = parsed._replace(query=urlencode(identity[3]), fragment='')
                url = parsed.geturl()
            except ValueError:
                continue
            seen.add(identity)
            links.append(url)
            if len(links) >= min(limit, security.MAX_SOURCE_ENTRIES):
                break
        posts, complete = [], True
        for url in links[:limit]:
            parsed = urlparse(url)
            path = parsed.path
            try:
                soup = BeautifulSoup(self.get(url, raw=True), "html.parser")
            except (security.BudgetExceeded, security.RunBudgetExceeded):
                raise
            except (RuntimeError, OSError):
                print("An article page was unavailable; skipping it.")
                complete = False
                continue
            og = soup.find("meta", property="og:title")
            title = (og and og.get("content")) or (soup.title.get_text(' ', strip=True) if soup.title else path)
            title = title.strip()
            resolved_url = self.last_url or url
            html = page_body(soup, title, resolved_url)
            # Keep distinct URLs even when recurring headlines are identical.
            # Explicit Webflow copy drafts remain excluded.
            if not html or re.search(r"\bcopy$", title, re.I) or path.endswith("-copy"):
                continue
            published = page_date(soup, title, resolved_url)
            if published is None:
                continue
            desc = soup.find("meta", attrs={"name": "description"})
            posts.append({
                "subtitle": (desc and desc.get("content")) or "",
                # Keep existing IDs based on the configured publication origin,
                # even when a listing redirects to a different canonical origin.
                "id": int(hashlib.sha1(urlparse(pub['base'])._replace(path=path, params=parsed.params,
                          query=parsed.query, fragment='').geturl().encode()).hexdigest()[:10], 16),
                "slug": path.strip("/").split("/")[-1] or "post",
                "title": title,
                "post_date": published.isoformat(),
                "canonical_url": url,
                "audience": "everyone",
                "wordcount": len(html_to_text(html).split()),
                "body_html": html,
            })
        return SourcePosts(sorted(posts, key=lambda p: p["post_date"], reverse=True), complete=complete)

    def post_text(self, pub, post):
        if pub.get("rss") or pub.get("page"):
            set_extraction_step('validate_response')
            if 'body_html' not in post:
                raise ExtractionError('missing_article_body')
            if not isinstance(post['body_html'], str):
                raise ExtractionError('invalid_article_body')
            set_extraction_step('convert_html')
            url, title = post.get('canonical_url', ''), post.get('title', '')
            body_html = post['body_html']
            writer = harvard_feed_writer(post['body_html'], url, title) if pub.get('rss') else ''
            if pub.get('rss') and not writer:
                _, writer = universal_hub_writer(post['body_html'], url)
            if pub.get('rss') and not writer:
                writer = freebsd_report_writer(post['body_html'], url, title)
            if pub.get('rss') and not writer and all(
                    byline.get('name', '').casefold() in {'oc', 'open culture', ''}
                    for byline in post.get('publishedBylines') or []):
                writer = open_culture_writer(post['body_html'], url)
            if not writer and not post.get('publishedBylines'):
                writer = earth_observatory_writer(post['body_html'], url)
            if not writer and pub.get('rss') and not post.get('publishedBylines'):
                identity = url_identity(url)
                if identity and identity[1] == 'abseil.io' and re.fullmatch(r'/(?:tips|fast)/\d+', identity[2]):
                    from bs4 import BeautifulSoup
                    body = BeautifulSoup(body_html, 'html.parser')
                    first = body.find(True, recursive=False)
                    credit, writer = abseil_tip_byline(first)
                    if credit and writer and credit.find_next_sibling():
                        credit.decompose()
                        body_html = str(body)
            if writer:
                post = {**post, 'publishedBylines': [{'name': writer}]}
            elif pub.get('rss') and post.get('publishedBylines'):
                original_bylines = post['publishedBylines']
                bylines = [byline for byline in original_bylines
                           if not outside_account_name(byline.get('name', ''), url)]
                if (identity := url_identity(url)) and identity[1] in WYOFILE_HOSTS:
                    names = [byline.get('name', '') for byline in bylines]
                    cleaned_names = wyofile_feed_authors(names)
                    if cleaned_names != names:
                        bylines = [{'name': name} for name in cleaned_names]
                if identity and identity[1] in GUARDIAN_HOSTS:
                    bylines = [{**byline, 'name': guardian_author_label(byline['name'])}
                               if 'name' in byline else byline for byline in bylines]
                if identity and identity[1] in HARVARD_HOSTS:
                    bylines = [byline for byline in bylines if not harvard_account_name(byline.get('name'))]
                if identity and identity[1] == 'news.mit.edu':
                    bylines = [{**byline, 'name': mit_news_author_label(byline['name'])}
                               if 'name' in byline else byline for byline in bylines]
                if identity and identity[1] == 'creativecommons.org':
                    bylines = [{**byline, 'name': re.sub(r',(?=\S)', ', ', byline['name'])}
                               if isinstance(byline.get('name'), str) else byline for byline in bylines]
                if bylines != original_bylines:
                    post = {**post, 'publishedBylines': bylines}
            return post, html_to_text(body_html, title=title, url=url)
        full = self.get(f"{pub['base']}/api/v1/posts/{post['slug']}")
        set_extraction_step('validate_response')
        if not isinstance(full, dict):
            raise ExtractionError('invalid_post_response')
        if 'body_html' not in full:
            raise ExtractionError('missing_article_body')
        if full.get('body_html') is not None and not isinstance(full['body_html'], str):
            raise ExtractionError('invalid_article_body')
        set_extraction_step('convert_html')
        return full, html_to_text(full.get("body_html") or "")


def html_to_text(html: str, *, title='', url='', for_speech=False) -> str:
    from bs4 import BeautifulSoup, CData, NavigableString

    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select('[style], [hidden], [aria-hidden]'):
        if node.parent is not None and explicitly_hidden(node):
            node.decompose()
    clean_imported_widgets(soup, url, title)
    remove_nieman_footnote_controls(soup, url)
    remove_resolved_footnote_backlinks(soup, url)
    remove_substack_footnote_controls(soup)
    # Drop Substack's subscribe/share widgets and embedded buttons; they aren't article text.
    for el in soup.select('head, script, style, nav, template, noscript, form, button, input, select, textarea, '
                          'svg, audio, video, iframe, .subscription-widget-wrap, .button-wrapper, '
                          '.captioned-button-wrap, .share-dialog, ' + FOOTNOTE_NAV):
        if el.parent is not None:
            el.decompose()
    # Substack's feed can leave a person mention empty until the browser hydrates it.
    for mention in soup.select('span.mention-wrap[data-component-name="MentionToDOM"][data-attrs]'):
        if mention.contents or mention.find_parent(['pre', 'code']):
            continue
        try:
            attributes = json.loads(mention['data-attrs'])
        except (ValueError, RecursionError):
            continue
        if isinstance(attributes, dict) and attributes.get('type') == 'user':
            name = attributes.get('name')
            if isinstance(name, str) and 0 < len(name.strip()) <= 120:
                mention.replace_with(name.strip())
    # WordPress syndication credits aren't article prose. Require the known
    # two-link footer, this entry's title/permalink, its publisher's homepage,
    # and a terminal paragraph. Never infer a footer from words alone.
    identity = url_identity(url)
    if title and identity and identity[2]:
        colossal = identity[1] in COLOSSAL_HOSTS
        entry_title = ' '.join(title.split())
        for paragraph in list(soup.find_all('p')):
            if paragraph.find_parent(['blockquote', 'pre', 'code', 'li', 'table']):
                continue
            links = paragraph.find_all('a')
            if len(links) != 2 and not (colossal and len(links) == 3):
                continue
            permalink, homepage = links[-2:]
            label, publisher = (link.get_text('', strip=False) for link in (permalink, homepage))
            label, publisher = ' '.join(label.split()), ' '.join(publisher.split())
            home = url_identity(homepage.get('href'), url)
            value = ' '.join(paragraph.get_text('', strip=False).split())
            if value.endswith(' .'):
                value = value[:-2] + '.'
            propublica_project = (identity[1] == 'projects.propublica.org' and publisher == 'ProPublica'
                                  and home == (identity[0], 'www.propublica.org', '', ()))
            if (not publisher or url_identity(permalink.get('href'), url) != identity or
                    home is None or (home[:2] != identity[:2] and not propublica_project) or home[3]):
                continue
            localized_home = (identity[1] == 'blog.mozilla.org'
                              and re.fullmatch(r'/[a-z]{2}(?:-[a-z]{2})?', home[2], re.I)
                              and identity[2].startswith(home[2] + '/'))
            devblog_home = (identity[1] == 'devblogs.microsoft.com' and home[2] == '/oldnewthing'
                            and identity[2].startswith('/oldnewthing/'))
            if home[2] and not (localized_home or devblog_home):
                continue
            # The Old New Thing sometimes escapes inline code and teletype tags in the
            # footer while the feed title already omits those tags.
            if label != entry_title and not (
                    devblog_home and re.sub(r'<(code|tt)>([^<>]*)</\1>', r'\2', label, flags=re.I) == entry_title):
                continue
            quanta_credit = (identity[1] in {'quantamagazine.org', 'www.quantamagazine.org'}
                             and publisher == 'Quanta Magazine' and value == f'The post {label} first appeared on {publisher}')
            if len(links) == 3:
                member = links[0]
                footer = f' The article {label} appeared first on {publisher}.'
                if not (url_identity(member.get('href'), url) == url_identity('/members', url)
                        and ' '.join(member.get_text().split()) == 'Colossal Member'
                        and value.endswith(footer)
                        and re.fullmatch(r'Do stories and artists like this matter to you\? Become a Colossal Member '
                                         r'today and support independent arts publishing for as little as '
                                         r'\$\d+(?:\.\d{2})? per month\.', value[:-len(footer)])):
                    continue
            elif (value not in {f'The post {label} appeared first on {publisher}.',
                                f'The post {label} first appeared on {publisher}.'}
                  and not quanta_credit and not (colossal and value == f'The article {label} appeared first on {publisher}.')):
                continue
            following_text = any(type(node) in (NavigableString, CData) and str(node).strip()
                                 and not any(parent is paragraph for parent in node.parents)
                                 for node in paragraph.next_elements)
            if not following_text:
                paragraph.decompose()
    if identity and identity[1] in OUTSIDE_HOSTS:
        remove_outside_newsletter(soup, url)
    # Collapse source formatting whitespace without inserting gaps between
    # inline word parts. Comments and doctypes must keep their non-text types.
    for node in list(soup.find_all(string=True)):
        if type(node) in (NavigableString, CData) and node.find_parent(['pre', 'code']) is None:
            node.replace_with(re.sub(r'\s+', ' ', str(node)))
    if for_speech:
        from narration import narrate_tables
        narrate_tables(soup)
    for node in soup.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'blockquote', 'figcaption',
                               'div', 'section', 'article', 'ul', 'ol', 'pre', 'table', 'thead', 'tbody',
                               'tfoot', 'tr', 'caption', 'dl', 'dt', 'dd', 'br', 'hr']):
        node.insert_before('\n')
        node.insert_after('\n')
    for node in soup.find_all(['th', 'td']):
        node.insert_before(' ')
        node.insert_after(' ')
    # Normalize prose across inline markup, but keep literal spacing within
    # code. Removing the space in "<widget :size" changes the tag name.
    parts = []
    for literal, nodes in groupby(soup.strings, key=lambda node: node.find_parent(['pre', 'code']) is not None):
        text = ''.join(nodes)
        if not literal:
            text = re.sub(r'[^\S\n]+', ' ', text)
            text = re.sub(r' *\n[ \n]*', '\n', text)
            text = re.sub(r' +([,.;:!?)])', r'\1', text)
            if not parts:
                text = text.lstrip()
        parts.append(text)
    if parts and not literal:
        parts[-1] = parts[-1].rstrip()
    return ''.join(parts)


def has_audio(post) -> bool:
    """True only when there is audio the reader can actually play.

    Substack attaches a TTS voiceover entry to most posts, but on paywalled posts it has
    status "paywalled" and no audio_url, so for a non-paying reader there's no audio.
    """
    if post.get("type") == "podcast" or post.get("podcast_url") or post.get("podcast_upload_id"):
        return True
    return any(item.get("audio_url") for item in post.get("audio_items") or [])


