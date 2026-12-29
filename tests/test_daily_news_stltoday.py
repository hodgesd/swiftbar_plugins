"""Which STLToday homepage stories daily_news_uv.2h.py shows.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_stltoday.py
"""
import asyncio
import importlib.util
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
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


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch):
    """A stand-in stltoday.com: set `reply` to (status, body); `paths` lists what was requested."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            server.paths.append(self.path)
            status, body = server.reply
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "0")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.paths = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(dn, "STLTODAY_URL", f"http://127.0.0.1:{server.server_port}")
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(("reply", "shown"), [
    ((200, block("TheLatest", ["/news/a", "/news/b"])), "Story /news/b"),
    ((429, "Too Many Requests"), "Error fetching STLToday: 429"),
])
def test_a_run_makes_one_request(site, reply: tuple, shown: str) -> None:
    site.reply = reply
    out = StringIO()
    asyncio.run(dn.fetch_stltoday(out))
    assert shown in out.getvalue()
    assert len(site.paths) == 1


def test_article_pages_are_not_fetched_from_other_sections() -> None:
    assert not dn.previewable("https://www.stltoday.com/news/local/article_1.html")
