"""The 􀎡 paywalled headline rows and what a click on one opens, in daily_news_uv.2h.py.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_paywall.py
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("daily_news", ROOT / "daily_news_uv.2h.py")
dn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dn)

FT = "https://www.ft.com/content/058e8205-8a60-49b9-9899-e2241c17ff43"


@pytest.mark.parametrize(("url", "locked"), [
    (FT, True),
    ("https://nytimes.com/2026/12/23/business/nvidia.html", True),
    ("https://www.nytimes.com/2026/12/23/business/nvidia.html?unlocked_article_code=1.aFE&smid=url-share", False),
    ("https://www.wsj.com/politics/policy/emirati-royal-c8add0be?st=HaFMJu", False),
    ("https://www.stlpr.org/news/story", False),
    ("https://www.stltoday.com/news/local/article_1.html", False),  # subscribed
    ("https://notft.com/story", False),
    ('https://www.ft.com/content/a"b', False),
    (None, False),
])
def test_only_listed_sites_without_a_gift_code_are_locked(url: str, locked: bool) -> None:
    assert dn.is_paywalled(url) is locked


def test_locked_row_opens_through_the_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dn, "podcast_token", lambda: "test-token")
    row, podcast, _ = dn.format_headline("Musk", FT).split("\n")
    assert row == (f'-- Musk 􀎡 | bash="{dn.PLUGIN_PATH}" param1=--open param2="{FT}" '
                   f'param3="{FT}" terminal=false trim=false')
    assert podcast.startswith("-- Podcast · Musk | ")


def test_locked_discussion_row_still_opens_the_thread() -> None:
    thread = "https://news.ycombinator.com/item?id=1"
    row = dn.format_headline("Musk", thread, article_url=FT)
    assert f'param2="{thread}" param3="{FT}"' in row


@pytest.mark.parametrize(("ids", "opened"), [
    ({FT: "AbC123"}, "https://apple.news/AbC123"),
    ({}, f"https://archive.ph/newest/{FT}"),
])
def test_readable_copy_prefers_apple_news(monkeypatch: pytest.MonkeyPatch, ids: dict, opened: str) -> None:
    runs = []

    class Done:
        returncode = 0

    monkeypatch.setattr(dn, "lookup_apple_news_ids", lambda urls: ids)
    monkeypatch.setattr(dn.subprocess, "run", lambda argv, check: runs.append(argv) or Done())
    assert dn.open_readable(FT + "?syn=1#comments") == 0
    assert runs == [["/usr/bin/open", opened]]


@pytest.mark.parametrize(("url", "shift", "readable"), [
    (FT, False, True),
    (FT, True, False),
    ("https://news.ycombinator.com/item?id=1", False, False),
    ("https://news.ycombinator.com/item?id=1", True, True),
])
def test_shift_swaps_what_a_locked_row_opens(url: str, shift: bool, readable: bool) -> None:
    assert dn.wants_readable(url, FT, shift) is readable
