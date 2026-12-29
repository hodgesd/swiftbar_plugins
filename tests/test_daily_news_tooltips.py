"""Headline tooltips in daily_news_uv.2h.py: tidied, capped at a sentence, never an echo.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_tooltips.py
"""
import asyncio
import importlib.util
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("daily_news", ROOT / "daily_news_uv.2h.py")
dn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dn)


def test_full_post_summary_stops_at_the_last_sentence_that_fits() -> None:
    sentence = "Nix used to be too hard for me to write, so agents write it now. "
    text = dn.preview_text(sentence * 200)  # a whole post, as some feeds send
    assert len(text) <= dn.TOOLTIP_MAX_CHARS
    assert text.endswith("now.")


def test_tidy_text_drops_spacing_and_clutter() -> None:
    assert dn.tidy_text("firmware v2.0 . Cegłowski , Notes ( draft )") == \
        "firmware v2.0. Cegłowski, Notes (draft)"
    assert dn.tidy_text("use .NET today") == "use .NET today"
    assert dn.tidy_text("A quote. — Maciej Tags: ai , generative-ai , llms") == "A quote. — Maciej"
    assert dn.tidy_text("Footnote here. ↩︎ More.") == "Footnote here. More."
    assert dn.tidy_text("Contact: Beth Rosenberg, 860-462-1254, b@nbaa.org Washington, DC, "
                        "Dec. 18, 2026 – NBAA has presented its award to Don … Continued") == \
        "NBAA has presented its award to Don…"


def test_no_tooltip_when_it_would_only_repeat_the_headline() -> None:
    row = dn.format_headline("[92↑] Adobe Must Die (22􀌪) · video", "https://lobste.rs/s/x")
    assert "tooltip=" not in row.split("\n")[0]
    assert dn.tooltip_param("Alton's Ryan Howard Signs With SIUE", "Alton’s Ryan Howard Signs With SIUE") == ""
    assert dn.tooltip_param('He said "it hurts" | ok', "Story") == ' tooltip="He said \\"it hurts\\" \\| ok"'


def test_lead_in_paragraph_is_not_a_preview() -> None:
    html = ("<p>Send me feedback, tips, bug reports, and anything else:</p>"
            "<p>The idea was so cool that I had to build a working copy of it myself.</p>")
    assert dn.extract_meta_description(html).startswith("The idea was so cool")


def test_a_timeout_is_not_remembered_as_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = []
    monkeypatch.setattr(dn, "save_preview", lambda url, description: saved.append(url))

    class TimingOutSession:
        def get(self, *args, **kwargs):
            raise TimeoutError

    _, description = asyncio.run(
        dn._fetch_one_preview(TimingOutSession(), asyncio.Semaphore(1), "https://example.com/a"))
    assert description is None and saved == []


def test_lobsters_rows_show_the_shared_summary_and_fall_back_to_the_preview(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def story(sid: str) -> str:
        return (f'<li><div class="link"><a class="u-url" href="https://example.com/{sid}">Story {sid}</a></div>'
                f'<div class="comments_label"><a href="/s/{sid}/title">3 comments</a></div></li>')

    async def dom(url):
        return dn.BeautifulSoup(f'<ol class="stories">{story("abc123")}{story("def456")}</ol>', "html.parser")

    async def served(session, ids, llm, path="hn"):
        assert (list(ids), llm, path) == (["abc123", "def456"], False, "lobsters")
        return {"abc123": 'First "point".\n\nA | caveat.'}

    async def previews(urls):
        assert list(urls) == ["https://example.com/def456"]  # no page fetch for a summarised story
        return {"https://example.com/def456": "The article's own description."}

    monkeypatch.setattr(dn, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(dn, "getDOM", dom)
    monkeypatch.setattr(dn, "fetch_service_summaries", served)
    monkeypatch.setattr(dn, "fetch_previews", previews)
    buffer = dn.StringIO()
    asyncio.run(dn.fetch_lobsters(buffer))
    out = buffer.getvalue()
    assert 'tooltip="First \\"point\\".\\n\\nA \\| caveat."' in out
    assert 'tooltip="The article\'s own description."' in out
    assert dn.get_cached_summary("lobsters-abc123")  # still there off the tailnet


def test_article_summaries_ask_only_for_readable_uncached_stories(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked: list = []

    async def articles(request):
        asked.append((await request.json())["articles"])
        return web.json_response({"https://example.com/a": {"summary": "What A says.\n\nA caveat."}})

    async def run() -> tuple:
        app = web.Application()
        app.router.add_post("/articles", articles)
        async with TestServer(app) as server:
            base_url = str(server.make_url("/")).rstrip("/")
            monkeypatch.setattr(dn, "summary_config", lambda: {"summary_service_url": base_url})
            first = await dn.article_summaries([("https://example.com/a", "A"), ("https://example.com/b", "B"),
                                                ("https://news.google.com/rss/articles/x", "Redirect")])
        # The service is gone now, as it is off the tailnet: the cached one still shows
        return first, await dn.article_summaries([("https://example.com/a", "A"), ("https://example.com/b", "B")])

    monkeypatch.setattr(dn, "CACHE_DIR", str(tmp_path))
    first, offline = asyncio.run(run())
    assert first == offline == {"https://example.com/a": "What A says.\n\nA caveat."}
    assert asked == [[{"url": "https://example.com/a", "title": "A"}, {"url": "https://example.com/b", "title": "B"}]]


def test_topic_rows_show_the_ai_summary_and_fall_back_to_the_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    now = dn.time.time()

    def feed(url):
        return [(now, name, "", f"https://example.com/{name}") for name in ("one", "two")]

    async def ai(articles):
        assert list(articles) == [("https://example.com/one", "one"), ("https://example.com/two", "two")]
        return {"https://example.com/one": "Gist.\n\nCaveat."}

    async def previews(urls):
        assert list(urls) == ["https://example.com/two"]  # no page fetch for a summarised story
        return {"https://example.com/two": "The page's own description."}

    monkeypatch.setattr(dn, "parse_topic_feed", feed)
    monkeypatch.setattr(dn, "article_summaries", ai)
    monkeypatch.setattr(dn, "fetch_previews", previews)
    topic = dn.Topic("T", "https://example.com", "star", "#000000,#ffffff", (("https://example.com/feed", "X"),))
    buffer = dn.StringIO()
    asyncio.run(dn.render_topic(topic, buffer))
    assert 'tooltip="Gist.\\n\\nCaveat."' in buffer.getvalue()
    assert 'tooltip="The page\'s own description."' in buffer.getvalue()
