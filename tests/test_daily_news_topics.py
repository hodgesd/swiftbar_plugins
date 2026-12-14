"""Topic-section entry handling in daily_news_uv.2h.py (Google News titles, date order).

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_topics.py
"""
import importlib.util
import time
from pathlib import Path

import feedparser

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("daily_news", ROOT / "daily_news_uv.2h.py")
dn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dn)

AIN = "Aviation International News"
GOOGLE_LINK = "https://news.google.com/rss/articles/CBMivwFBVV95cUxP?oc=5"


def google_entry(title):
    return feedparser.FeedParserDict(
        title=title,
        link=GOOGLE_LINK,
        source=feedparser.FeedParserDict(href="https://www.ainonline.com", title=AIN),
        summary=f'<a href="{GOOGLE_LINK}">{title}</a>&nbsp;&nbsp;<font color="#6f6f6f">{AIN}</font>',
    )


def test_google_news_outlet_suffix_is_cut():
    entry = google_entry(f"GAMA: Turbine-powered Aircraft Deliveries Rise in Q3 - {AIN}")
    assert dn.topic_entry_text(entry) == ("GAMA: Turbine-powered Aircraft Deliveries Rise in Q3", "")


def test_google_news_pipe_and_outlet_suffix_is_cut():
    entry = google_entry(f"Textron Aviation Hands Over 500th Citation Latitude | AIN - {AIN}")
    assert dn.topic_entry_text(entry)[0] == "Textron Aviation Hands Over 500th Citation Latitude"


def test_ordinary_feed_keeps_title_and_summary():
    entry = feedparser.FeedParserDict(
        title="Davos 2027: Where to Land and Where to Park",
        link="https://ops.group/blog/davos-2027/",
        summary="<p>Slots at LSZS and LSZH go fast once the WEF dates are set, so plan early.</p>",
    )
    title, summary = dn.topic_entry_text(entry)
    assert title == "Davos 2027: Where to Land and Where to Park"
    assert summary == "Slots at LSZS and LSZH go fast once the WEF dates are set, so plan early."


def test_entry_time_sorts_relevance_ordered_feeds_newest_first():
    older = feedparser.FeedParserDict(published_parsed=time.gmtime(1_000))
    newer = feedparser.FeedParserDict(updated_parsed=time.gmtime(2_000))
    undated = feedparser.FeedParserDict()
    ordered = sorted([older, undated, newer], key=dn.entry_time, reverse=True)
    assert ordered == [newer, older, undated]


def test_google_news_links_skip_previews():
    assert not dn.previewable(GOOGLE_LINK)

