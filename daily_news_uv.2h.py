#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.8"
# dependencies = [
#     "aiohttp>=3.8.0",
#     "beautifulsoup4>=4.9.0",
#     "feedparser>=6.0.0",
#     "requests>=2.25.0",
# ]
# ///

# <swiftbar.title>Combined Tech News</swiftbar.title>
# <swiftbar.version>v3.16</swiftbar.version>
# <swiftbar.author>Derrick Hodges</swiftbar.author>
# <swiftbar.author.github>hodgesd</swiftbar.author.github>
# <swiftbar.desc>Combines STLToday, STL PR, BND, Techmeme, Lobste.rs, Hacker News, and the Illinois, Local & Agentic AI, Homelab/NixOS, NBA, Local Hoops, EV/Solar, Fitness 50+ and Business Aviation topics in one dropdown</swiftbar.desc>
# <swiftbar.dependencies>uv, beautifulsoup4, aiohttp, requests</swiftbar.dependencies>

import asyncio
import calendar
import ctypes
import datetime
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, quote_plus, urlsplit


def shift_held() -> bool:
    """Whether ⇧ is down right now. Reading modifier state needs no macOS permission."""
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGEventSourceFlagsState.argtypes = [ctypes.c_int32]
    cg.CGEventSourceFlagsState.restype = ctypes.c_uint64
    return bool(cg.CGEventSourceFlagsState(0) & 0x20000)  # combined session, shift mask


def wants_readable(url: str, article_url: str, shift: bool) -> bool:
    """Whether a click on a 􀎡 row asks for the readable copy rather than `url`: a plain click
    does on a row for the article itself, a ⇧-click on a row for its discussion page."""
    return (url == article_url) != shift


# A click on a 􀎡 row runs `--open <url> <article>` (see "Paywalled headlines" below). This
# sits above the third-party imports because they take longer than a quick ⇧-click holds the
# key (0.18s against 0.04s on the mini), and so opening `url` itself stays quick. A click
# that wants the readable copy falls through to the bottom of the file.
if (__name__ == "__main__" and sys.argv[1:2] == ["--open"]
        and not wants_readable(sys.argv[2], sys.argv[3], shift_held())):
    sys.exit(subprocess.run(["/usr/bin/open", sys.argv[2]], check=False).returncode)

import aiohttp
import feedparser
import requests
from aiohttp import ClientTimeout
from bs4 import BeautifulSoup

# Cache directory for HN comment summaries. A story's file holds either a summary (from HN
# Companion or the llm path) or a miss marker: the llm path failed for it recently.
CACHE_DIR = os.path.expanduser("~/.cache/swiftbar_hn_summaries")
os.makedirs(CACHE_DIR, exist_ok=True)

# ── Discussion summaries ─────────────────────────────────────────────────────────────────
# Lookup order: local cache -> the shared hn-summaries service on nixos-infra (one batched
# request; it owns a cache and the paid call for every Mac) -> HN Companion -> the local llm
# CLI. Only the front-page section pays for a summary, and only for stories that missed all
# of the above; the topic sections ask the service with llm=0 and never pay. Settings live in
# ~/.config/swiftbar-plugins/daily_news.json (optional; every key has a default), the same
# convention as software_versions.2h.py:
#   "summary_service_url" "http://nixos-infra-1:8090"            "" skips the service
#   "summaries"          true                                   false turns the local llm path
#                                                               off (sensible once the service
#                                                               is live: it pays instead)
#   "summary_model"      "openrouter/openai/gpt-5-mini"         passed to `llm -m`
#   "summary_options"    {"reasoning_effort": "minimal",        passed as `-o key value`; max_tokens
#                         "max_tokens": 4096}                   covers reasoning + reply, and keeps
#                                                               OpenRouter's per-call credit hold small
#   "llm_path"           `llm` on PATH, else ~/.local/bin/llm   SwiftBar's PATH lacks ~/.local/bin
#   "llm_timeout"        20                                     seconds per call
#   "thread_char_budget" 80000                                  thread text per story (~20k tokens)
# DAILY_NEWS_SUMMARY_MODEL in the environment overrides summary_model (bake-offs), and
# DAILY_NEWS_DEBUG=1 prints per-story diagnostics to stderr.
CONFIG_PATH = os.path.expanduser("~/.config/swiftbar-plugins/daily_news.json")
DEBUG = os.environ.get("DAILY_NEWS_DEBUG") == "1"

# The shared service answers from its cache in well under a second; a fresh front page takes
# it a few seconds of model time. An unreachable host (laptop off the tailnet) must fail fast,
# hence the short connect timeout; the total only matters while it is working for us.
SERVICE_CONNECT_TIMEOUT = 5
SERVICE_TOTAL_TIMEOUT = {True: 20, False: 5}  # keyed by llm: paid requests get time to finish

HN_LLM_CONCURRENCY = 3               # llm processes in flight at once
HN_LLM_SECTION_BUDGET = 60           # seconds the Hacker News section may spend on llm calls
HN_LLM_MAX_CONSECUTIVE_TIMEOUTS = 3  # then stop trying for this run (bad connection)
HN_LLM_MISS_TTL_HOURS = 6            # a failed story is not retried every refresh while on the front page
HN_LLM_MIN_COMMENTS = 3              # fewer is not a discussion worth a paid call
HN_COMMENT_MAX_CHARS = 600
HN_STORY_TEXT_MAX_CHARS = 1500       # Ask HN / Tell HN body text
ALGOLIA_ITEM_URL = "https://hn.algolia.com/api/v1/items/"

# The tooltip code expects exactly this shape: format_hn_tooltip splits paragraphs on blank
# lines and fit_tooltip_lines drops whole trailing "• " bullets first, so the model is asked
# for the layout condense_hncompanion_summary produces. Both sources then render identically.
SUMMARY_INSTRUCTION = (
    "Summarize the Hacker News discussion above for a short tooltip. Output exactly this, as "
    "plain text: one overview paragraph of 2-3 sentences; a blank line; then 3-5 bullet lines, "
    "each formatted \"• Theme — one sentence\" (a 2-5 word theme, an em dash, one sentence). "
    "Cover the key insights and the main disagreements. No headers, no bold, no markdown, no "
    "preamble, nothing after the bullets."
)


def debug(msg: str) -> None:
    if DEBUG:
        print(f"[daily_news] {msg}", file=sys.stderr)


def warn(msg: str) -> None:
    print(f"[daily_news] {msg}", file=sys.stderr)


# ── Read-later podcast ───────────────────────────────────────────────────────────────────
# Hold ⌥ over a headline and it becomes "Podcast · <headline>": a click queues the article on
# the read-later podcast on nixos-infra (nix-config docs/PODCAST.md), which reads it aloud
# into the Overcast feed. The intake answers 202 at once, so the only feedback here is a
# "queued" notification; Overcast alerts when the episode is ready, and ntfy topic "podcast"
# when it can't be read (a paywall with no archive.today snapshot).
PODCAST_INTAKE_URL = "https://podcast-intake.jaguar-duckbill.ts.net/enqueue"
# sops-nix secret on the Macs (nix-config); PODCAST_INTAKE_TOKEN in the environment wins.
# Without a token the ⌥ rows are left out rather than shown and failing.
PODCAST_TOKEN_FILE = "/run/secrets/podcast-intake-token"
# SwiftBar sets SWIFTBAR_PLUGIN_PATH; a click runs this same file with --podcast <url>.
PLUGIN_PATH = os.environ.get("SWIFTBAR_PLUGIN_PATH") or os.path.abspath(__file__)


@functools.lru_cache(maxsize=None)
def podcast_token() -> Optional[str]:
    token = os.environ.get("PODCAST_INTAKE_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(PODCAST_TOKEN_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


# Google News links end on a JavaScript redirect page the podcast worker can't follow;
# YouTube links are videos with no article text to read. BND rows (apple.news, or bnd.com
# when News lacks the story) do get the row: the worker follows apple.news to bnd.com, and
# read 2 of 3 BND stories in full on 2026-12-14. A subscriber-only story fails with an ntfy
# alert, since the worker won't read a teaser. STLToday is left out because its terms bar
# automated collection: Derrick reads the stories in a browser, with a subscription.
NO_PODCAST_HOSTS = {"stltoday.com", "www.stltoday.com", "news.google.com", "youtube.com",
                    "www.youtube.com", "m.youtube.com", "youtu.be"}


def is_param_url(url: Optional[str]) -> bool:
    """Whether `url` is a web address that fits in a double-quoted SwiftBar param."""
    return bool(url) and url.startswith(("http://", "https://")) and not re.search(r'[\s"]', url)


def podcast_line(label: str, url: Optional[str]) -> str:
    """The ⌥ alternate of a headline row: queues `url` on the read-later podcast.

    SwiftBar swaps it in for the line printed just before it while Option is held, so it
    must directly follow its headline at the same depth. `label` is that row's escaped text.
    Empty when there is no article URL, the URL can't be a SwiftBar param, or no token.
    Also empty for hosts in NO_PODCAST_HOSTS, which the worker can't or shouldn't read."""
    if not is_param_url(url) or urlsplit(url).hostname in NO_PODCAST_HOSTS:
        return ""
    if podcast_token() is None:
        return ""
    return (f'-- Podcast · {label} | bash="{PLUGIN_PATH}" param1=--podcast param2="{url}" '
            f'terminal=false sfimage=headphones alternate=true trim=false\n')


# ── Paywalled headlines ──────────────────────────────────────────────────────────────────
# A headline whose article is on one of these sites ends in a lock (􀎡). A click opens a copy
# to read: Apple News when it carries the story (the News+ subscription covers many), else
# archive.today's newest snapshot, which may ask for a CAPTCHA or have no copy. ⇧-click opens
# the original. On a row that opens a discussion page (Hacker News, Lobste.rs) it is the other
# way round: a click opens the discussion, ⇧-click the readable article. SwiftBar can only
# swap a row for ⌥, so the row can't change while ⇧ is held; the click runs this file, which
# checks the key, so keep ⇧ down until the page opens. Add a site here to lock it, but not one
# with its own subscription (stltoday.com): its original opens in full once logged in.
PAYWALLED_SITES = ("nytimes.com", "wsj.com", "ft.com", "bloomberg.com",
                   "washingtonpost.com", "theinformation.com", "reuters.com")
# Query params that mark a subscriber's gift link (Techmeme often uses them): the article
# should already open in full, so no lock. NYT; WSJ; Bloomberg and FT; Washington Post.
GIFT_PARAMS = {"unlocked_article_code", "st", "accessToken", "pwapi_token"}
ARCHIVE_NEWEST = "https://archive.ph/newest/"


def is_paywalled(url: Optional[str]) -> bool:
    if not is_param_url(url):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    return (any(host == site or host.endswith("." + site) for site in PAYWALLED_SITES)
            and not GIFT_PARAMS & parse_qs(parts.query).keys())


def headline_row(label: str, url: str, article_url: Optional[str], params: str = "") -> str:
    """A headline and its ⌥ podcast alternate. `label` is escaped text, `params` any further
    SwiftBar params. `article_url` differs from `url` on rows that open a discussion page,
    and is None when there is no article."""
    action = f"href={url}"
    text = label
    if is_paywalled(article_url) and is_param_url(url):
        text = f"{label} 􀎡"
        action = (f'bash="{PLUGIN_PATH}" param1=--open param2="{url}" param3="{article_url}" '
                  f'terminal=false')
    return f"-- {text} | {action}{params}\n" + podcast_line(label, article_url)


def open_readable(url: str) -> int:
    """Open a readable copy of the paywalled article at `url`."""
    page = url.split("#")[0].split("?")[0]  # both indexes file articles without the query
    article_id = lookup_apple_news_ids([page]).get(page)
    target = f"https://apple.news/{article_id}" if article_id else ARCHIVE_NEWEST + page
    return subprocess.run(["/usr/bin/open", target], check=False).returncode


def notify(title: str, message: str) -> None:
    # SECURITY: the text goes in as argv, never spliced into the script, so a headline or
    # an error message can't inject AppleScript.
    subprocess.run(["osascript", "-e", "on run argv",
                    "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e", "end run", title, message],
                   check=False, timeout=10, capture_output=True)


def send_to_podcast(url: str) -> int:
    """`--podcast <url>`: queue the article and say so in a notification, since nothing else
    shows the result of a terminal=false click. Exit 1 when it was not queued."""
    token = podcast_token()
    if token is None:
        notify("Not sent to Read Later", f"No podcast intake token in {PODCAST_TOKEN_FILE}")
        return 1
    try:
        resp = requests.post(PODCAST_INTAKE_URL, json={"url": url}, timeout=15,
                             headers={"Authorization": f"Bearer {token}"})
    except requests.RequestException as exc:
        notify("Not sent to Read Later", f"Intake unreachable (on the tailnet?): {exc}"[:200])
        return 1
    if resp.status_code != 202:
        notify("Not sent to Read Later", f"The intake answered {resp.status_code}: {resp.text}"[:200])
        return 1
    host = (urlsplit(url).hostname or url).removeprefix("www.")
    notify("Queued for Read Later", f"{host} · Overcast alerts when it's ready")
    return 0


@functools.lru_cache(maxsize=None)
def summary_config() -> dict:
    """Settings for the llm summary path. The config file is optional; defaults work without it."""
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                cfg = json.load(f) or {}
        except Exception as exc:
            warn(f"ignoring unreadable {CONFIG_PATH}: {exc}")
    options = cfg.get("summary_options", {"reasoning_effort": "minimal", "max_tokens": 4096})
    # Never a literal home directory: the plugin runs as a different user on the mini
    llm_path = cfg.get("llm_path") or shutil.which("llm") or "~/.local/bin/llm"
    return {
        "summary_service_url": str(cfg.get("summary_service_url", "http://nixos-infra-1:8090")).rstrip("/"),
        "summaries": bool(cfg.get("summaries", True)),
        "summary_model": (os.environ.get("DAILY_NEWS_SUMMARY_MODEL")
                          or str(cfg.get("summary_model", "openrouter/openai/gpt-5-mini"))),
        "summary_options": dict(options) if isinstance(options, dict) else {},
        "llm_path": os.path.expanduser(str(llm_path)),
        "llm_timeout": float(cfg.get("llm_timeout", 20)),
        "thread_char_budget": int(cfg.get("thread_char_budget", 80000)),
    }


def _cache_path(story_id: str) -> str:
    return os.path.join(CACHE_DIR, f"{story_id}.json")


def get_cached_summary(story_id: str) -> Optional[str]:
    """Retrieve cached summary for a HN story. A miss marker carries no summary, so it reads as None."""
    cache_file = _cache_path(story_id)
    if os.path.exists(cache_file):
        try:
            with open(cache_file, 'r') as f:
                data = json.load(f)
                return data.get('summary')
        except Exception:
            return None
    return None


def save_summary_cache(story_id: str, summary: str) -> None:
    """Save summary to cache (replacing any miss marker)."""
    try:
        with open(_cache_path(story_id), 'w') as f:
            json.dump({
                'story_id': story_id,
                'summary': summary,
                'timestamp': datetime.datetime.now().isoformat()
            }, f)
    except Exception as e:
        pass  # Silently fail on cache write


def save_miss_marker(story_id: str) -> None:
    """Remember that the llm path failed for this story. Never stores a failure as a summary."""
    try:
        with open(_cache_path(story_id), 'w') as f:
            json.dump({
                'story_id': story_id,
                'miss': True,
                'timestamp': datetime.datetime.now().isoformat()
            }, f)
    except Exception:
        pass


def has_fresh_miss_marker(story_id: str) -> bool:
    """True while a miss marker is younger than HN_LLM_MISS_TTL_HOURS. Companion is still tried."""
    path = _cache_path(story_id)
    try:
        age_hours = (time.time() - os.path.getmtime(path)) / 3600
        with open(path) as f:
            data = json.load(f)
    except Exception:
        return False
    return bool(data.get('miss')) and not data.get('summary') and age_hours < HN_LLM_MISS_TTL_HOURS

from io import StringIO
from requests.adapters import HTTPAdapter, Retry

# Article previews. Several feeds ship a headline and nothing else — Lobste.rs' description
# field holds the submitter's note (usually empty), Hugging Face's feed has no summaries at
# all — which left those rows with a tooltip that just repeated the headline. For them we
# fetch the linked page and read its og:description. Hits and misses are both cached on disk,
# so a steady-state run adds no network work.
PREVIEW_CACHE_DIR = os.path.expanduser("~/.cache/swiftbar_news_previews")
os.makedirs(PREVIEW_CACHE_DIR, exist_ok=True)

PREVIEW_TTL_DAYS = 30        # reuse a description we found for this long
PREVIEW_MISS_TTL_DAYS = 7    # don't re-fetch a page that had none
PREVIEW_PRUNE_DAYS = 90      # drop cache files untouched for this long
PREVIEW_CONCURRENCY = 10
PREVIEW_TIMEOUT = 6
PREVIEW_MAX_BYTES = 150_000
PREVIEW_MIN_CHARS = 40
PREVIEW_SHORT_SUMMARY = 80   # a feed summary shorter than this counts as missing

BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36")

# These answer scripted requests with consent walls, bot checks or 429s — skip the request
# (Google News links end on a JavaScript redirect page whose description is Google's own;
# selfh.st's newsletter pages open with sponsor blocks, so its feed subtitle reads better;
# stltoday.com's terms bar scripts, so the plugin loads its homepage and no article pages)
SKIP_PREVIEW_HOSTS = ("youtube.com", "youtu.be", "reddit.com", "x.com", "twitter.com",
                      "news.google.com", "selfh.st", "stltoday.com")

# Site-wide descriptions that say nothing about the individual article
BOILERPLATE_DESCRIPTIONS = (
    re.compile(r"^We.?re on a journey to advance and democratize artificial intelligence", re.I),
    re.compile(r"^A Blog post by .+ on Hugging Face$", re.I),
)


def _preview_cache_path(url: str) -> str:
    return os.path.join(PREVIEW_CACHE_DIR, hashlib.sha256(url.encode()).hexdigest() + ".json")


def load_preview(url: str):
    """Return (cache_answered, description). description is None for a remembered miss."""
    path = _preview_cache_path(url)
    try:
        age_days = (time.time() - os.path.getmtime(path)) / 86400
        with open(path) as f:
            data = json.load(f)
    except Exception:
        return False, None
    description = data.get("description")
    if age_days > (PREVIEW_TTL_DAYS if description else PREVIEW_MISS_TTL_DAYS):
        return False, None
    return True, description


def save_preview(url: str, description: Optional[str]) -> None:
    try:
        with open(_preview_cache_path(url), "w") as f:
            json.dump({
                "url": url,
                "description": description,
                "fetched": datetime.datetime.now().isoformat(),
            }, f)
    except Exception:
        pass  # Silently fail on cache write


def prune_cache(directory: str, max_age_days: int) -> None:
    """Delete cache files older than max_age_days; both caches grow unbounded otherwise."""
    cutoff = time.time() - max_age_days * 86400
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            continue


# Page and feed clutter that reads as noise at the edges of a tooltip
CLUTTER_RES = (
    re.compile(r"\s*↩[\uFE0E\uFE0F]?"),                     # footnote back-links
    re.compile(r"\s+Tags:\s*[\w.-]+(?:,\s*[\w.-]+)*$"),      # Willison-style tag trailers
    re.compile(r"^Contact:.*?\d{4}\s*[–-]\s*"),             # NBAA's press-release header
)


def tidy_text(text: str) -> str:
    """Collapse whitespace, rejoin punctuation that get_text(' ') spaced out ("v2.0 ."), and
    drop the clutter above. NBAA's "… Continued" link text becomes a plain ellipsis."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\s+([,.;:!?)\]])(?=\s|$)", r"\1", text)
    text = re.sub(r"([(\[])\s+", r"\1", text)
    text = re.sub(r"\s*(?:…|\.\.\.)\s*Continued$", "…", text)
    for pattern in CLUTTER_RES:
        text = pattern.sub("", text)
    return text.strip()


def usable_description(text: str) -> bool:
    return len(text) >= PREVIEW_MIN_CHARS and not any(
        pattern.search(text) for pattern in BOILERPLATE_DESCRIPTIONS
    )


def extract_meta_description(html: str) -> Optional[str]:
    """Pull a per-article description from a page's meta tags, ignoring site boilerplate."""
    soup = BeautifulSoup(html, "html.parser")
    for attrs in ({"property": "og:description"},
                  {"name": "twitter:description"},
                  {"name": "description"}):
        tag = soup.find("meta", attrs=attrs)
        text = tidy_text((tag.get("content") if tag else None) or "")
        if usable_description(text):
            return text

    # Plenty of personal blogs tag nothing at all — half of lobste.rs on a given day. Their
    # opening paragraph is a fair preview, and the boilerplate filter still applies to it.
    # A paragraph ending in ":" is a lead-in ("Send me feedback, tips, bug reports, and
    # anything else:"), page chrome rather than the article.
    for paragraph in soup.find_all("p", limit=8):
        text = tidy_text(paragraph.get_text(" ", strip=True))
        if usable_description(text) and not text.endswith(":"):
            return text
    return None


# Placeholder text some feeds put in the description slot — worse than no tooltip at all,
# because it displaces the headline fallback (lobste.rs tag feeds say "Comments" on every item)
JUNK_SUMMARIES = frozenset({'comments', 'comment', 'read more', 'continue reading',
                            'link', 'no summary', 'untitled'})


# WordPress appends this to every summary it syndicates, which is noise in a tooltip
FEED_FOOTER_RE = re.compile(r"\s*The post\b.*?\bappeared first on\b.*$", re.I)


def clean_summary(text: str) -> str:
    """Collapse whitespace, drop the WordPress footer, and drop feed placeholder text."""
    text = tidy_text(FEED_FOOTER_RE.sub('', re.sub(r'\s+', ' ', text or '').strip()))
    return '' if text.lower().strip('.: ') in JUNK_SUMMARIES else text


def previewable(url: str) -> bool:
    return bool(url) and url.startswith("http") and not any(
        host in urlsplit(url).netloc for host in SKIP_PREVIEW_HOSTS
    )


async def _fetch_one_preview(session, semaphore, url):
    """A miss is remembered only when the site answered. A timeout or connection error is not
    a miss: on a cold cache 25 of 34 pages once timed out under load that answered in under a
    second alone, and remembering those hid their previews for PREVIEW_MISS_TTL_DAYS."""
    raw = b""
    async with semaphore:
        try:
            headers = {"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml"}
            async with session.get(url, headers=headers, allow_redirects=True) as response:
                if response.status == 200 and "html" in response.headers.get("content-type", ""):
                    # read() returns only what is already buffered, which on some hosts is one
                    # small chunk that stops short of <head>
                    async for chunk in response.content.iter_chunked(16384):
                        raw += chunk
                        if len(raw) >= PREVIEW_MAX_BYTES:
                            break
        except Exception:
            return url, None
    # Parsed in a thread so html.parser on a 150 KB page doesn't hold up the other requests
    description = (await asyncio.to_thread(extract_meta_description, raw.decode("utf-8", "ignore"))
                   if raw else None)
    save_preview(url, description)
    return url, description


async def fetch_previews(urls) -> dict:
    """Map article URL -> og:description, for the URLs worth previewing. Cached URLs cost nothing."""
    previews = {}
    pending = []
    for url in dict.fromkeys(url for url in urls if previewable(url)):
        answered, description = load_preview(url)
        if answered:
            if description:
                previews[url] = description
        else:
            pending.append(url)

    if not pending:
        return previews

    try:
        timeout = ClientTimeout(total=PREVIEW_TIMEOUT)
        connector = aiohttp.TCPConnector(ssl=False, limit=PREVIEW_CONCURRENCY)
        semaphore = asyncio.Semaphore(PREVIEW_CONCURRENCY)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            results = await asyncio.gather(
                *(_fetch_one_preview(session, semaphore, url) for url in pending)
            )
        previews.update({url: text for url, text in results if text})
    except Exception:
        pass  # A preview is a nicety; never fail a section over one

    return previews

# Height budget for HN tooltips. macOS draws NSMenu tooltips centred on the pointer and
# never shrinks or re-anchors them, so a tooltip taller than ~2x the hovered row's distance
# from the top of the screen is clipped. With the Hacker News section 6th in the menu and
# SwiftBar's tooltip font at 14pt (NSToolTipsFontSize), the first story has room for
# ~19–20 wrapped lines of ~60 chars; 20 favours keeping bullets over margin. Trimming is line-based:
# whole trailing bullets are dropped first, so sentences are never cut mid-way.
HN_TOOLTIP_MAX_LINES = 20
HN_TOOLTIP_WRAP_CHARS = 60
STLPR_SHORT_ROWS = 4  # STL PR rows above the height where Hacker News starts


def cap_tooltip(text: str, max_chars: int) -> str:
    """Truncate tooltip text at a word boundary with an ellipsis if it exceeds max_chars."""
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(' ', 1)[0] + '…'


def estimate_tooltip_lines(text: str, wrap: int = HN_TOOLTIP_WRAP_CHARS) -> int:
    """Approximate the number of rendered tooltip lines after word wrap (blank lines count)."""
    return sum(max(1, -(-len(line) // wrap)) for line in text.split('\n'))


def fit_tooltip_lines(text: str, max_lines: int = HN_TOOLTIP_MAX_LINES) -> str:
    """Trim tooltip text to roughly max_lines: drop whole trailing bullets first, then, if a
    bullet-less summary is still too tall, truncate it at a word boundary."""
    if estimate_tooltip_lines(text) <= max_lines:
        return text

    lines = text.split('\n')
    dropped = 0
    # Reserve one line for the "+N more" marker that replaces the dropped bullets
    while lines and lines[-1].startswith('•') and estimate_tooltip_lines('\n'.join(lines)) + 1 > max_lines:
        lines.pop()
        dropped += 1
    if dropped:
        while lines and not lines[-1].strip():
            lines.pop()
        lines.append(f'… +{dropped} more theme{"s" if dropped > 1 else ""} on HN')
    text = '\n'.join(lines)

    # Fallback for long bullet-less summaries (a model that ignored the format): shave a line at a time
    while estimate_tooltip_lines(text) > max_lines and len(text) > HN_TOOLTIP_WRAP_CHARS:
        text = cap_tooltip(text.rstrip('…'), len(text) - HN_TOOLTIP_WRAP_CHARS)
    return text


def format_hn_tooltip(summary: str) -> str:
    """Format HN discussion summary with multiline tooltip support."""
    # Split into paragraphs
    paragraphs = [p.strip() for p in summary.split('\n\n') if p.strip()]

    if len(paragraphs) <= 1:
        # Single paragraph - just clean it up
        return fit_tooltip_lines(re.sub(r'\s+', ' ', summary).strip())

    # Format each paragraph with clear visual structure. Collapse whitespace per line,
    # not per paragraph, so each "• Theme — ..." bullet keeps its own line in the tooltip.
    formatted_paras = []
    for para in paragraphs:
        lines = [re.sub(r'\s+', ' ', line).strip() for line in para.splitlines()]
        formatted_paras.append('\n'.join(line for line in lines if line))

    # Join paragraphs with double newline for clear separation
    # Note: The actual newlines will be preserved during escaping
    return fit_tooltip_lines('\n\n'.join(formatted_paras))


def condense_hncompanion_summary(md: str) -> str:
    """Condense HN Companion's structured markdown summary into tooltip-sized plain text."""
    def strip_md(text: str) -> str:
        text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)  # [text](url) -> text
        text = text.replace('**', '').replace('`', '')
        return re.sub(r'\s+', ' ', text).strip()

    # Split the markdown into sections keyed by heading
    sections = {}
    current = None
    for line in md.splitlines():
        heading = re.match(r'#+\s+(.+)', line)
        if heading:
            current = heading.group(1).strip().lower()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)

    overview = strip_md(' '.join(sections.get('overview', [])))

    # Themes appear as "*   **Theme Name:** description" (same line) or with the
    # description indented on following lines — handle both
    theme_lines = []
    themes_raw = '\n'.join(sections.get('main themes & key insights', []))
    for match in re.finditer(
        r'^\s*[*-]\s+\*\*(.+?)\*\*:?\s*(.*?)(?=^\s*[*-]\s+\*\*|\Z)',
        themes_raw, re.M | re.S,
    ):
        name = strip_md(match.group(1)).rstrip(':')
        desc = strip_md(match.group(2))
        first_sentence = re.split(r'(?<=[.!?])\s', desc)[0] if desc else ''
        theme_lines.append(f'• {name} — {first_sentence}' if first_sentence else f'• {name}')

    parts = [p for p in (overview, '\n'.join(theme_lines)) if p]
    condensed = '\n\n'.join(parts) if parts else strip_md(md)

    if len(condensed) > 1200:
        condensed = condensed[:1200].rsplit(' ', 1)[0] + '…'
    return condensed


async def fetch_hncompanion_summary(session: aiohttp.ClientSession, story_id: str) -> Optional[str]:
    """Fetch a free cached AI summary from HN Companion. Returns condensed text, or None on miss."""
    try:
        async with session.get(f"{HNCOMPANION_API}{story_id}") as response:
            if response.status != 200:
                return None  # 404 = story not in their cache; expected
            data = await response.json()
            summary = data.get('summary')
            if not summary:
                return None
            return condense_hncompanion_summary(summary)
    except Exception:
        return None


async def fetch_hn_thread(session: aiohttp.ClientSession, story_id: str) -> Optional[dict]:
    """The story and its full comment tree from Algolia's items endpoint; None on any failure."""
    try:
        async with session.get(f"{ALGOLIA_ITEM_URL}{story_id}") as response:
            if response.status != 200:
                return None
            return await response.json()
    except Exception:
        return None


def _comment_text(node: dict) -> str:
    """Plain text of one Algolia node; '' for deleted, dead or empty comments."""
    html = node.get('text')
    if not html or not node.get('author'):
        return ''
    text = re.sub(r'\s+', ' ', BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)).strip()
    if not text or re.fullmatch(r'\[(deleted|dead|flagged|removed)\]', text, re.I):
        return ''
    return text


def count_comments(item: dict) -> int:
    return sum(1 + count_comments(child) for child in item.get('children') or [])


def flatten_hn_thread(item: dict, char_budget: int) -> str:
    """Render an Algolia item tree as indented "author: text" lines under a title header.

    Depth-first order is kept, but the budget is handed out breadth-first: every top-level
    comment first, then their direct replies, then deeper tails while room remains, and a
    reply is only kept when its parent was. A busy thread therefore loses its deep
    sub-arguments before it loses a single top-level take.
    """
    url = item.get('url') or f"{HN_URL}item?id={item.get('id')}"
    header = f"Title: {item.get('title') or 'Untitled'}\nURL: {url}\n"
    story_text = _comment_text(item)
    if story_text:
        header += f"Post: {cap_tooltip(story_text, HN_STORY_TEXT_MAX_CHARS)}\n"
    header += "\nComments:\n"

    nodes = []  # (depth, parent index, rendered line) in depth-first order

    def walk(children, depth, parent):
        for child in children or []:
            text = _comment_text(child)
            if text:
                index = len(nodes)
                indent = '  ' * depth
                nodes.append((depth, parent, f"{indent}{child.get('author')}: "
                                             f"{cap_tooltip(text, HN_COMMENT_MAX_CHARS)}\n"))
                walk(child.get('children'), depth + 1, index)
            else:
                # A deleted comment's replies still belong to the thread: attach them one level up
                walk(child.get('children'), depth, parent)

    walk(item.get('children'), 0, None)

    kept = set()
    used = len(header)
    for wanted in (0, 1, None):  # passes: top-level, first replies, then everything deeper
        for index, (depth, parent, line) in enumerate(nodes):
            if index in kept or (depth != wanted if wanted is not None else depth < 2):
                continue
            if parent is not None and parent not in kept:
                continue
            if used + len(line) > char_budget:
                continue
            kept.add(index)
            used += len(line)

    return header + ''.join(line for index, (_, _, line) in enumerate(nodes) if index in kept)


def sanitize_llm_summary(text: str) -> str:
    """Coerce a model reply into the overview + "• Theme — sentence" bullets the tooltip expects.

    Strips code fences, bold and headers; normalises "-", "*" and numbered bullets to "• ";
    folds wrapped bullet continuations back onto their bullet. '' when nothing usable is left.
    """
    text = (text or '').replace('\r', '')
    text = re.sub(r'^\s*```[\w-]*\s*$', '', text, flags=re.M)
    text = text.replace('**', '')
    overview, bullets = [], []
    for raw in text.split('\n'):
        line = re.sub(r'\s+', ' ', raw).strip()
        line = re.sub(r'^#+\s*', '', line)
        line = re.sub(r'^(overview|summary)\s*:\s*', '', line, flags=re.I)
        if not line:
            continue
        bullet = re.match(r'^(?:[-*•·▪◦]|\d+[.)])\s*(.+)$', line)
        if bullet:
            body = bullet.group(1).strip()
            if ' — ' not in body:
                # "Theme: sentence" / "Theme - sentence" -> "Theme — sentence"
                body = re.sub(r'^(.{2,60}?)\s*(?::\s|\s-{1,2}\s|\s–\s)\s*', r'\1 — ', body, count=1)
            bullets.append(f'• {body}')
        elif not bullets:
            overview.append(line)
        else:
            bullets[-1] = f'{bullets[-1]} {line}'
    parts = [' '.join(overview).strip(), '\n'.join(bullets)]
    condensed = '\n\n'.join(part for part in parts if part)
    if len(condensed) > 1200:
        condensed = condensed[:1200].rsplit(' ', 1)[0] + '…'
    return condensed


class LlmDisabled(Exception):
    """A failure no per-story retry can fix: binary missing, unknown model, auth or credits."""


class LlmOptionRejected(Exception):
    """The model or plugin refused one of summary_options; retry without them."""


def llm_error_text(stderr: str) -> str:
    """The human-readable part of an llm failure: the API's message fields when it dumped a JSON
    error (OpenRouter's run to a few hundred chars of metadata), else the last 300 chars."""
    messages = re.findall(r"""['"]message['"]:\s*['"]([^'"]{6,})['"]""", stderr)
    text = ' | '.join(dict.fromkeys(messages)) if messages else stderr
    return text[-300:] if len(text) > 300 else text


def run_llm(document: str, instruction: str, cfg: dict, timeout: float, options: dict) -> str:
    """One llm call with `document` on stdin and `instruction` as the prompt; the raw reply.

    Raises LlmDisabled, LlmOptionRejected, subprocess.TimeoutExpired, or RuntimeError.
    """
    cmd = [cfg['llm_path'], '-m', cfg['summary_model'], '--no-stream']
    for key, value in sorted(options.items()):
        cmd += ['-o', str(key), str(value)]
    cmd.append(instruction)
    try:
        result = subprocess.run(
            cmd, input=document, capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=timeout,
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},  # SwiftBar may run us under a C locale
        )
    except FileNotFoundError:
        raise LlmDisabled(f"llm not found at {cfg['llm_path']}")
    except OSError as exc:
        raise LlmDisabled(f"cannot run {cfg['llm_path']}: {exc}")
    if result.returncode == 0:
        return result.stdout
    stderr = ' '.join((result.stderr or '').split())
    tail = llm_error_text(stderr)
    if re.search(r'unknown model', stderr, re.I):
        raise LlmDisabled(f"model '{cfg['summary_model']}' is unknown to {cfg['llm_path']} "
                          f"(plugin not installed?): {tail}")
    # Account-level trouble: no key, bad key, or an OpenRouter balance that cannot cover the
    # call (402, or the in-flight budget it derives from the balance). No story can succeed.
    if re.search(r'no key found|api.?key|unauthori[sz]ed|authentication|\bcredits?\b'
                 r'|rate.?limit|in-flight|\b40[123]\b|\b429\b', stderr, re.I):
        raise LlmDisabled(f"llm could not reach {cfg['summary_model']}: {tail}")
    if options and re.search('|'.join(re.escape(key) for key in options)
                             + r'|not a valid option|extra inputs are not permitted', stderr, re.I):
        raise LlmOptionRejected(tail)
    raise RuntimeError(f"llm exit {result.returncode}: {tail}")


async def summarize_with_llm(session, hits, cfg: dict, summaries: dict) -> set:
    """Fill `summaries` from the llm path for the hits given; returns the ids that were tried and
    failed. At most HN_LLM_CONCURRENCY calls run at once and the whole batch stops at
    HN_LLM_SECTION_BUDGET seconds. Per-story failures leave a miss marker; a run-level failure
    (binary, model, auth) logs one line and disables the path for the rest of the run.
    """
    failed = set()
    state = {'disabled': False, 'consecutive_timeouts': 0, 'options': cfg['summary_options']}
    deadline = time.monotonic() + HN_LLM_SECTION_BUDGET
    semaphore = asyncio.Semaphore(HN_LLM_CONCURRENCY)

    async def one(hit):
        story_id = hit.get('objectID')
        async with semaphore:
            if state['disabled'] or state['consecutive_timeouts'] >= HN_LLM_MAX_CONSECUTIVE_TIMEOUTS:
                return
            item = await fetch_hn_thread(session, story_id)
            if not item:
                debug(f"{story_id}: no Algolia thread")
                return  # free to retry next run
            document = flatten_hn_thread(item, cfg['thread_char_budget'])
            remaining = deadline - time.monotonic()
            if remaining < 3:
                return  # section budget spent; not this story's fault
            timeout = min(cfg['llm_timeout'], remaining)
            try:
                while True:
                    try:
                        raw = await asyncio.to_thread(
                            run_llm, document, SUMMARY_INSTRUCTION, cfg, timeout, state['options'])
                        break
                    except LlmOptionRejected as exc:
                        warn(f"{cfg['summary_model']} rejected summary_options "
                             f"{state['options']}; retrying without them: {exc}")
                        state['options'] = {}
            except LlmDisabled as exc:
                if not state['disabled']:
                    state['disabled'] = True
                    warn(f"llm summaries off for this run: {exc}")
                return
            except subprocess.TimeoutExpired:
                state['consecutive_timeouts'] += 1
                debug(f"{story_id}: llm timed out after {timeout:.0f}s")
                save_miss_marker(story_id)
                failed.add(story_id)
                return
            except Exception as exc:
                debug(f"{story_id}: {exc}")
                save_miss_marker(story_id)
                failed.add(story_id)
                return
            state['consecutive_timeouts'] = 0
            summary = sanitize_llm_summary(raw)
            if summary:
                summaries[story_id] = summary
                save_summary_cache(story_id, summary)
            else:
                debug(f"{story_id}: empty summary from {cfg['summary_model']}")
                save_miss_marker(story_id)
                failed.add(story_id)

    try:
        await asyncio.wait_for(asyncio.gather(*(one(hit) for hit in hits)),
                               timeout=HN_LLM_SECTION_BUDGET + 5)
    except asyncio.TimeoutError:
        warn("Hacker News llm budget exhausted; remaining stories show comment counts")
    return failed


async def summarize_cli(story_id: str, model: Optional[str], options: Optional[dict]) -> int:
    """`--summarize`: run one story through the llm path, bypassing every cache, and report."""
    cfg = dict(summary_config())
    if model:
        cfg['summary_model'] = model
    if options is not None:
        cfg['summary_options'] = options
    timeout = ClientTimeout(total=REQUEST_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)) as session:
        item = await fetch_hn_thread(session, story_id)
    if not item:
        print(f"no Algolia item for story {story_id}", file=sys.stderr)
        return 1
    document = flatten_hn_thread(item, cfg['thread_char_budget'])
    kept = document.split('\nComments:\n', 1)[1].count('\n')
    print(f"story:   {story_id} — {item.get('title')}")
    print(f"thread:  {len(document):,} chars; {kept} of {count_comments(item)} comments kept")
    print(f"model:   {cfg['summary_model']}  options: {json.dumps(cfg['summary_options'])}")
    started = time.monotonic()
    try:
        try:
            raw = run_llm(document, SUMMARY_INSTRUCTION, cfg, cfg['llm_timeout'] * 3, cfg['summary_options'])
        except LlmOptionRejected as exc:
            print(f"options rejected, retrying without: {exc}")
            raw = run_llm(document, SUMMARY_INSTRUCTION, cfg, cfg['llm_timeout'] * 3, {})
    except Exception as exc:
        print(f"failed after {time.monotonic() - started:.1f}s: {exc}", file=sys.stderr)
        return 1
    elapsed = time.monotonic() - started
    summary = sanitize_llm_summary(raw)
    tooltip = format_hn_tooltip(summary) if summary else ''
    over = "  (over llm_timeout)" if elapsed > cfg['llm_timeout'] else ""
    print(f"elapsed: {elapsed:.1f}s{over}")
    print(f"tooltip: {estimate_tooltip_lines(tooltip)} lines of {HN_TOOLTIP_MAX_LINES}, "
          f"{len(summary)} chars")
    print("---")
    print(summary or "(nothing usable in the reply)")
    if DEBUG:
        print("--- raw ---")
        print(raw)
    return 0 if summary else 1


# Constants
TECHMEME_URL = "https://www.techmeme.com/"
HN_URL = "https://news.ycombinator.com/"
LOBSTERS_URL = "https://lobste.rs"
HNCOMPANION_API = "https://app.hncompanion.com/api/posts/"
STLTODAY_URL = "https://www.stltoday.com"
BND_URL = "https://www.bnd.com"
STLPR_URL = "https://www.stlpr.org"
REQUEST_TIMEOUT = 10
MAX_HEADLINES = 15
MAX_TOPIC_HEADLINES = 8  # Smaller cap for the topic-interest sections
TRIM_LENGTH = 100  # Character limit for headlines

# STLToday configuration. The section shows the homepage's first STL_MAX_HEADLINES stories
# (Top, Picks, New, Editor's Pick), plus up to STL_SECTION_LIMITS from the sections listed
# there, which don't count toward the 18.
STL_MAX_HEADLINES = 18
STL_SECTION_LIMITS = {"Sports": 2, "Opinion": 2, "Business": 2}

STL_EXCLUDED_CATEGORIES = {
    "LatestVideo",
    "Partner",
    "Curated Commerce",
    "Print Ads",
    "Listen NowPodcasts",
    "InteractWith Us",
    "Local Businesses",
    "Nation & World",
    "Winning STL",
    "Shopping",
    "Life & Entertainment",
    "Community News",
}

STL_CATEGORY_ABBREVIATIONS = {
    'Opinion': 'OpEd',
    'Business': 'Biz',
    'RecommendedFor You': 'Picks',
    'Uncategorized': 'Top',
    'TheLatest': 'New',
}

# BND configuration. bnd.com's CDN drops every non-browser client (HTTP/2 reset, HTTP/1.1
# hang, robots.txt included), so the section reads Bing News' index of the site instead:
# each item's click-tracking link carries the bnd.com URL in its `url` param (Google News'
# feed only has opaque redirect ids). The query stops at /news/local because the whole site
# is mostly wire copy.
# Bing ranks by relevance unless told to sort by date, which filled most of its dozen items
# with stories past the age limit. It sometimes answers a sorted query with nothing, so the
# unsorted one is the fallback.
# Rows open the Apple News copy of the article (an Apple News+ subscription covers the
# paywall), found in Apple's public web-URL -> article index; a story News doesn't carry
# opens on bnd.com.
BND_MAX_AGE_DAYS = 7
BND_FEED = "https://www.bing.com/news/search?q=site%3Abnd.com%2Fnews%2Flocal&format=rss"
BND_FEED_BY_DATE = BND_FEED + "&count=50&qft=sortbydate%3d%221%22"
BND_TITLE_SUFFIX = " - Belleville News-Democrat"

# AIN and Business Jet Traveler have no working feed of their own; their topic rows read
# Google News' index (titles carry an outlet suffix, links are opaque redirects).
GOOGLE_NEWS_HOST = "news.google.com"


def google_news_feed(query: str, days: int) -> str:
    """A Google News search feed: the way in for sites whose own feed is blocked or broken."""
    return (f"https://{GOOGLE_NEWS_HOST}/rss/search"
            f"?q={query}+when:{days}d&hl=en-US&gl=US&ceid=US:en")


# Apple News' "open web links" index, the lookup macOS News' "Open in News" share service
# uses: SHA-256 of the article URL, truncated, picks one of a few thousand protobuf buckets
# (~0.5 MB each) listing hash -> article id. A URL's article id never changes, so hits are
# cached and only new stories (and ones News doesn't have yet) cost a bucket download.
# A click for a paywalled headline's readable copy looks its article up here too, uncached (open_readable).
APPLE_NEWS_INDEX = "https://news-assets.apple.com/owl-bucket-groups/"
APPLE_NEWS_IDS_FILE = os.path.expanduser("~/.cache/swiftbar-plugins/bnd_apple_news.json")

@dataclass
class Article:
    headline: str
    link: str
    summary: str = ''
    category: str = ''

    def with_full_link(self, base_url: str) -> 'Article':
        if not self.link.startswith('http'):
            self.link = f"{base_url}{self.link}"
        return self


async def getDOM(url):
    timeout = ClientTimeout(total=REQUEST_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)) as session:
            async with session.get(url) as response:
                response.raise_for_status()
                return BeautifulSoup(await response.text(), 'html.parser')
    except Exception as e:
        return f"--⚠️ Error fetching {url}: {e} | color=red\n"


def setup_sync_session() -> requests.Session:
    """Setup requests session with retry logic and headers"""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.5',
        'Accept-Encoding': 'gzip, deflate, br',
        'DNT': '1',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Cache-Control': 'max-age=0',
        'Referer': 'https://www.google.com/',
        'Origin': 'https://www.bnd.com',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'cross-site'
    }
    session = requests.Session()
    session.headers.update(headers)

    # A 429 is not retried: the site is asking for fewer requests, and the next run is soon
    # enough. urllib3 would still retry one that names a Retry-After unless told not to.
    retry_strategy = Retry(
        total=5,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET", "HEAD"],
        respect_retry_after_header=False
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount('https://', adapter)
    session.mount('http://', adapter)

    return session


async def fetch_and_buffer(scraper):
    buffer = StringIO()
    await scraper(buffer)
    return buffer.getvalue()


def section_header(name: str, href: str, symbol: str, color: str) -> str:
    """A section's top-level row: its SF Symbol carries the section colour, the label doesn't.

    SwiftBar keeps a coloured label coloured on the blue selection highlight, where every
    section's text measured 1.1-2.1:1 and the blues vanished; a plain label turns white like
    any menu item. `color` is SwiftBar's "light,dark" pair, each at least 3.5:1 against its
    menu (#FAFAFA by day, #161616 at night), the contrast an icon needs.
    """
    return f"{name} | href={href} sfimage={symbol} sfcolor={color}\n"


# Several feeds put the whole post in the summary (14,000 characters on one Nijholt post),
# which macOS clips into an unreadable block. Non-HN tooltips stop at the last sentence
# that fits; HN's bullet summaries have their own line budget (fit_tooltip_lines).
TOOLTIP_MAX_CHARS = 300
TOOLTIP_MIN_SENTENCE = 100  # a cut earlier than this falls back to a word boundary


def preview_text(text: str, max_chars: int = TOOLTIP_MAX_CHARS) -> str:
    """Tidy a summary and cut it at the last sentence end that fits in max_chars."""
    text = tidy_text(text)
    if len(text) <= max_chars:
        return text
    ends = [m.end() for m in re.finditer(r'[.!?…]["”’)]?(?=\s)', text[:max_chars + 1])]
    if ends and ends[-1] >= TOOLTIP_MIN_SENTENCE:
        return text[:ends[-1]]
    return cap_tooltip(text, max_chars)


def tooltip_param(summary: str, headline: str) -> str:
    """' tooltip="…"' for a summary, or '' when there is none or it only repeats the
    headline: a tooltip echoing the row tells you nothing."""
    text = preview_text(summary)
    def key(value):
        return re.sub(r'\W+', ' ', value.lower()).strip()
    if not text or key(text) == key(headline):
        return ''
    # SwiftBar escapes: backslashes first, then quotes and pipes; newlines can't appear
    # after tidy_text
    text = text.replace('\\', '\\\\').replace('"', '\\"').replace('|', '\\|')
    return f' tooltip="{text}"'


def multiline_tooltip_param(summary: str) -> str:
    """' tooltip="…"' for an AI summary, keeping its paragraphs and bullets on their own lines."""
    text = (
        format_hn_tooltip(summary)
        .replace("\\", "\\\\")  # Escape backslashes first
        .replace("\n", "\\n")   # Convert newlines to literal \n for SwiftBar
        .replace('"', '\\"')    # Escape quotes
        .replace("|", "\\|")    # Escape pipes
    )
    return f' tooltip="{text}"'


def format_headline(title, url, tags=None, summary=None, article_url=None, ai_summary=None):
    """Format headlines with full title and summary tooltip, plus the ⌥ podcast row.
    `article_url` is the article when `url` is a discussion page; `ai_summary` is a longer
    multi-paragraph summary that replaces `summary`."""
    tags_text = f"[{', '.join(tags)}] " if tags else ""
    full_title = f"{tags_text}{title}"
    tooltip = multiline_tooltip_param(ai_summary) if ai_summary else tooltip_param(summary or '', title)

    # Escape title too for any pipes or special chars
    full_title = full_title.replace('|', ' ')  # Remove pipes from display title
    full_title = full_title.replace('"', '\\"')

    return headline_row(full_title, url, article_url or url, f"{tooltip} trim=false")


def format_stl_headline(article: Article) -> str:
    """Format STLToday article for SwiftBar menu display"""
    display_headline = f"[{article.category}] {article.headline}"
    tooltip = tooltip_param(article.summary, article.headline)
    return headline_row(display_headline, article.link, article.link, tooltip)


def parse_bnd_entries(entries, cutoff: float) -> list:
    """(title, bnd.com URL) pairs from the Bing News feed, newest first.

    The index also returns section pages (/news/local/); only a story's URL has "/article".
    """
    stories = []
    for entry in entries:
        title = entry.get('title', '').removesuffix(BND_TITLE_SUFFIX).strip()
        published = entry.get('published_parsed')
        when = calendar.timegm(published) if published else 0
        if not title or when < cutoff:
            continue
        link = entry.get('link', '')
        link = parse_qs(urlsplit(link).query).get('url', [link])[0]
        if '/article' not in link:
            continue
        stories.append((when, title, link))
    stories.sort(reverse=True)
    return [(title, link) for _, title, link in stories[:MAX_HEADLINES]]


def protobuf_fields(data: bytes):
    """(field number, value) pairs of one protobuf message: an int for varints, else bytes."""
    def varint(i: int) -> tuple:
        n = shift = 0
        while True:
            byte = data[i]
            i += 1
            n |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return n, i

    i = 0
    while i < len(data):
        key, i = varint(i)
        wire = key & 7
        if wire == 0:
            value, i = varint(i)
        elif wire == 2:
            size, i = varint(i)
            value, i = data[i:i + size], i + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value, i = data[i:i + size], i + size
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield key >> 3, value


def apple_news_hash(url: str, hash_length: int, bucket_count: int) -> tuple:
    """(truncated hash, bucket) for an article URL. bnd.com article URLs are already in the
    index's canonical form (lowercase scheme and host, no query or fragment)."""
    digest = hashlib.sha256(url.encode()).digest()[:hash_length]
    return digest, int.from_bytes(digest, "little") % bucket_count


def find_apple_news_id(bucket: bytes, digest: bytes) -> Optional[str]:
    """The article id filed under `digest` in one index bucket, or None."""
    for field, entry in protobuf_fields(bucket):
        if field != 2:
            continue
        entry = dict(protobuf_fields(entry))
        if entry.get(1) == digest:
            return dict(protobuf_fields(entry[2]))[1].decode()
    return None


def lookup_apple_news_ids(urls: list) -> dict:
    """{url: Apple News article id} for the stories in Apple's index, read over the network.
    Any failure leaves out the remaining stories."""
    ids = {}
    # SECURITY: verified TLS (requests, not the ssl=False aiohttp sessions above), since the
    # index decides where a click goes.
    try:
        if urls:
            config = requests.get(APPLE_NEWS_INDEX + "currentBucketGroupConfig",
                                  timeout=REQUEST_TIMEOUT)
            config.raise_for_status()
            config = dict(protobuf_fields(dict(protobuf_fields(config.content))[1]))
            group, bucket_count, hash_length = config[1], config[2], config[3]
            for url in urls:
                digest, bucket = apple_news_hash(url, hash_length, bucket_count)
                reply = requests.get(f"{APPLE_NEWS_INDEX}{group}/index/{bucket}",
                                     timeout=REQUEST_TIMEOUT)
                reply.raise_for_status()
                if article_id := find_apple_news_id(reply.content, digest):
                    ids[url] = article_id
    except (requests.RequestException, ValueError, KeyError, IndexError):
        pass
    return ids


def apple_news_links(urls: list) -> dict:
    """{bnd.com URL: https://apple.news/<id>} for the stories Apple News carries.

    Blocking (run it in a thread). Any failure leaves the remaining stories on bnd.com.
    """
    try:
        with open(APPLE_NEWS_IDS_FILE) as f:
            known = json.load(f)
    except (OSError, ValueError):
        known = {}
    ids = {url: known[url] for url in urls if url in known}
    ids.update(lookup_apple_news_ids([url for url in urls if url not in ids]))
    try:
        # Rewritten with only the current stories' ids, so the file never grows.
        os.makedirs(os.path.dirname(APPLE_NEWS_IDS_FILE), exist_ok=True)
        with open(APPLE_NEWS_IDS_FILE, "w") as f:
            json.dump(ids, f)
    except OSError:
        pass
    return {url: f"https://apple.news/{article_id}" for url, article_id in ids.items()}


def format_stlpr_headline(article: Article, ai_summary: Optional[str] = None) -> str:
    """Format STL PR article for SwiftBar menu display. `ai_summary` replaces its own."""
    # Map long category names to concise one-word versions
    category_map = {
        "Government, Politics & Issues": "Politics",
        "News Briefs": "News",
        "Economy & Business": "Business",
        "Race, Identity & Faith": "Society",
        "Culture & History": "Culture",
        "Health, Science & Environment": "Science",
        "Sports": "Sports",
        "Arts": "Arts",
    }

    # Use mapped category if available, otherwise use original
    short_category = category_map.get(article.category, article.category)
    display_headline = f"[{short_category}] {article.headline}"
    tooltip = (multiline_tooltip_param(ai_summary) if ai_summary
               else tooltip_param(article.summary, article.headline))
    return headline_row(display_headline, article.link, article.link, tooltip)


async def fetch_service_summaries(session, story_ids, llm: bool, path: str = "hn") -> dict:
    """One batched GET to the shared hn-summaries service (docs/HN-SUMMARIES.md in nix-config).
    {} on any failure — off the tailnet, service down, or slow — so the caller falls through.
    path="lobsters" takes Lobste.rs short ids and only ever answers from the service's cache."""
    base_url = summary_config()['summary_service_url']
    if not base_url or not story_ids:
        return {}
    try:
        timeout = ClientTimeout(total=SERVICE_TOTAL_TIMEOUT[llm], connect=SERVICE_CONNECT_TIMEOUT)
        params = {'ids': ','.join(story_ids), 'llm': '1' if llm else '0'}
        async with session.get(f"{base_url}/{path}", params=params, timeout=timeout) as response:
            if response.status != 200:
                debug(f"service: HTTP {response.status}")
                return {}
            data = await response.json()
    except Exception as exc:
        debug(f"service: {exc.__class__.__name__}: {exc}")
        return {}
    found = {sid: entry['summary'] for sid, entry in data.items()
             if isinstance(entry, dict) and entry.get('summary')}
    debug(f"service: {len(found)} of {len(story_ids)} ids (llm={int(llm)})")
    return found


async def article_summaries(articles) -> dict:
    """Map article URL -> AI summary for the (url, title) pairs given. The shared service has a
    local model on m5 write them a few times a day (docs/HN-SUMMARIES.md in nix-config). Asking
    about a story it hasn't seen queues it, so a new one is left out here until the next batch.
    Kept in the local cache too, so they still show off the tailnet."""
    def cache_id(url):
        return f"article-{hashlib.sha256(url.encode()).hexdigest()}"

    wanted = {url: title for url, title in articles if previewable(url)}
    summaries = {url: text for url in wanted if (text := get_cached_summary(cache_id(url)))}
    missing = [{'url': url, 'title': title} for url, title in wanted.items() if url not in summaries]
    base_url = summary_config()['summary_service_url']
    if not missing or not base_url:
        return summaries
    try:
        timeout = ClientTimeout(total=SERVICE_TOTAL_TIMEOUT[False], connect=SERVICE_CONNECT_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session, \
                session.post(f"{base_url}/articles", json={'articles': missing}) as response:
            response.raise_for_status()
            served = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        debug(f"service: articles: {exc.__class__.__name__}: {exc}")
        return summaries
    for url, entry in served.items():
        summaries[url] = entry['summary']
        save_summary_cache(cache_id(url), entry['summary'])
    debug(f"service: {len(served)} of {len(missing)} articles")
    return summaries


async def resolve_hn_summaries(session, hits, llm: bool = False) -> dict:
    """Map story id -> discussion summary: local cache, then the shared service, then HN
    Companion; misses left out. llm=True lets the service spend on a miss (front page only)."""
    summaries = {}
    uncached_ids = []
    for hit in hits:
        story_id = hit.get('objectID')
        cached = get_cached_summary(story_id)
        if cached:
            summaries[story_id] = cached
        else:
            uncached_ids.append(story_id)

    if uncached_ids:
        served = await fetch_service_summaries(session, uncached_ids, llm)
        for sid, text in served.items():
            summaries[sid] = text
            save_summary_cache(sid, text)
        uncached_ids = [sid for sid in uncached_ids if sid not in served]

    if uncached_ids:
        companion_results = await asyncio.gather(
            *(fetch_hncompanion_summary(session, sid) for sid in uncached_ids)
        )
        for sid, condensed in zip(uncached_ids, companion_results):
            if condensed:
                summaries[sid] = condensed
                save_summary_cache(sid, condensed)

    return summaries


async def fetch_techmeme(buffer=None):
    if buffer is None:
        buffer = StringIO()
    result = await getDOM(TECHMEME_URL)
    if isinstance(result, str):
        buffer.write(result)
        return

    stories = result.select('.clus')
    buffer.write(section_header("Techmeme", TECHMEME_URL, "laptopcomputer", "#009A40,#00C853"))
    for story in stories[:MAX_HEADLINES]:
        try:
            story_link = story.select_one('.ourh')['href']
            story_title = story.select_one('.ourh').text

            # Extract the full excerpt that appears after the </strong> tag
            summary = ''
            ii_elem = story.select_one('.ii')
            if ii_elem:
                # Get the HTML string to find text after </strong> 
                ii_html = str(ii_elem)
                if '</strong>' in ii_html:
                    # Get everything after the closing </strong> tag
                    after_strong = ii_html.split('</strong>', 1)[1]
                    # Parse it to extract just the text
                    temp_soup = BeautifulSoup(after_strong, 'html.parser')
                    excerpt_text = temp_soup.get_text(separator=' ', strip=True)
                    # Clean up leading separators (nbsp, em dash, spaces, etc.)
                    excerpt_text = re.sub(r'^[\s\xa0—–\-]+', '', excerpt_text).strip()
                    if excerpt_text:
                        summary = excerpt_text

            buffer.write(format_headline(story_title, story_link, summary=summary))
        except Exception:
            continue


async def fetch_hnt(buffer=None):
    if buffer is None:
        buffer = StringIO()
    # Algolia carries points, comments and titles in one request, but it sorts front-page
    # stories by points, which floats day-old stories over rising ones. topstories.json is
    # HN's own front-page order, so the hits are re-sorted by it before taking the top rows.
    algolia_url = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=40"
    topstories_url = "https://hacker-news.firebaseio.com/v0/topstories.json"
    buffer.write(section_header("Hacker News", HN_URL, "y.square.fill", "#E25B00,#FF6600"))

    try:
        timeout = ClientTimeout(total=REQUEST_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)) as session:
            async with session.get(algolia_url) as response:
                response.raise_for_status()
                data = await response.json()

            hits = data.get("hits", [])
            try:
                async with session.get(topstories_url) as response:
                    response.raise_for_status()
                    rank = {str(story_id): i for i, story_id in enumerate(await response.json())}
                hits.sort(key=lambda hit: rank.get(hit.get("objectID"), len(rank)))
            except (aiohttp.ClientError, TimeoutError, ValueError):
                hits.sort(key=lambda hit: hit.get("points") or 0, reverse=True)  # Algolia's order
            hits = hits[:MAX_HEADLINES]

            # Layered lookup: local cache -> shared service -> HN Companion -> llm (front page only)
            summaries = await resolve_hn_summaries(session, hits, llm=True)
            failed = set()
            cfg = summary_config()
            if cfg['summaries']:
                wanted = [
                    hit for hit in hits
                    if hit.get('objectID') not in summaries
                    and (hit.get('num_comments') or 0) >= HN_LLM_MIN_COMMENTS
                    and not has_fresh_miss_marker(hit.get('objectID'))
                ]
                if wanted:
                    failed = await summarize_with_llm(session, wanted, cfg, summaries)

            for hit in hits:
                title = hit.get("title", "Untitled")
                story_id = hit.get("objectID")
                points = hit.get("points", 0)
                num_comments = hit.get("num_comments", 0)

                # Format title with upvotes and comments
                formatted_title = f"[{points}↑] {title} ({num_comments}􀌪)"

                if story_id in summaries:
                    summary = summaries[story_id]
                elif story_id in failed:
                    summary = "See HN discussion"  # the llm path ran for this story and failed
                else:
                    summary = f"{num_comments} comments"

                formatted_title_escaped = formatted_title.replace("|", " ").replace(
                    '"', '\\"'
                )

                buffer.write(headline_row(formatted_title_escaped, f"{HN_URL}item?id={story_id}",
                                          hit.get("url"), f"{multiline_tooltip_param(summary)} trim=false"))
    except Exception as e:
        buffer.write(f"-- Error fetching HN: {e} | color=red\n")

def lobsters_id(comments_url: str) -> str:
    """'12fja2' from https://lobste.rs/s/12fja2/some_title; '' for any other URL."""
    match = re.match(rf"{re.escape(LOBSTERS_URL)}/s/([a-z0-9]+)", comments_url)
    return match.group(1) if match else ''


async def lobsters_summaries(story_ids) -> dict:
    """Map Lobste.rs short id -> article summary. A local model writes them a few times a day
    for every Mac (docs/HN-SUMMARIES.md in nix-config); stories without one are left out. Kept
    in the local cache too, so they still show off the tailnet."""
    summaries = {sid: text for sid in story_ids if (text := get_cached_summary(f"lobsters-{sid}"))}
    missing = [sid for sid in story_ids if sid and sid not in summaries]
    if missing:
        async with aiohttp.ClientSession() as session:
            served = await fetch_service_summaries(session, missing, llm=False, path="lobsters")
        for sid, text in served.items():
            summaries[sid] = text
            save_summary_cache(f"lobsters-{sid}", text)
    return summaries


async def fetch_lobsters(buffer=None):
    if buffer is None:
        buffer = StringIO()
    result = await getDOM(LOBSTERS_URL)
    if isinstance(result, str):
        buffer.write(result)
        return

    stories = result.select("ol.stories > li")[:MAX_HEADLINES]
    buffer.write(section_header("Lobste.rs", LOBSTERS_URL, "l.square.fill", "#CC2200,#D52300"))

    items = []
    for story in stories:
        try:
            title_elem = story.select_one(".link > a.u-url")
            if not title_elem:
                continue
            title = title_elem.text
            url = title_elem['href']
            if not url.startswith('http'):
                url = f"{LOBSTERS_URL}{url}"  # Ask-style posts link back into lobste.rs
            tags = [tag.text for tag in story.select(".tags a")][:2]
            # The row opens the comments page, like Hacker News; the article stays the
            # preview and podcast source. Fall back to the article if the link is missing.
            comments_elem = story.select_one(".comments_label a")
            comments_url = f"{LOBSTERS_URL}{comments_elem['href']}" if comments_elem else url
            # Same "[score↑] title (comments􀌪)" shape as Hacker News, tags trailing so the
            # headline leads. The label reads "no comments" at zero.
            score_elem = story.select_one(".upvoter")
            score = score_elem.text.strip() if score_elem else "?"
            count = re.match(r"\d+", comments_elem.text.strip()) if comments_elem else None
            title = f"[{score}↑] {title} ({count.group() if count else 0}􀌪)"
            if tags:
                title += f" · {', '.join(tags)}"

            # Try to extract description if available
            summary = ''
            desc_elem = story.select_one(".description")
            if desc_elem:
                summary = clean_summary(desc_elem.text)

            items.append((title, url, comments_url, summary))
        except Exception:
            continue

    # .description is the submitter's own note and is empty for nearly every link post,
    # so show the shared AI summary, or failing that the linked article's own blurb
    ai = await lobsters_summaries([lobsters_id(comments_url) for _, _, comments_url, _ in items])
    previews = await fetch_previews(url for _, url, comments_url, summary in items
                                    if not summary and lobsters_id(comments_url) not in ai)
    for title, url, comments_url, summary in items:
        buffer.write(format_headline(title, comments_url, summary=summary or previews.get(url),
                                     article_url=url, ai_summary=ai.get(lobsters_id(comments_url))))


def is_unwanted_stl_story(headline: str, link: str) -> bool:
    """Blues hockey, photo galleries, wire copy, and the daily "front page 100 years ago"
    story."""
    return ("/collection_" in link
            # The Nation & World section is excluded, but Picks can carry its stories
            or "/nation-world/" in link
            or "/nhl/blues/" in link
            # Columnists' Blues stories sit outside /nhl/blues/; only under /sports/, so
            # that blues music still shows
            or ("/sports/" in link and re.search(r"\bBlues\b", headline) is not None)
            or re.match(r"See the .+ front page", headline) is not None)


def parse_stltoday(html: str) -> list:
    """The homepage's stories in page order, under the limits and exclusions above."""
    articles = []
    counts = {}  # stories taken per STL_SECTION_LIMITS section; None counts all the others
    for block in BeautifulSoup(html, 'html.parser').select('section.block'):
        category_elem = block.select_one('div.block-title-inner h3')
        section = category_elem.get_text(strip=True) if category_elem else 'Uncategorized'
        if section in STL_EXCLUDED_CATEGORIES:
            continue

        category = STL_CATEGORY_ABBREVIATIONS.get(section, section)
        group = section if section in STL_SECTION_LIMITS else None
        limit = STL_SECTION_LIMITS.get(section, STL_MAX_HEADLINES)

        for article_elem in block.select('article'):
            if counts.get(group, 0) >= limit:
                break
            title_elem = article_elem.select_one('.card-headline a, .tnt-headline a, .tnt-asset-link')
            if not title_elem or not title_elem.get('href'):
                continue

            summary_elem = article_elem.select_one('div.card-lead p')
            article = Article(
                headline=title_elem.get('aria-label') or title_elem.get_text(strip=True),
                link=title_elem['href'],
                summary=summary_elem.get_text(strip=True) if summary_elem else '',
                category=category
            ).with_full_link(STLTODAY_URL)

            # The Picks block repeats Top stories without their summaries; the first block a
            # story appears in keeps it
            if (is_unwanted_stl_story(article.headline, article.link)
                    or any(a.link == article.link for a in articles)):
                continue
            articles.append(article)
            counts[group] = counts.get(group, 0) + 1

    return articles


async def fetch_stltoday(buffer=None):
    if buffer is None:
        buffer = StringIO()

    buffer.write(section_header("STLToday", STLTODAY_URL, "newspaper", "#1E88E5,#1E88E5"))

    def sync_fetch_stl():
        try:
            session = setup_sync_session()
            response = session.get(STLTODAY_URL, timeout=20)
            response.raise_for_status()
            return parse_stltoday(response.text)

        except Exception as e:
            return [f"Error fetching STLToday: {e}"]

    try:
        articles = await asyncio.to_thread(sync_fetch_stl)

        if isinstance(articles, list) and articles and isinstance(articles[0], str):
            # Error message
            buffer.write(f"--⚠️ {articles[0]}\n")
        else:
            for article in articles:
                buffer.write(format_stl_headline(article))

    except Exception as e:
        buffer.write(f"--⚠️ Error fetching STLToday: {e} | color=red\n")


async def fetch_bnd(buffer=None):
    if buffer is None:
        buffer = StringIO()

    buffer.write(section_header("BND", BND_URL, "building.columns", "#1976D2,#1976D2"))

    try:
        feed = await asyncio.to_thread(feedparser.parse, BND_FEED_BY_DATE)
        if not feed.entries:
            feed = await asyncio.to_thread(feedparser.parse, BND_FEED)
        if not feed.entries:
            raise RuntimeError(feed.get('bozo_exception') or 'feed returned no entries')
        stories = parse_bnd_entries(feed.entries, time.time() - BND_MAX_AGE_DAYS * 86400)
        if not stories:
            buffer.write(f"--No stories in the last {BND_MAX_AGE_DAYS} days | color=gray\n")
        apple_news = await asyncio.to_thread(apple_news_links, [link for _, link in stories])
        for title, link in stories:
            buffer.write(format_headline(title, apple_news.get(link, link)))
    except Exception as e:
        buffer.write(f"--⚠️ Error fetching BND: {e} | color=red\n")


async def fetch_stlpr(buffer=None):
    if buffer is None:
        buffer = StringIO()

    buffer.write(section_header("STL PR", STLPR_URL, "radio", "#0D47A1,#1366E6"))

    def sync_fetch_stlpr():
        try:
            session = setup_sync_session()
            response = session.get(STLPR_URL, timeout=20)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            articles = []

            # Find all ps-promo elements (custom web component)
            promos = soup.find_all('ps-promo')

            for promo in promos:
                try:
                    # Get all links in the promo
                    links = promo.find_all('a', href=True)
                    if len(links) < 3:
                        continue

                    # Link structure:
                    # Link #0: Article link (empty text, has aria-label)
                    # Link #1: Category link (has category name as text)
                    # Link #2: Headline link (has the full headline as text)
                    category = links[1].get_text(strip=True)
                    headline = links[2].get_text(strip=True)
                    link = links[2].get('href', '')

                    if not link.startswith('http'):
                        link = f"{STLPR_URL}{link}"

                    # Get description from stripped strings
                    # Format: [Author, '/', Publication, Category, Headline, Author (again), Description]
                    # The description is the last item in the list (if it exists and is not metadata)
                    all_text = list(promo.stripped_strings)
                    summary = ''
                    if len(all_text) > 0:
                        # The description is typically the last item
                        last_item = all_text[-1]
                        # Filter out non-description items:
                        # - Category, headline
                        # - Publication names
                        # - Time durations (e.g., "4:12", "40:16")
                        # - Single-character items or forward slash
                        # - Items that appear to be author names (in one of the link texts)
                        link_texts = [link.get_text(strip=True) for link in links]
                        is_link_text = last_item in link_texts
                        is_duration = ':' in last_item and len(last_item) < 10  # e.g., "4:12"
                        is_metadata = last_item in ['/', 'St. Louis Public Radio', 'Belleville News-Democrat', 'Nebraska Public Media']

                        if (last_item != category and
                            last_item != headline and
                            not is_link_text and
                            not is_duration and
                            not is_metadata and
                            len(last_item) > 10):  # Descriptions are usually longer than 10 chars
                            summary = last_item

                    article = Article(
                        headline=headline,
                        link=link,
                        summary=summary,
                        category=category if category else 'Uncategorized'
                    )

                    articles.append(article)

                    if len(articles) >= MAX_HEADLINES:
                        break

                except Exception:
                    continue

            return articles[:MAX_HEADLINES]

        except Exception as e:
            return [f"Error fetching STL PR: {e}"]

    try:
        articles = await asyncio.to_thread(sync_fetch_stlpr)

        if isinstance(articles, list) and articles and isinstance(articles[0], str):
            # Error message
            buffer.write(f"--⚠️ {articles[0]}\n")
        else:
            ai = await article_summaries((a.link, a.headline) for a in articles)
            previews = await fetch_previews(a.link for a in articles
                                            if not a.summary and a.link not in ai)
            for row, article in enumerate(articles):
                article.summary = article.summary or previews.get(article.link, '')
                summary = ai.get(article.link, '')
                # This submenu opens 2nd from the top, where macOS would clip a full summary
                # on the first rows (see HN_TOOLTIP_MAX_LINES): those get its first paragraph
                if row < STLPR_SHORT_ROWS:
                    summary = summary.split('\n\n')[0]
                buffer.write(format_stlpr_headline(article, summary))

    except Exception as e:
        buffer.write(f"--⚠️ Error fetching STL PR: {e} | color=red\n")


@dataclass
class Topic:
    """A themed section: a handful of feeds merged newest first.

    max_age_days is what keeps a section honest — a feed that stops publishing (Stronger By
    Science went quiet for months before it was dropped) falls out instead of filling the
    section with last spring.
    """
    name: str
    home_url: str
    symbol: str          # SF Symbol for the header row
    color: str           # its "light,dark" colour pair (see section_header)
    feeds: tuple         # (url, tag) pairs, or (url, tag, cap) to hold one feed under per_feed_max,
                         # or (url, tag, cap, include) to also keep only that feed's matching titles
    max_items: int = MAX_TOPIC_HEADLINES
    max_age_days: int = 21
    per_feed_max: int = 3
    exclude: Optional[str] = None
    include: Optional[str] = None  # when set, a title must match it to be kept
    ai_summaries: bool = True      # tooltips from article_summaries, where it has one


@dataclass
class TopicItem:
    when: float          # epoch seconds, for the newest-first merge
    title: str
    link: str            # what the row opens
    tag: str
    summary: str = ''


# Illinois Answers publishes most investigations a second time in Spanish, and nothing in
# the feed marks every one (the "Spanish" category and an "-es/" URL are each missing on
# some). Two or more lowercase Spanish function words in a title is the tell. Lowercase
# only, because the English headlines are title case: "El Paso" and "UN" never match.
SPANISH_TITLE = (r"\b(?:el|la|las|los|del|una|un|de|en|con|por|para|que)\b"
                 r".*\b(?:el|la|las|los|del|una|un|de|en|con|por|para|que)\b")


# A Local Hoops title must name a local school or town AND a recruiting word. The searches
# return any story mentioning a town, so either half alone lets in crime news (Granite City)
# or other states' recruits (Belleville, Michigan, so "Belleville" alone is not local).
_LOCAL = (r"Metro[- ]?East|Southern Illinois|East St\.? Louis|Belleville (?:East|West)|O.Fallon"
          r"|Mascoutah|Edwardsville|Alton|Collinsville|Granite City|Triad|Althoff|Vashon"
          r"|SWIC|Southwestern Illinois|Blue Storm")
_RECRUIT = (r"commit|\bsign(?:s|ed|ing|ee)?\b|\boffers?\b|recruit|college choice"
            r"|letter of intent|prospect|showcase|shootout|standout|rankings?\b")
LOCAL_HOOPS = rf"(?i)^(?=.*(?:{_LOCAL}))(?=.*(?:{_RECRUIT}))"


# Flavio Copes posts about eight times a day, mostly essays and web-dev tutorials. This keeps
# the Mac, self-hosting, local-model and coding-agent posts, about one in five. The Google
# product posts and cheat sheets name the same tools, so they are dropped first.
FLAVIO_TITLES = (r"(?i)^(?!.*(?:Gemini|Google|Antigravity|cheat sheet))(?=.*\b(?:"
                 r"Mac mini|Mac Studio|macOS|Tart|SSH|Tailscale|self-hosting|"
                 r"local (?:AI|coding|models?)|Qwen\w*|open.weights?|KV cache|"
                 r"Claude Code|Codex|T3 Code|Herdr|coding agents?|AGENTS\.md|MCP|"
                 r"sandbox\w*|prompt injection)\b)")

TOPICS = (
    Topic(
        name="Illinois",
        home_url="https://capitolnewsillinois.com",
        symbol="building.columns.fill",
        color="#00838F,#00ACC1",
        feeds=(
            # Nonprofit statehouse wire: ~2-3 stories a day in the spring session, ~1.7 off
            # it. A quarter are partner reprints (SI Source, Daily Egyptian), which bring
            # most of its southern Illinois coverage
            ("https://capitolnewsillinois.com/feed/", "CNI"),
            # STL PR's Metro East tag: Ameren, St. Clair and Madison counties, a few a week
            ("https://www.stlpr.org/tags/metro-east.rss", "STL PR"),
            # Investigations, a couple a week (the former Better Government Association)
            ("https://www.illinoisanswers.org/feed/", "Answers"),
        ),
        max_items=10,
        max_age_days=10,
        per_feed_max=4,
        exclude=SPANISH_TITLE,
    ),
    Topic(
        name="Local & Agentic AI",
        home_url="https://www.latent.space",
        symbol="sparkles",
        color="#7C4DFF,#7C4DFF",
        feeds=(
            ("https://www.seangoedecke.com/rss.xml", "Goedecke"),
            ("https://lmstudio.ai/rss.xml", "LM Studio"),
            ("https://ghuntley.com/rss/", "Huntley"),
            ("https://ollama.com/blog/rss.xml", "Ollama"),
            ("https://www.latent.space/feed", "Latent Space"),
            ("https://lucumr.pocoo.org/feed.atom", "Ronacher"),
            ("https://huggingface.co/blog/feed.xml", "HF"),
            # The llms tag, not his full feed: the full feed is mostly Datasette posts
            # ("Quoting …" posts are excluded below: short quotes took both of his rows)
            ("https://simonwillison.net/tags/llms.atom", "Willison"),
            ("https://www.interconnects.ai/feed", "Interconnects"),
            ("https://magazine.sebastianraschka.com/feed", "Raschka"),
            ("https://karpathy.bearblog.dev/feed/", "Karpathy"),
            ("https://mitchellh.com/feed.xml", "Hashimoto"),
            ("https://flaviocopes.com/rss.xml", "Copes", 1, FLAVIO_TITLES),
        ),
        max_items=20,
        max_age_days=30,
        per_feed_max=2,
        # Latent Space's two recurring non-stories, and Willison's quote posts
        exclude=r"Subscriber Exclusive|not much happened|^Quoting ",
    ),
    Topic(
        name="Homelab/NixOS",
        home_url="https://www.jeffgeerling.com",
        symbol="server.rack",
        color="#607D8B,#607D8B",
        feeds=(
            ("https://www.jeffgeerling.com/blog.xml", "Geerling"),
            ("https://technotim.live/feed.xml", "Techno Tim"),
            ("https://www.home-assistant.io/atom.xml", "Home Assistant"),
            ("https://christianlempa.de/rss.xml", "Lempa"),
            ("https://www.nijho.lt/index.xml", "Nijholt"),
            ("https://blog.ktz.me/rss/", "KTZ"),
            ("https://www.apalrd.net/index.xml", "apalrd"),
            ("https://blog.tiserbox.com/atom.xml", "ibizaman"),
            ("https://frenck.dev/rss/", "Frenck"),
            ("https://vincent.bernat.ch/en/blog/atom.xml", "Bernat"),
            ("https://www.derekseaman.com/feed", "Seaman"),
            ("https://fzakaria.com/feed.xml", "Zakaria"),
            ("https://blog.thalheim.io/index.xml", "Mic92"),
            ("https://selfh.st/rss/", "selfh.st"),
            # Security advisories, releases and community projects, ~3 a week
            ("https://discourse.nixos.org/c/announcements/8.rss", "NixOS"),
        ),
        max_items=20,
        max_age_days=30,
        per_feed_max=2,
    ),
    Topic(
        name="NBA",
        home_url="https://www.espn.com/nba/",
        symbol="sportscourt",
        color="#C9082A,#DB092E",
        feeds=(
            ("https://www.espn.com/espn/rss/nba/news", "ESPN"),
            # An injury and transactions wire that often posts the same story twice
            ("https://basketball.realgm.com/rss/wiretap/0/0.xml", "RealGM", 2),
        ),
        max_age_days=7,
        per_feed_max=4,
        exclude=r"Get Your Latest NBA News",
        ai_summaries=False,  # short wire items, stale before a batch reaches them
    ),
    Topic(
        name="Local Hoops",
        home_url="https://prephoops.com/sitemap/illinois/articles",
        symbol="graduationcap",
        color="#EF6C00,#FB8C00",
        # None of the local outlets has a working feed (bnd.com and SWIC's athletics site
        # drop non-browser clients, Prep Hoops' /illinois/feed/ is a comments feed), so
        # Google News searches stand in. They match loosely: on 2026-12-16 the high school
        # one returned 68 stories, mostly Granite City crime and game recaps, and LOCAL_HOOPS
        # kept 4. Expect a few rows a month, and the SWIC one is usually empty.
        feeds=(
            (google_news_feed(quote_plus(
                'basketball (commits OR signs OR offer OR recruit) ("Metro East" OR'
                ' "East St. Louis" OR Belleville OR "O\'Fallon" OR Mascoutah OR Edwardsville'
                ' OR Alton OR Collinsville OR Althoff OR Vashon)'), 60), "HS"),
            (google_news_feed(quote_plus(
                '("Southwestern Illinois College" OR SWIC OR "Blue Storm") basketball'), 60), "SWIC"),
            (google_news_feed(quote_plus(
                'site:prephoops.com ("Metro East" OR "East St. Louis" OR Belleville OR'
                ' "O\'Fallon" OR Mascoutah OR Edwardsville OR Alton)'), 60), "Prep Hoops"),
        ),
        max_age_days=60,
        per_feed_max=5,
        include=LOCAL_HOOPS,
        exclude=r"(?i)^Photos:|football|baseball|softball|volleyball|soccer|wrestl",
        ai_summaries=False,  # every link is a Google News redirect, which can't be read
    ),
    Topic(
        name="EV / Solar",
        home_url="https://electrek.co/guides/solar-power/",
        symbol="bolt.car",
        color="#2E7D32,#2E7D32",
        feeds=(
            # The solar guide, not the main feed: that posts ~11 a day, mostly cars and gear
            ("https://electrek.co/guides/solar-power/feed/", "Electrek"),
            ("https://www.pv-magazine.com/feed/", "PV"),
            ("https://www.canarymedia.com/rss", "Canary"),
        ),
        max_age_days=7,
    ),
    Topic(
        name="Fitness 50+",
        home_url="https://peterattiamd.com",
        symbol="figure.run",
        color="#E91E63,#E91E63",
        feeds=(
            ("https://peterattiamd.com/feed/", "Attia"),
            ("https://www.physiologicallyspeaking.com/feed", "Physiology"),
            ("https://www.outsideonline.com/health/training-performance/feed/", "Outside"),
            ("https://www.barbellmedicine.com/feed/", "Barbell Med"),
        ),
        max_age_days=45,
    ),
    Topic(
        name="Business Aviation",
        home_url="https://www.universalweather.com/blog/",
        symbol="airplane",
        color="#1565C0,#1E88E5",
        feeds=(
            # Trip-planning and regulatory notes; posts a few times a month
            ("https://www.universalweather.com/blog/feed/", "Universal"),
            # The site's Blog category; its unfiltered /en/feed is mostly the same posts
            ("https://www.fastprivatejet.com/en/feed?category=d9e4be138188a738eee03c047fdc9d2029d9d937", "FPJ"),
            # International ops: airspace risk, permits, event parking
            ("https://ops.group/blog/feed/", "OPSGROUP"),
            # AIN's own feed (latest-news/feed) redirects to an HTML page, so Google News'
            # index stands in. Only the business-aviation section: site-wide is ~6 a day of
            # eVTOL, airline and defense news, plus author and category pages
            (google_news_feed("site:ainonline.com/aviation-news/business-aviation", 14), "AIN"),
            ("https://nbaa.org/feed/", "NBAA"),
        ),
        max_items=18,
        max_age_days=45,
        per_feed_max=3,
        # NBAA's award and event releases. "NBAA Welcomes …" stays: those are bill passages
        exclude=r"^NBAA (?:Bestows|Congratulates|Honors)\b|\bto Keynote\b",
    ),
)


def entry_time(entry) -> int:
    published = entry.get('published_parsed') or entry.get('updated_parsed')
    return calendar.timegm(published) if published else 0


def parse_topic_feed(url: str) -> list:
    """(when, title, summary, link) per entry, newest first. Runs in a thread: feedparser
    blocks on the network and BeautifulSoup on full-post summaries is slow."""
    # SECURITY: sanitize_html is off because a summary is only ever reduced to plain text by
    # BeautifulSoup's get_text, never rendered as HTML. The sanitizer was ~65% of the parse CPU
    # on these feeds (12 MB of full posts), and holding the GIL that long stalled the event
    # loop until in-flight preview requests timed out.
    feed = feedparser.parse(url, sanitize_html=False, resolve_relative_uris=False)
    entries = sorted(getattr(feed, 'entries', []), key=entry_time, reverse=True)
    return [(entry_time(entry), *topic_entry_text(entry), entry.get('link', '')) for entry in entries]


def topic_entry_text(entry) -> tuple:
    """(title, summary) for a topic row.

    A Google News title ends with its outlet (" - Aviation International News", sometimes
    with "| AIN" before it) and its summary is only the headline and outlet again, so the
    suffix is cut and the summary dropped; the tooltip falls back to the headline.
    """
    title = entry.get('title', 'Untitled')
    if GOOGLE_NEWS_HOST in entry.get('link', ''):
        outlet = (entry.get('source') or {}).get('title', '')
        if outlet:
            title = re.sub(rf"\s*(\|[^|]*)?-\s*{re.escape(outlet)}\s*$", '', title)
        return title.strip(), ''
    soup = BeautifulSoup(entry.get('summary', ''), 'html.parser')
    for nav in soup.find_all('nav'):  # Hugo's "Table of contents" block (Nijholt)
        (nav.find_parent('details') or nav).decompose()
    return title, clean_summary(soup.get_text(' ', strip=True))


def dedupe_topic_items(items, max_items):
    """Newest first, one row per story — the same piece often lands in two feeds and on HN."""
    seen_titles, seen_links, deduped = set(), set(), []
    for item in sorted(items, key=lambda entry: entry.when, reverse=True):
        title_key = re.sub(r'\W+', ' ', item.title.lower()).strip()
        link_key = item.link.split('?')[0].rstrip('/')
        if title_key in seen_titles or (link_key and link_key in seen_links):
            continue
        seen_titles.add(title_key)
        seen_links.add(link_key)
        deduped.append(item)
        if len(deduped) >= max_items:
            break
    return deduped


async def render_topic(topic: Topic, buffer=None):
    """Render one topic section: its feeds merged newest-first inside the recency window."""
    if buffer is None:
        buffer = StringIO()

    buffer.write(section_header(topic.name, topic.home_url, topic.symbol, topic.color))
    cutoff = time.time() - topic.max_age_days * 86400

    parsed = await asyncio.gather(
        *(asyncio.to_thread(parse_topic_feed, feed[0]) for feed in topic.feeds),
        return_exceptions=True,
    )

    items = []
    for (_, tag, *options), entries in zip(topic.feeds, parsed):
        if isinstance(entries, BaseException):
            continue  # A failing feed is skipped, not fatal
        limit = options[0] if options else topic.per_feed_max
        feed_include = options[1] if len(options) > 1 else None
        kept = 0
        # Newest first (sorted, because Google News search feeds come in relevance order)
        for when, title, summary, link in entries:
            if kept >= limit:
                break
            if topic.exclude and re.search(topic.exclude, title):
                continue
            if topic.include and not re.search(topic.include, title):
                continue
            if feed_include and not re.search(feed_include, title):
                continue
            if when < cutoff:
                break  # newest first, so the rest are older still
            items.append(TopicItem(when=when, title=title, link=link, tag=tag, summary=summary))
            kept += 1

    items = dedupe_topic_items(items, topic.max_items)
    if not items:
        buffer.write(f"--No stories in the last {topic.max_age_days} days | color=gray\n")
        return

    ai = await article_summaries((item.link, item.title) for item in items) if topic.ai_summaries else {}
    # A summary the feed cut short ("…the FAA and Japanese CAA...", OPSGROUP) counts as missing
    previews = await fetch_previews(
        item.link for item in items
        if item.link not in ai
        and (len(item.summary) < PREVIEW_SHORT_SUMMARY or item.summary.endswith(('...', '…')))
    )
    for item in items:
        summary = max((item.summary, previews.get(item.link, '')), key=len)
        buffer.write(format_headline(item.title, item.link, tags=[item.tag], summary=summary or None,
                                     ai_summary=ai.get(item.link)))


async def main():
    # ~45 topic feeds download in threads, and aiohttp resolves DNS on the same default pool
    # (CPU count + 4 threads). Preview requests queued their lookups behind the feeds and hit
    # PREVIEW_TIMEOUT: on a cold cache 18 of 41 previews arrived with the default pool, 39
    # with this one.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=64))

    # Menubar Symbol
    print("􀤦")
    print("---")

    start = time.time()
    prune_cache(PREVIEW_CACHE_DIR, PREVIEW_PRUNE_DAYS)
    prune_cache(CACHE_DIR, PREVIEW_PRUNE_DAYS)

    # Section order matters: a submenu opens level with its parent row, and macOS clips
    # tooltips that extend above the screen. Hacker News carries the tallest tooltips,
    # so it sits 6th, giving its stories enough headroom for the full summary.
    sections = await asyncio.gather(
        fetch_and_buffer(fetch_stltoday),
        fetch_and_buffer(fetch_stlpr),
        fetch_and_buffer(fetch_bnd),
        fetch_and_buffer(fetch_techmeme),
        fetch_and_buffer(fetch_lobsters),
        fetch_and_buffer(fetch_hnt),
        *(fetch_and_buffer(functools.partial(render_topic, topic)) for topic in TOPICS),
    )

    # Print each section sequentially
    for section in sections:
        print(section)

    end = time.time()
    print("---")
    print(f"Updated at {datetime.datetime.now().strftime('%I:%M %p')} (fetched in {round(end - start, 2)}s)")
    print("Refresh | refresh=true")


def parse_cli(argv):
    """SwiftBar runs the plugin with no arguments. `--summarize <id> [--model M] [-o k=v ...]`
    is the bake-off hook: one story through the llm path, no caches touched. `--podcast <url>`
    is what a ⌥ headline row runs, and `--open <url> <article>` a 􀎡 one."""
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--summarize', metavar='STORY_ID')
    parser.add_argument('--podcast', metavar='URL')
    parser.add_argument('--open', nargs=2, metavar=('URL', 'ARTICLE'))
    parser.add_argument('--model')
    parser.add_argument('-o', '--option', action='append', metavar='KEY=VALUE',
                        help='replace summary_options; "-o none" sends no options')
    args, _ = parser.parse_known_args(argv)
    options = None
    if args.option:
        options = {} if args.option == ['none'] else dict(opt.split('=', 1) for opt in args.option)
    return args, options


if __name__ == "__main__":
    cli, cli_options = parse_cli(sys.argv[1:])
    if cli.open:  # wants_readable; the top of the file handled the other clicks
        sys.exit(open_readable(cli.open[1]))
    if cli.podcast:
        sys.exit(send_to_podcast(cli.podcast))
    if cli.summarize:
        sys.exit(asyncio.run(summarize_cli(cli.summarize, cli.model, cli_options)))
    asyncio.run(main())
