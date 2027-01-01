"""Topic-section entry handling in daily_news_uv.2h.py (Google News titles, date order).

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_topics.py
"""
import asyncio
import importlib.util
import re
import time
from io import StringIO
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



SPANISH_TITLES = [
    "El sitio web de un candidato a la alcaldía expuso el historial de participación electoral",
    "Fugas. Incendios. Muertes: un extenso archivo revela el caos en las cárceles de condado de Illinois",
    "La cárcel del condado de Winnebago registra más incidentes con proyectiles irritantes",
    "Las normas estatales no siempre logran prevenir los suicidios en las cárceles",
    "Una agencia estatal no contabilizó decenas de muertes en las cárceles de Illinois",
    "Falta de higiene, supervisión y personal: la mayoría de las cárceles de Illinois",
]

ENGLISH_TITLES = [
    "A Cybersecurity Incident Took Down the Comptroller’s Payment System",
    "Why Doesn’t Chicago Raise Garbage Fees to Balance Its Budget? User Data Offers a Clue",
    "Illinois pension funding tops 50% for first time since 2008 financial crisis",
    "Former Saline County deputy charged with alleged Flock misuse appears before judge",
    "Owner of struggling Granite City hospital files for bankruptcy",
    "Pritzker meets El Paso officials as UN climate envoy visits Chicago",
]


def test_illinois_topic_drops_spanish_editions():
    illinois = next(topic for topic in dn.TOPICS if topic.name == "Illinois")
    for title in SPANISH_TITLES:
        assert dn.re.search(illinois.exclude, title), title
    for title in ENGLISH_TITLES:
        assert not dn.re.search(illinois.exclude, title), title


# Real Google News titles from 2026-12-16, outlet suffix already cut
LOCAL_HOOPS_KEPT = [
    "Alton’s Ryan Howard commits to SIUE basketball",
    "O’Fallon Shootout Lineup Announced",
    "Southern Illinois high school student-athletes announce their college choices",
]
LOCAL_HOOPS_DROPPED = [
    "Alton teen faces felony gun charges in Granite City shooting incident",  # not recruiting
    "Woods Scores 21 as Granite City Defeats Mascoutah 59-39",                # a game recap
    "Belleville senior Sydney Savoury, a top-10 girls basketball recruit, committed",  # Michigan
    "Updated 2027 Michigan Rankings",                                         # not local
]


def test_local_hoops_keeps_local_recruiting_titles():
    hoops = next(t for t in dn.TOPICS if t.name == "Local Hoops")
    for title in LOCAL_HOOPS_KEPT:
        assert re.search(hoops.include, title), title
    for title in LOCAL_HOOPS_DROPPED:
        assert not re.search(hoops.include, title), title


# Real titles from December 2026
FLAVIO_KEPT = [
    "How to give a coding agent its own Mac with Tart",
    "The complete Tailscale tutorial",
    "A deep dive into Qwen4-35B-A3B",
    "Which local AI models can I run with 16, 32, 48 or 64 GB of RAM?",
    "Good sandboxes beat polite prompts",
]
FLAVIO_DROPPED = [
    "Why bosses ask for initiative and then hate the result",                      # an essay
    "Linux commands: rsync",
    "Google AI Studio Build: 50 million apps and how it fits with coding agents",  # Google product
    "T3 Code commands and keyboard shortcuts cheat sheet",
]


def test_feed_include_filters_only_its_own_feed(monkeypatch):
    now = time.time()
    feeds = {
        "filtered": [(now - i, title, "", f"https://a.example/{i}")
                     for i, title in enumerate(FLAVIO_DROPPED + FLAVIO_KEPT)],
        "plain": [(now - 100, FLAVIO_DROPPED[0] + " (elsewhere)", "", "https://b.example/1")],
    }

    async def no_previews(links):
        return {}

    monkeypatch.setattr(dn, "parse_topic_feed", feeds.__getitem__)
    monkeypatch.setattr(dn, "fetch_previews", no_previews)
    topic = dn.Topic(name="Test", home_url="https://a.example", symbol="star", color="#000,#fff",
                     feeds=(("filtered", "A", len(FLAVIO_KEPT), dn.FLAVIO_TITLES), ("plain", "B")),
                     ai_summaries=False)
    buffer = StringIO()
    asyncio.run(dn.render_topic(topic, buffer))
    output = buffer.getvalue()
    for title in FLAVIO_KEPT:
        assert title in output, title
    for title in FLAVIO_DROPPED[1:]:
        assert title not in output, title
    assert output.count(FLAVIO_DROPPED[0]) == output.count(FLAVIO_DROPPED[0] + " (elsewhere)") > 0
