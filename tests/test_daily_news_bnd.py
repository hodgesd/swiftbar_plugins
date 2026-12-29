"""The BND section of daily_news_uv.2h.py: Bing News items -> bnd.com URLs -> Apple News ids.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with feedparser \
        --with requests pytest tests/test_daily_news_bnd.py
"""
import asyncio
import importlib.util
import time
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("daily_news", ROOT / "daily_news_uv.2h.py")
dn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dn)

ARTICLE = "https://www.bnd.com/news/local/crime/article318522397.html"


def length_delimited(field: int, payload: bytes) -> bytes:
    assert len(payload) < 128
    return bytes([field << 3 | 2, len(payload)]) + payload


def bucket(*entries: tuple) -> bytes:
    """An index bucket: field 1 is a header, each field 2 is {1: hash, 2: {1: id, 2: store}}."""
    out = bytes([1 << 3, 7])
    for digest, article_id in entries:
        target = length_delimited(1, article_id.encode()) + bytes([2 << 3, 1])
        out += length_delimited(2, length_delimited(1, digest) + length_delimited(2, target))
    return out


def test_feed_link_unwraps_to_the_bnd_url() -> None:
    link = ("http://www.bing.com/news/apiclick.aspx?ref=FexRss&aid=&tid=6b1f"
            "&url=https%3a%2f%2fwww.bnd.com%2fnews%2flocal%2fcrime%2farticle318522397.html"
            "&c=161&mkt=en-us")
    entries = [{"title": "Three in custody", "link": link, "published_parsed": time.gmtime()},
               {"title": "Metro-East News", "link": "https://www.bnd.com/news/local/",
                "published_parsed": time.gmtime()}]
    assert dn.parse_bnd_entries(entries, time.time() - 86400) == [("Three in custody", ARTICLE)]


def test_empty_sorted_feed_falls_back_to_the_unsorted_one(monkeypatch) -> None:
    story = {"title": "Three in custody", "link": ARTICLE, "published_parsed": time.gmtime()}
    feeds = {dn.BND_FEED_BY_DATE: [], dn.BND_FEED: [story]}
    monkeypatch.setattr(dn.feedparser, "parse",
                        lambda url: dn.feedparser.FeedParserDict(entries=feeds[url]))
    monkeypatch.setattr(dn, "apple_news_links", lambda urls: {})
    out = StringIO()
    asyncio.run(dn.fetch_bnd(out))
    assert "Three in custody" in out.getvalue()


def test_bucket_lookup_finds_the_article_id() -> None:
    digest, _ = dn.apple_news_hash(ARTICLE, 15, 13000)
    other, _ = dn.apple_news_hash(ARTICLE + "x", 15, 13000)
    data = bucket((other, "Aother"), (digest, "AZIxiKl-QTO67_7O4s6CCuA"))
    assert dn.find_apple_news_id(data, digest) == "AZIxiKl-QTO67_7O4s6CCuA"
    assert dn.find_apple_news_id(bucket((other, "Aother")), digest) is None


def test_bucket_number_is_the_little_endian_hash_mod_count() -> None:
    # Bucket the real index files this article under (seen live 2026-12-13).
    assert dn.apple_news_hash(ARTICLE, 15, 13000)[1] == 1241


def test_bnd_rows_get_a_podcast_row(monkeypatch) -> None:
    monkeypatch.setenv("PODCAST_INTAKE_TOKEN", "test-token")
    dn.podcast_token.cache_clear()
    try:
        for link in ("https://apple.news/AZIxiKl-QTO67_7O4s6CCuA", ARTICLE):
            _, alternate, end = dn.format_headline("BND story", link).split("\n")
            assert f'param2="{link}"' in alternate and end == ""
    finally:
        dn.podcast_token.cache_clear()
