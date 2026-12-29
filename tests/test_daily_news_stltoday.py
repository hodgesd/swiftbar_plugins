"""Which STLToday homepage stories daily_news_uv.2h.py shows.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_stltoday.py
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("daily_news", ROOT / "daily_news_uv.2h.py")
dn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dn)


def block(title: str, links: list) -> str:
    cards = "".join(f'<article><div class="card-headline"><a href="{link}">Story {link}</a></div></article>'
                    for link in links)
    return f'<section class="block"><div class="block-title-inner"><h3>{title}</h3></div>{cards}</section>'


def test_sports_opinion_and_business_get_two_rows_beyond_the_limit() -> None:
    html = (block("TheLatest", [f"/news/{i}" for i in range(25)])
            + block("Sports", ["/news/0", "/sports/a", "/sports/b", "/sports/c"])
            + block("Shopping", ["/shopping/a"])
            + block("Opinion", ["/opinion/a", "/opinion/b", "/opinion/c"])
            + block("Business", ["/biz/a", "/biz/b", "/biz/c"]))
    shown = [(a.category, a.link.removeprefix(dn.STLTODAY_URL)) for a in dn.parse_stltoday(html)]
    assert shown == [("New", f"/news/{i}") for i in range(18)] + [
        ("Sports", "/sports/a"), ("Sports", "/sports/b"),
        ("OpEd", "/opinion/a"), ("OpEd", "/opinion/b"), ("Biz", "/biz/a"), ("Biz", "/biz/b")]


@pytest.mark.parametrize(("headline", "path", "unwanted"), [
    ("Tynan Lawrence lights it up", "/sports/professional/nhl/blues/article_1.html", True),
    ("Worthy: Recent Blues road trip a sign", "/sports/column/lynn-worthy/article_2.html", True),
    ("December Weatherbirds", "/news/multimedia/pictures/collection_3.html", True),
    ("See the Dec. 29, 1926, front page: 1,000 St. Louisans", "/news/archives/article_4.html", True),
    ("True crime documentaries, ranked", "/life-entertainment/nation-world/movies-tv/article_7.html", True),
    ("Blues Museum plans a new stage", "/life-entertainment/local/music/article_5.html", False),
    ("As Atlantic 10 play gets ready", "/sports/college/slu/article_6.html", False),
])
def test_unwanted_story_types(headline: str, path: str, unwanted: bool) -> None:
    assert dn.is_unwanted_stl_story(headline, dn.STLTODAY_URL + path) is unwanted
