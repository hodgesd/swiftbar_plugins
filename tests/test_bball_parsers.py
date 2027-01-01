"""Parser tests for bball.6h.py against trimmed real pages in tests/fixtures/bball/.

Run:  uv run --with pytest --with aiohttp --with beautifulsoup4 --with truststore pytest tests/
"""
import asyncio
import importlib.util
import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "bball"

# Deterministic clock and zone: mid-season 2025-26, in St. Louis.
os.environ["BBALL_FAKE_TODAY"] = "2026-01-15"
os.environ["TZ"] = "America/Chicago"
time.tzset()

spec = importlib.util.spec_from_file_location("bball", ROOT / "bball.6h.py")
bb = importlib.util.module_from_spec(spec)
sys.modules["bball"] = bb          # dataclasses resolve string annotations via sys.modules
spec.loader.exec_module(bb)

LOCAL = ZoneInfo("America/Chicago")
CITIES = bb.DEFAULT_CONFIG["local_venue_cities"]


def read(name: str) -> str:
    return (FIX / name).read_text()


# --- helpers ---------------------------------------------------------------------------

def test_season_math():
    assert bb.season_start_year(date(2026, 10, 5)) == 2026
    assert bb.season_start_year(date(2027, 3, 1)) == 2026
    assert bb.season_slug() == "2025-26"
    assert bb.year_for_month(11) == 2025 and bb.year_for_month(2) == 2026


def test_parse_tipoff_time():
    assert bb.parse_tipoff_time("7:00PM").hour == 19
    assert bb.parse_tipoff_time("3:30 pm").hour == 15
    assert bb.parse_tipoff_time("11:30 AM").hour == 11
    assert bb.parse_tipoff_time("TBA") is None


# --- MaxPreps --------------------------------------------------------------------------

def test_maxpreps_schedule_from_contests_json():
    url = "https://www.maxpreps.com/il/belleville/belleville-east-lancers/basketball/schedule/"
    s = bb.parse_maxpreps_schedule(read("maxpreps_schedule_25-26.html"), url, CITIES)
    assert s.name == "Belleville East Lancers" and s.short == "Belleville East"
    assert s.record == "10-20" and s.streak == 1 and s.streak_type == "L"
    assert s.fetch_error is None
    assert s.rows_seen == 4 and s.rows_parsed == 3   # the placeholder contest is skipped
    home, neutral, away = s.schedule
    assert (home.date.date(), home.home_away, home.opponent) == (date(2025, 11, 24), "Home", "Ritenour")
    assert (home.result, home.score) == ("W", "68-56")
    assert home.tipoff_time == datetime(2025, 11, 24, 19, 30)
    assert home.game_url.startswith("https://www.maxpreps.com/") and "/game/" in home.game_url
    assert neutral.home_away == "Neutral" and neutral.opponent == "Jennings" and neutral.local is False
    assert away.home_away == "Away" and away.opponent == "Belleville West" and away.result == "L"


def test_maxpreps_table_fallback_when_json_shape_changes():
    url = "https://www.maxpreps.com/il/belleville/belleville-east-lancers/basketball/schedule/"
    html = read("maxpreps_schedule_25-26.html").replace('"contests": [[', '"contests": [["x",')
    s = bb.parse_maxpreps_schedule(html, url, CITIES)
    assert s.rows_parsed == 3                       # three table rows
    assert s.fetch_error is None and "shape changed" in s.warning
    g = s.schedule[0]
    assert (g.date.date(), g.opponent, g.result, g.score) == (date(2025, 11, 24), "Ritenour", "W", "68-56")
    assert g.tipoff_time == datetime(2025, 11, 24, 19, 30)
    assert g.game_url.startswith("https://www.maxpreps.com/")


def _streamed(html: str) -> str:
    """The fixture's __NEXT_DATA__ page as MaxPreps has sent it since December 2026: the same
    data in a script stream, split mid-value, with later mentions as references."""
    props = bb._next_data(bb.soup_of(html))
    stream = "11:" + json.dumps({"props": {"pageProps": props}}, separators=(",", ":"))
    stream += '\n12:{"teamContext":"$11:props:pageProps:teamContext","contests":"$11:props:pageProps:contests"}'
    half = len(stream) // 2
    return "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>" for part in (stream[:half], stream[half:]))


def test_maxpreps_streamed_page_data():
    url = "https://www.maxpreps.com/il/belleville/belleville-east-lancers/basketball/schedule/"
    old = read("maxpreps_schedule_25-26.html")
    s = bb.parse_maxpreps_schedule(_streamed(old), url, CITIES)
    assert s == bb.parse_maxpreps_schedule(old, url, CITIES) and s.record == "10-20" and s.warning is None
    rank, division, _ = bb.parse_maxpreps_rankings(_streamed(read("maxpreps_rankings_25-26.html")), "IL")
    assert (rank, division) == (208, "4A #79")


def test_maxpreps_own_tournament_is_local_and_tba_opponent():
    def team(tid, name, site):
        t = [None] * 25
        t[1], t[11], t[14] = tid, site, name
        return t
    contest = [None] * 25
    contest[0], contest[3] = [team("v", "Vashon", 2), team("x", None, 2)], False
    contest[5], contest[11], contest[21] = "Vashon Shootout", "2026-01-30T18:00:00", "Game"
    props = {"teamContext": {"data": {"schoolName": "Vashon", "teamId": "v"}}, "contests": [contest]}
    html = f'<script id="__NEXT_DATA__">{json.dumps({"props": {"pageProps": props}})}</script>'
    (g,) = bb.parse_maxpreps_schedule(html, "u", CITIES).schedule
    assert g.home_away == "Neutral" and g.local and g.opponent == "TBA"


def test_maxpreps_table_reads_away_hat():
    # Live 2026-27 markup (no __NEXT_DATA__ contests): the hat is "@" then a space, which
    # \b after "@" never matched, so every away game was read as Home.
    url = "https://www.maxpreps.com/il/mascoutah/mascoutah-indians/basketball/schedule/"
    html = """<table><tbody>
<tr><td><a href="/il/basketball/game/mascoutah-vs-ofallon/12-11-2026/?c=1"><span>12/11</span><span>7:30pm</span></a></td>
<td><a href="/il/ofallon/ofallon-panthers/basketball/"><span class="hat">@</span><span class="name">O'Fallon</span></a></td></tr>
<tr><td><a href="/il/basketball/game/cahokia-vs-mascoutah/12-15-2026/?c=2"><span>12/15</span><span>7:30pm</span></a></td>
<td><a href="/il/cahokia/cahokia-comanches/basketball/"><span class="hat">vs</span><span class="name">Cahokia</span></a></td></tr>
</tbody></table>"""
    s = bb.parse_maxpreps_schedule(html, url, CITIES)
    assert [(g.opponent, g.home_away) for g in s.schedule] == [("O'Fallon", "Away"), ("Cahokia", "Home")]
    assert "no page data" in s.warning


def test_maxpreps_rankings():
    rank, division, tooltip = bb.parse_maxpreps_rankings(read("maxpreps_rankings_25-26.html"), "IL")
    assert rank == 208
    assert division == "4A #79"
    assert tooltip == "IL# 208 | IL Div# 79 | STL# 64"


def test_maxpreps_rankings_missouri_class():
    html = ('<script id="__NEXT_DATA__">{"props": {"pageProps": {"teamContext": {"rankingsData": {"data": ['
            '{"rankingType": 1, "contextName": "Missouri", "rank": 3},'
            '{"rankingType": 4, "contextName": "Missouri Division 4", "rank": 1}]}}}}}</script>')
    assert bb.parse_maxpreps_rankings(html, "MO")[:2] == (3, "C4 #1")


def test_hs_line_shows_class_rank():
    s = bb.School(key="k", url="u", name="Belleville West Maroons", record="9-3", ranking=31, division_rank="4A #20")
    assert bb.school_line(s, "IL").split()[:3] == ["[4A", "#20]", "Belleville"]
    assert bb.school_line(bb.replace(s, division_rank=None), "IL").split()[:3] == ["[IL", "#31]", "Belleville"]


# --- ESPN ------------------------------------------------------------------------------

def test_espn_schedule_tbd_neutral_and_completed():
    data = json.loads(read("espn_schedule_139.json"))
    games, seen = bb.parse_espn_schedule(data, "139", CITIES)
    assert seen == 3 and len(games) == 3
    tbd, neutral, done = games
    # TBD games are stored at midnight Eastern: the date must not slip to the previous day.
    assert tbd.date.date() == date(2026, 11, 2) and tbd.tipoff_time is None
    assert tbd.home_away == "Home" and tbd.opponent == "Lehigh"
    assert tbd.game_url.startswith("https://www.espn.com/")
    # Neutral site outside the area: kept in the schedule, flagged not local.
    assert neutral.home_away == "Neutral" and neutral.venue and neutral.local is False
    start = datetime.fromisoformat(data["events"][1]["date"].replace("Z", "+00:00"))
    assert neutral.tipoff_time == start.astimezone(LOCAL).replace(tzinfo=None)
    # Completed game: result and score from the API, our score first.
    assert done.result in ("W", "L") and done.score and "-" in done.score
    mine = next(c for c in data["events"][2]["competitions"][0]["competitors"] if c["team"]["id"] == "139")
    assert done.score.startswith(mine["score"]["displayValue"])


def test_espn_local_neutral_is_listed():
    data = json.loads(read("espn_schedule_139.json"))
    ev = data["events"][1]
    ev["competitions"][0]["venue"] = {"fullName": "Enterprise Center", "address": {"city": "St. Louis", "state": "MO"}}
    games, _ = bb.parse_espn_schedule(data, "139", CITIES)
    assert games[1].local is True
    s = bb.School(key="espn:139", url="", schedule=games)
    assert [g.opponent for g in bb.listed_games(s)] == ["Lehigh", games[1].opponent, done_opp(data)]


def done_opp(data):
    comp = data["events"][2]["competitions"][0]
    me = next(c for c in comp["competitors"] if c["team"]["id"] == "139")
    if me["homeAway"] != "home":
        return None  # not listed; the assertion above would have failed first
    return next(c for c in comp["competitors"] if c["team"]["id"] != "139")["team"]["shortDisplayName"]


def test_espn_team():
    name, short, record, rank, url = bb.parse_espn_team(json.loads(read("espn_team_139.json")))
    assert (name, short, record, rank) == ("Saint Louis Billikens", "Saint Louis", "12-3", 24)
    assert url.endswith("/saint-louis-billikens")


# --- NET / NJCAA / Region 24 -----------------------------------------------------------

def test_net_rankings_and_through_date():
    ranks, through = bb.parse_net_rankings(read("ncaa_net.html"))
    assert ranks["Illinois"] == 12 and ranks["SIUE"] == 201
    assert through == date(2026, 4, 6)
    assert bb.net_rank_for("Saint Louis", ranks) == 88
    assert bb.net_rank_for("saint louis", ranks) == 88
    assert bb.net_rank_for("Lindenwood", ranks) is None


def test_njcaa_polls_latest_d1():
    ranks, title = bb.parse_njcaa_polls(json.loads(read("njcaa_polls.json")))
    assert "Week 14" in title
    assert ranks == {"Snow College": 1, "Vincennes University": 9}   # unranked entries dropped


def test_region24_feed():
    teams = bb.parse_region24_feed(read("region24_feed.xml"))
    swic = teams["Southwestern Illinois College"]
    # Sauk Valley (neutral), Rend Lake (won in overtime), Vincennes (home), Wabash Valley (to play)
    assert [(g.home_away, g.opponent, g.result, g.score) for g in swic] == [
        ("Neutral", "Sauk Valley Community College", "W", "88-71"),
        ("Away", "Rend Lake College", "W", "99-95"),
        ("Home", "Vincennes University", "W", "91-82"),
        ("Home", "Wabash Valley College", None, None)]
    assert swic[-1].tipoff_time == datetime(2027, 1, 9, 15, 0)
    assert bb.games_record(swic) == "3-0" and bb.games_record(teams["Vincennes University"]) == "0-1"
    assert bb.games_record(teams["Wabash Valley College"]) is None
    assert not any("Jamboree" in name for name in teams)
    tbd = teams["McKendree University"][0]
    assert tbd.tipoff_time is None and tbd.date == datetime(2026, 10, 25)


def test_region24_rival_keeps_its_cache_key_and_reports_errors():
    teams = bb.parse_region24_feed(read("region24_feed.xml"))
    s = bb.region24_rival("Vincennes University", teams, None)
    assert (s.key, s.name, len(s.schedule), s.healthy) == ("vincennes", "Vincennes", 1, True)
    s = bb.region24_rival("John A. Logan College", {}, "HTTP 202")
    assert s.key == "r24:John A. Logan College" and s.fetch_error == "schedule: HTTP 202"


def test_poll_rank_ignores_punctuation():
    ranks = {"John A Logan College": 19, "Vincennes University": 9}
    assert bb.poll_rank("John A. Logan College", ranks) == 19
    assert bb.poll_rank("Southwestern Illinois College", ranks) is None
    assert bb.rival_name("John A. Logan College") == "John A. Logan"


# --- SWIC / rivals ------------------------------------------------------------------

def test_swic_schedule():
    s = bb.parse_swic_schedule(read("swic_schedule.html"))
    assert s.rows_seen == 5 and s.rows_parsed == 5
    by_opp = {g.opponent: g for g in s.schedule}
    scrim = by_opp["Link Prep"]
    assert scrim.home_away == "Home" and scrim.note == "Scrimmage"
    assert scrim.date.date() == date(2025, 10, 20) and scrim.tipoff_time == datetime(2025, 10, 20, 17, 0)
    assert by_opp["Mineral Area College"].home_away == "Home"
    jam = by_opp["GRAC Jamboree"]
    assert jam.home_away == "Away" and jam.date.date() == date(2025, 10, 17)   # "Oct 17-18" -> first day
    played = by_opp["Brescia University JV"]
    assert (played.result, played.score) == ("W", "113-87")


def test_rival_games_say_at_and_skip_calendar(capsys):
    s = bb.School(key="vincennes", url="u", name="Vincennes")
    bb.print_game_line(bb.Game(date=datetime(2026, 1, 20), home_away="Away", opponent="Lake Land"), s, 2, rival=True)
    out = capsys.readouterr().out
    assert out.startswith("--TUE: at Lake Land (TBD)") and "Add to Calendar" not in out


def test_rival_final_today_is_a_result_and_next_game_follows(capsys):
    final = bb.Game(date=datetime(2026, 1, 15), home_away="Home", opponent="Olney", result="W", score="80-70")
    nxt = bb.Game(date=datetime(2026, 1, 17), home_away="Away", opponent="Lake Land")
    bb.print_rivals([bb.School(key="vincennes", url="u", name="Vincennes", schedule=[final, nxt])], "in",
                    {"max_past_games": 2})
    out = capsys.readouterr().out
    assert "--✅ Jan 15: vs Olney (W) 80-70" in out and "--SAT: at Lake Land (TBD)" in out


# --- Sidearm (D2 / D3 / NAIA) -----------------------------------------------------------

SIDEARM_URL = "https://mckbearcats.com/sports/mens-basketball/schedule/2025-26"


def test_parse_sidearm_time():
    t, tz = bb.parse_sidearm_time("7:00 PM")
    assert (t.hour, t.minute) == (19, 0) and tz == bb.CENTRAL
    assert bb.parse_sidearm_time("6 p.m.")[0].hour == 18
    assert bb.parse_sidearm_time("11:00 AM")[0].hour == 11
    assert bb.parse_sidearm_time("Noon (CT)")[0].hour == 12
    t, tz = bb.parse_sidearm_time("12 p.m. ET")
    assert t.hour == 12 and tz == bb.EASTERN
    assert bb.parse_sidearm_time("2 p.m. MDT")[1] == ZoneInfo("America/Denver")
    assert bb.parse_sidearm_time("TBA")[0] is None and bb.parse_sidearm_time("")[0] is None


def test_sidearm_completed_season():
    s = bb.parse_sidearm_schedule(read("sidearm_mckendree_25-26.html"), SIDEARM_URL, CITIES)
    assert s.record == "22-8"
    assert s.rows_seen == 7 and s.rows_parsed == 6          # the postponed game is dropped
    by_opp = {g.opponent: g for g in s.schedule}
    assert "Maryville University" not in by_opp
    exh = by_opp["Southern Illinois University"]             # "[Exhibition]" moved to the note
    assert (exh.home_away, exh.note, exh.result, exh.score) == ("Away", "Exhibition", "L", "42-83")
    home = by_opp["Hannibal-LaGrange University"]
    assert (home.home_away, home.result, home.score) == ("Home", "W", "80-39")
    assert home.date.date() == date(2025, 11, 21) and home.tipoff_time == datetime(2025, 11, 21, 19, 0)
    assert home.game_url.startswith("https://mckbearcats.com/") and home.game_url.endswith("/boxscore/19238")
    assert by_opp["Rockhurst University"].score == "95-85"   # "W, 95-85 (2OT)"
    far = by_opp["Malone University"]
    assert (far.home_away, far.venue, far.local) == ("Neutral", "Gillmor Center", False)
    glvc = by_opp["(3) University of Illinois Springfield"]  # conference tournament at UMSL
    assert (glvc.home_away, glvc.venue, glvc.local) == ("Neutral", "Mark Twain Building", True)
    assert glvc.date.date() == date(2026, 3, 6)
    assert "(2) RV William Jewell College" in by_opp           # site text has a "|" after "(2)"
    assert not any("|" in g.opponent or "|" in (g.venue or "") for g in s.schedule)
    assert {g.opponent for g in bb.listed_games(s)} == {
        "Hannibal-LaGrange University", "Rockhurst University", "(3) University of Illinois Springfield",
        "(2) RV William Jewell College"}


def test_sidearm_doubled_template_and_aria_label_times(monkeypatch):
    """UMSL repeats each row's inner blocks and only carries the time in the aria-label."""
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-10-05")
    s = bb.parse_sidearm_schedule(read("sidearm_umsl_26-27.html"), SIDEARM_URL, CITIES)
    assert s.record == "0-0" and s.rows_seen == 5 and s.rows_parsed == 5
    assert [g.opponent for g in s.schedule] == [
        "Kentucky Wesleyan", "Hannibal-LaGrange", "Upper Iowa", "Parkside", "GLVC Tournament"]
    away, lebanon, home, tbd, tourney = s.schedule
    assert away.home_away == "Away" and away.tipoff_time == datetime(2026, 11, 9, 18, 0)   # "6 p.m."
    assert (lebanon.home_away, lebanon.venue, lebanon.local) == ("Neutral", "Melvin Price Convocation Center", True)
    assert lebanon.tipoff_time == datetime(2026, 11, 20, 17, 30)
    assert home.home_away == "Home" and home.date.date() == date(2026, 12, 5) and home.tipoff_time is not None
    assert home.result is None and home.score is None and home.game_url == SIDEARM_URL
    assert tbd.tipoff_time is None
    assert tourney.date.date() == date(2027, 3, 4) and tourney.tipoff_time is None and not tourney.local
    assert [g.opponent for g in bb.listed_games(s)] == ["Hannibal-LaGrange", "Upper Iowa"]


def test_sidearm_skips_third_party_games_and_converts_tagged_zones(monkeypatch):
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-10-05")
    s = bb.parse_sidearm_schedule(read("sidearm_washu_26-27.html"), SIDEARM_URL, CITIES)
    assert s.rows_seen == 3 and s.rows_parsed == 2
    assert [g.opponent for g in s.schedule] == ["Bethany Lutheran College", "Hanover College"]   # not "Gustavus Adolphus vs. Transylvania"
    home, away_site = s.schedule
    assert home.home_away == "Home" and home.tipoff_time == datetime(2026, 11, 6, 19, 0)
    assert away_site.home_away == "Neutral" and not away_site.local
    assert away_site.tipoff_time == datetime(2026, 11, 21, 17, 0)        # "6 p.m. ET" -> Central


def test_sidearm_row_without_link_and_alumni_game(monkeypatch):
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-10-05")
    s = bb.parse_sidearm_schedule(read("sidearm_harris_stowe_26-27.html"), SIDEARM_URL, CITIES)
    alumni, opener = s.schedule
    assert (alumni.opponent, alumni.home_away, alumni.note, alumni.tipoff_time) == ("Alumni", "Home", "Exhibition", None)
    assert opener.opponent == "Brescia University (Ky.)" and opener.tipoff_time == datetime(2026, 10, 24, 18, 0)   # "6 PM"
    assert bb.season_state([s]) == ("pre", date(2026, 10, 24))           # the alumni game does not open the season


def test_sidearm_record_and_empty_page():
    assert bb.parse_sidearm_record(read("sidearm_mckendree_25-26.html")) == "22-8"
    assert bb.parse_sidearm_record("<html></html>") is None
    assert bb.parse_sidearm_schedule("<html></html>", SIDEARM_URL, CITIES).problem == "no schedule rows found"


def test_small_college_key_url_and_menu_tag():
    entry = {"name": "McKendree", "level": "D2", "base": "https://mckbearcats.com/"}
    assert bb.small_college_key(entry) == "sidearm:mckbearcats.com"
    assert bb.sidearm_schedule_url(entry["base"]) == SIDEARM_URL
    mk = lambda name, level: bb.School(key=name, url="", name=name, level=level, record="3-1")
    order = [s.name for s in bb.sort_schools([mk("WashU", "D3"), mk("Missouri Baptist", "NAIA"), mk("UMSL", "D2"), mk("McKendree", "D2")])]
    assert order == ["McKendree", "UMSL", "WashU", "Missouri Baptist"]
    assert bb.school_line(mk("WashU", "D3"), "").startswith("[D3]       WashU")
    assert bb.school_line(bb.School(key="k", url="", name="Illinois"), "").startswith("[  -  ]    Illinois")
    assert {e["level"] for e in bb.DEFAULT_CONFIG["small_colleges"]} == {"D2", "D3", "NAIA"}


def test_small_college_poll_tables():
    d2, through = bb.parse_poll_table(read("poll_nabc_d2.html"))
    assert through == date(2026, 12, 20) and len(d2) == 25
    assert (d2["Gannon"], d2["Nova Southeastern"], d2["DBU"], d2["Rollins"]) == (1, 4, 12, 25)
    assert bb.parse_poll_table("<html></html>") == ({}, None)


def test_small_college_rank_tries_the_polls_spellings():
    umsl = next(e for e in bb.DEFAULT_CONFIG["small_colleges"] if e["name"] == "UMSL")
    assert bb.small_college_rank(umsl, {"Missouri\u2013St. Louis": 8}) == 8
    assert bb.small_college_rank(umsl, {"Missouri Western": 11}) is None


def test_last_seasons_poll_is_dropped(monkeypatch):
    async def page(session, url, **kw):
        return read("poll_nabc_d2.html"), None
    monkeypatch.setattr(bb, "fetch", page)
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2027-01-01")
    ranks, note = asyncio.run(bb.fetch_small_college_poll(None, "D2"))
    assert ranks["Rollins"] == 25 and note is None
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2027-11-10")
    assert asyncio.run(bb.fetch_small_college_poll(None, "D2")) == ({}, "D2 poll: last season's (Dec 20)")


def test_site_menu_rank_and_how_it_is_shown():
    rank = lambda nav: bb.parse_sidearm_site_rank(bb.soup_of(nav))
    women = '<a href="/sports/womens-basketball">#19/20 Basketball</a>'
    assert rank(women + '<a href="/sports/mens-basketball">#3 Basketball</a>') == 3
    assert rank('<a href="/sports/mens-basketball">#12/9 Basketball</a>') == 12
    assert rank(women + '<a href="/sports/mens-basketball">Basketball</a>') is None
    washu = bb.School(key="w", url="", name="WashU", level="D3", ranking=3, record="9-0")
    plain = bb.School(key="p", url="", name="WashU", level="D3", record="9-0")
    assert bb.rank_tag(washu) == "D3 #3" and bb.rank_tag(plain) == ""
    assert bb.school_line(washu, "").startswith("[D3 #3]    WashU")
    assert bb.school_line(washu, "").index("(") == bb.school_line(plain, "").index("(")
    assert "On the school's site: #3" in bb.school_tooltip(washu, "")
    assert "NABC poll #25" in bb.school_tooltip(bb.replace(washu, level="D2", ranking=25), "")


def test_site_rank_waits_for_a_result():
    nav = '<a href="/sports/mens-basketball">#3 Basketball</a>'
    page = read("sidearm_mckendree_25-26.html")
    assert bb.parse_sidearm_schedule(nav + page, SIDEARM_URL, CITIES).ranking == 3
    unplayed = page.replace("sidearm-schedule-game-completed", "")
    assert bb.parse_sidearm_schedule(nav + unplayed, SIDEARM_URL, CITIES).ranking is None


# --- season state / display helpers -----------------------------------------------------

def test_season_state_ignores_exhibitions():
    g = lambda d, note=None: bb.Game(date=datetime(d.year, d.month, d.day), home_away="Home", opponent="X", note=note)
    s = bb.School(key="k", url="", schedule=[g(date(2026, 1, 20)), g(date(2026, 3, 1))])
    assert bb.season_state([s]) == ("in", None)
    s = bb.School(key="k", url="", schedule=[g(date(2026, 1, 18), "Scrimmage"), g(date(2026, 2, 10))])
    assert bb.season_state([s]) == ("pre", date(2026, 2, 10))
    s = bb.School(key="k", url="", schedule=[g(date(2025, 12, 1))])
    assert bb.season_state([s]) == ("over", None)


def test_health_problem_messages():
    assert bb.School(key="k", url="").problem == "no schedule rows found"
    assert bb.School(key="k", url="", rows_seen=5).problem == "0 of 5 rows parsed (layout changed?)"
    assert bb.School(key="k", url="", rows_seen=5, rows_parsed=5).problem is None
    assert bb.School(key="k", url="", fetch_error="HTTP 403").problem == "HTTP 403"


def test_cache_roundtrip():
    g = bb.Game(date=datetime(2026, 1, 20), home_away="Home", opponent="X", tipoff_time=datetime(2026, 1, 20, 19, 0))
    s = bb.School(key="k", url="u", name="N", schedule=[g], rows_seen=1, rows_parsed=1,
                  last_successful_update=datetime(2026, 1, 15, 8, 0))
    back = bb.school_from_dict(json.loads(json.dumps(bb.school_to_dict(s))))
    assert back == s
    failed = bb.School(key="k", url="u", fetch_error="Timeout")
    replaced = bb.apply_cache(failed, {"k": back})
    assert replaced.schedule == [g] and replaced.stale_since == datetime(2026, 1, 15, 8, 0)
    assert replaced.fetch_error == "Timeout"


# --- --today (spoken summary) ------------------------------------------------------------

def _school(short: str, *games: "bb.Game", **kw) -> "bb.School":
    return bb.School(key=short.lower(), url="", short=short, schedule=list(games), **kw)


def _game(day: int, home_away: str, opponent: str, hhmm: str | None = None, **kw) -> "bb.Game":
    d = datetime(2026, 1, day)
    t = datetime.strptime(f"2026-01-{day:02d} {hhmm}", "%Y-%m-%d %H:%M") if hhmm else None
    return bb.Game(date=d, home_away=home_away, opponent=opponent, tipoff_time=t, **kw)


def test_today_text_lists_todays_games_in_tip_order():
    swic = _school("SWIC", _game(15, "Home", "Lincoln Land", "19:30"))
    mck = _school("McKendree", _game(15, "Home", "Quincy", "17:00"), _game(17, "Home", "Drury", "15:00"))
    text = bb.today_text([swic, mck])
    assert text == ("2 local games today. McKendree hosts Quincy at 5 PM. "
                    "SWIC hosts Lincoln Land at 7:30 PM.")


def test_today_text_skips_away_games_and_names_the_next_one():
    swic = _school("SWIC", _game(15, "Away", "Lake Land", "19:00"), _game(17, "Home", "Lake Land"))
    assert bb.today_text([swic]) == ("No local games today. "
                                     "Next up: SWIC hosts Lake Land Saturday, time to be announced.")


def test_today_text_reports_a_finished_game_and_stale_sources():
    east = _school("Belleville East", _game(15, "Home", "O'Fallon", "16:00", result="W", score="61-55"),
                   fetch_error="timeout")
    assert bb.today_text([east]) == ("One local game today. Belleville East beat O'Fallon, 61-55. "
                                     "1 schedule could not be refreshed and may be out of date.")


def test_today_text_off_season():
    assert bb.today_text([_school("SWIC")]) == "No local games today."


def test_week_text_dates_each_game_and_stops_after_seven_days():
    swic = _school("SWIC", _game(15, "Home", "Lincoln Land", "19:30"), _game(17, "Home", "Lake Land", "15:00"),
                   _game(22, "Home", "Kaskaskia", "19:00"))
    assert bb.week_text([swic], []) == (
        "Today is Thursday, January 15, 2026. Local basketball games in the next 7 days:\n"
        "Thu Jan 15: SWIC hosts Lincoln Land at 7:30 PM.\n"
        "Sat Jan 17: SWIC hosts Lake Land at 3 PM.")


def test_week_text_with_no_games():
    assert bb.week_text([_school("SWIC")], []).endswith("in the next 7 days:\nNone.")


def test_week_text_adds_the_next_game_for_teams_idle_this_week():
    swic = _school("SWIC", _game(15, "Home", "Lincoln Land", "19:30"), _game(31, "Home", "Kaskaskia", "15:00"))
    mck = _school("McKendree", _game(28, "Home", "Drury", "19:00"), _game(30, "Home", "Quincy", "19:00"))
    assert bb.week_text([swic, mck], []) == (
        "Today is Thursday, January 15, 2026. Local basketball games in the next 7 days:\n"
        "Thu Jan 15: SWIC hosts Lincoln Land at 7:30 PM.\n"
        "Next home or nearby game for teams with none in the next 7 days (a team can also appear above as a visitor):\n"
        "Wed Jan 28: McKendree hosts Drury at 7 PM.")


# --- St. Louis arenas ----------------------------------------------------------------------

def _event(event_id: str, venue_id: str, away: str, home: str, neutral: bool = True, home_id: str = "142",
           rank: int = 99, when: str = "2026-01-19T00:30Z", status: str = "STATUS_SCHEDULED") -> dict:
    """Shaped like an ESPN scoreboard event (Illinois at Missouri, 2026-12-20)."""
    return {"id": event_id, "date": when, "competitions": [{
        "neutralSite": neutral, "venue": {"id": venue_id, "fullName": "Enterprise Center"},
        "status": {"type": {"name": status, "completed": False}},
        "competitors": [
            {"homeAway": "home", "score": "0", "team": {"id": home_id, "shortDisplayName": home}, "curatedRank": {"current": 99}},
            {"homeAway": "away", "score": "0", "team": {"id": "1", "shortDisplayName": away}, "curatedRank": {"current": rank}},
        ]}]}


ARENAS = bb.DEFAULT_CONFIG["arenas"]


def test_arena_games_any_teams_but_not_tracked_home_games():
    data = {"events": [
        _event("1", "1839", "Kansas", "Missouri", rank=4),
        _event("2", "9999", "Duke", "UNC"),
        _event("3", "1947", "Dayton", "Saint Louis", neutral=False, home_id="139"),
        _event("4", "1839", "Drake", "Bradley", status="STATUS_POSTPONED"),
        {"id": "5", "date": "2026-01-19T00:30Z", "competitions": None},
        _event("6", "1839", "Drake", None),
    ]}
    (s,) = bb.parse_arena_games(data, ARENAS, {"139"})
    g = s.schedule[0]
    assert (s.key, s.short, g.opponent, g.venue) == ("arena:1", "#4 Kansas", "Missouri", "Enterprise Center")
    assert g.tipoff_time == datetime(2026, 1, 18, 18, 30) and bb.listed_games(s) == [g]


def test_arena_game_already_listed_by_a_tracked_team_appears_once(capsys):
    arena = bb.parse_arena_games({"events": [_event("1", "1839", "Illinois", "Missouri")]}, ARENAS, set())
    illinois = _school("Illinois", _game(18, "Neutral", "Missouri", "18:30", venue="Enterprise Center",
                                         game_url="https://www.espn.com/mens-college-basketball/game/_/gameId/1/illinois-missouri"))
    assert bb.with_arena_games([illinois], arena) == [illinois]
    assert bb.with_arena_games([], arena) == arena
    bb.print_big_games(arena)
    bb.print_next_up([illinois], 5, arena)
    out = capsys.readouterr().out
    assert "Illinois vs Missouri · Enterprise Center" in out and "NEXT UP" not in out


def test_stale_team_schedule_yields_to_the_scoreboard():
    arena = bb.parse_arena_games({"events": [_event("1", "1839", "Illinois", "Missouri")]}, ARENAS, set())
    game = _game(18, "Neutral", "Missouri", "12:00", game_url="https://www.espn.com/x/_/gameId/1/illinois-missouri")
    other = _game(20, "Home", "Iowa")
    merged = bb.with_arena_games([_school("Illinois", game, other, fetch_error="Timeout")], arena)
    assert merged[0].schedule == [other] and merged[0].fetch_error and merged[1:] == arena


def test_week_text_names_only_the_next_arena_game():
    events = [_event(str(i), "1839", f"Team{i}", "Drake", when=f"2026-03-0{i}T18:00Z") for i in (5, 6, 7)]
    arena = bb.parse_arena_games({"events": events}, ARENAS, set())
    # Named even when the visitor is a tracked team that also plays this week.
    team5 = _school("Team5", _game(16, "Home", "Iowa"), bb.Game(
        date=datetime(2026, 3, 5), home_away="Neutral", opponent="Drake", game_url=arena[0].schedule[0].game_url))
    for schools in ([], [team5]):
        text = bb.week_text(schools, arena)
        assert text.count("Team5 plays Drake") == 1 and "Team6" not in text


def test_no_big_games_note_only_after_a_clean_empty_scan():
    arena = bb.parse_arena_games({"events": [_event("1", "1839", "Kansas", "Missouri")]}, ARENAS, set())
    failed = bb.School(key="arenas", url="", fetch_error="scan incomplete (Timeout)")
    assert bb.no_big_games_note([], bb.DEFAULT_CONFIG) == ["No big games in St. Louis through Mar 15"]
    assert not any(bb.no_big_games_note(a, bb.DEFAULT_CONFIG) for a in (arena, [failed]))
    assert bb.no_big_games_note([], {"arenas": []}) == []


def test_menu_state_counts_an_arena_game_after_the_season():
    arena = bb.parse_arena_games({"events": [_event("1", "1839", "Kansas", "Missouri")]}, ARENAS, set())
    assert bb.menu_state([], []) == ("over", None) and bb.menu_state([], arena) == ("in", None)


def _arena_runner(monkeypatch, tmp_path, state: dict):
    """run() -> (school keys, days asked for), against a fake ESPN and clock driven by `state`."""
    monkeypatch.delenv("BBALL_NO_CACHE", raising=False)
    monkeypatch.setattr(bb, "ARENA_CACHE_FILE", tmp_path / "arenas.json")
    monkeypatch.setattr(bb, "now_local", lambda: state["now"])
    monkeypatch.setattr(bb, "today", lambda: state["now"].date())
    asked: list[str] = []

    async def fake_fetch(session, url, *, want_json=False):
        day = url[-8:]
        asked.append(day)
        state["active"] = state.get("active", 0) + 1
        state["peak"] = max(state.get("peak", 0), state["active"])
        await bb.asyncio.sleep(0)
        state["active"] -= 1
        if day in state.get("down", ()) or state.get("down") == "all":
            return {}, "Timeout"
        return {"events": state["events"].get(day, [])}, None

    monkeypatch.setattr(bb, "fetch", fake_fetch)

    def run() -> tuple[list[str], list[str]]:
        asked.clear()
        return [s.key for s in bb.asyncio.run(bb.process_arenas(None, bb.DEFAULT_CONFIG))], list(asked)

    return run


def test_arena_scan_runs_once_per_calendar_day(monkeypatch, tmp_path):
    state = {"now": datetime(2026, 1, 15, 7, 0), "events": {"20260118": [_event("1", "1839", "Kansas", "Missouri")]}}
    run = _arena_runner(monkeypatch, tmp_path, state)
    keys, asked = run()
    assert keys == ["arena:1"] and len(asked) == 60
    assert state["peak"] == bb.FETCH_LIMIT_PER_HOST   # queued days must not burn their timeout
    # A refresh later that day reads only today, and what it finds survives a failed one.
    state["now"] = datetime(2026, 1, 15, 14, 0)
    state["events"]["20260115"] = [_event("2", "1947", "Drake", "Bradley", when="2026-01-15T20:00Z")]
    assert run() == (["arena:2", "arena:1"], ["20260115"])
    state["down"] = "all"
    assert run() == (["arena:2", "arena:1", "arenas"], ["20260115"])
    # Early the next morning is a new day: scan again so the 60th day is covered.
    state.update(now=datetime(2026, 1, 16, 2, 0), down=())
    assert len(run()[1]) == 60


def test_arena_scan_keeps_what_it_got_and_gives_up_in_an_outage(monkeypatch, tmp_path):
    state = {"now": datetime(2026, 1, 15, 7, 0), "down": ["20260116"],
             "events": {"20260118": [_event("1", "1839", "Kansas", "Missouri")]}}
    run = _arena_runner(monkeypatch, tmp_path, state)
    assert run()[0] == ["arena:1", "arenas"]
    state["down"] = "all"
    keys, asked = run()   # incomplete, so it scans again, but not 60 dead requests
    assert keys == ["arena:1", "arenas"] and len(asked) < 10


def test_next_up_puts_each_teams_rank_in_front_of_its_name(capsys, monkeypatch):
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-01-15")
    swic = bb.School(key="swic", url="", name="SWIC", ranking=9,
                     schedule=[_game(15, "Home", "Vincennes University", "19:30")])
    vincennes = bb.School(key="vincennes", url="", name="Vincennes", ranking=2)
    hs = bb.School(key="https://www.maxpreps.com/il/x/", url="", short="Belleville West", ranking=31,
                   division_rank="4A #20", schedule=[_game(16, "Home", "Mascoutah", "19:00")])
    unranked_hs = bb.replace(hs, short="O'Fallon", division_rank=None,
                             schedule=[_game(17, "Home", "Collinsville", "19:00")])
    bb.print_next_up([swic, hs, unranked_hs], 5, [], [vincennes])
    rows = [line.split(" | ")[0] for line in capsys.readouterr().out.splitlines() if "alternate=true" not in line]
    assert rows[2].endswith("#2 Vincennes University at #9 SWIC")
    assert rows[3].endswith("Mascoutah at 4A #20 Belleville West")
    assert rows[4].endswith("Collinsville at O'Fallon")   # a state rank is not shown


# --- Standout players --------------------------------------------------------------------

PLAYERS = [
    {"name": "J'Dyn Lloyd", "school": "Belleville West", "class": 2026, "rank": "IL #3 (247Sports)", "commit": "Missouri State"},
    {"name": "Ryan Howard Jr.", "school": "Alton", "class": 2027, "rank": "IL #10 (Sun-Times)"},
    {"name": "Al Second", "school": "Alton", "class": 2028, "rank": "IL #20 (Sun-Times)"},
    {"name": "Bo Third", "school": "Alton", "class": 2028, "rank": "IL #30 (Sun-Times)"},
    {"name": "Old Grad", "school": "Belleville West", "class": 2025, "rank": "IL #1 (247Sports)"},
]


def test_players_are_starred_next_to_their_team(capsys, monkeypatch):
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-01-15")
    west = bb.School(key="https://www.maxpreps.com/il/x/", url="", name="Belleville West Maroons", short="Belleville West",
                     division_rank="4A #20", schedule=[_game(10, "Home", "Alton", "19:00"), _game(16, "Home", "Alton", "19:00")])
    college = bb.School(key="swic", url="", name="SWIC", schedule=[_game(17, "Home", "Alton", "19:00")])
    bb.print_next_up([west, college], 5, [], players=PLAYERS)
    row, calendar, college_row = capsys.readouterr().out.splitlines()[2:5]
    assert "Alton (★Howard, Second +1) at 4A #20 Belleville West (★Lloyd) |" in row   # the graduate is gone
    assert "Alton: Ryan Howard Jr. '27 · IL #10 (Sun-Times); " in row
    assert "Belleville West: J'Dyn Lloyd '26 · IL #3 (247Sports) · Missouri State commit" in row
    assert "alternate=true" in calendar and "★" not in unquote(calendar.split("sentence=")[1])
    assert "★" not in college_row

    bb.print_section([west], "IL", "HS", "in", {"max_past_games": 2, "players": PLAYERS})
    rows = [line.split(" | ")[0] for line in capsys.readouterr().out.splitlines() if "alternate=true" not in line]
    assert rows[3] == "--★ J'Dyn Lloyd '26 · IL #3 (247Sports) · Missouri State commit"
    assert "★" not in rows[5]                                    # a past game
    assert rows[6] == "--TOMORROW: Alton (★Howard, Second +1) @ 1900"


def test_check_names_players_whose_school_matches_nothing():
    west = bb.School(key="https://www.maxpreps.com/il/x/", url="", short="Belleville West", schedule=[_game(16, "Away", "Alton", "19:00")])
    assert bb.unmatched_players([west], PLAYERS) == []
    typo = [{"name": "A B", "school": "Altoon", "class": 2027}]
    assert bb.unmatched_players([west], typo) == ["A B: no team or opponent is named 'Altoon'"]


def test_players_to_watch_lists_starred_games_past_next_up(capsys, monkeypatch):
    monkeypatch.setenv("BBALL_FAKE_TODAY", "2026-01-15")
    east = bb.School(key="https://www.maxpreps.com/il/x/", url="", name="Belleville East Lancers", short="Belleville East",
                     schedule=[_game(16, "Home", "Alton", "19:00"), _game(17, "Home", "Triad", "19:00"),
                               _game(20, "Home", "Alton", "19:00"), _game(23, "Home", "Belleville West", "19:00")])
    bb.print_next_up([east], 1, [], players=PLAYERS, watch_count=1)
    rows = [line.split(" | ")[0] for line in capsys.readouterr().out.splitlines() if "alternate=true" not in line]
    # NEXT UP's Alton game is not repeated, Triad has nobody listed, and one game fills the count.
    assert rows == ["---", "NEXT UP", "TOMORROW 1900  Alton (★Howard, Second +1) at Belleville East",
                    "---", "PLAYERS TO WATCH", "TUE      1900  Alton (★Howard, Second +1) at Belleville East"]
    bb.print_next_up([east], 1, [], watch_count=3)
    assert "PLAYERS TO WATCH" not in capsys.readouterr().out
