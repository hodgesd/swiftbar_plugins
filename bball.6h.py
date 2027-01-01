#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "aiohttp>=3.8.0",
#     "beautifulsoup4>=4.9.0",
#     "truststore>=0.9.0",
# ]
# ///

# <swiftbar.title>Local Basketball</swiftbar.title>
# <swiftbar.version>v4.15</swiftbar.version>
# <swiftbar.author>Derrick Hodges</swiftbar.author>
# <swiftbar.author.github>hodgesd</swiftbar.author.github>
# <swiftbar.desc>Home games, records and rankings for local high school, JUCO, D1, D2, D3 and NAIA basketball. Teams configurable via ~/.config/swiftbar-plugins/bball.json</swiftbar.desc>
# <swiftbar.dependencies>uv</swiftbar.dependencies>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>true</swiftbar.hideSwiftBar>

"""
Local Basketball — SwiftBar plugin

Sources
  High schools      MaxPreps schedule + rankings pages (the JSON embedded in them carries
                    records, ranks and the schedule with home/away/neutral flags; the HTML
                    table is the fallback, schedule only)
  Division I        ESPN site API (schedule, record, AP rank) + NCAA NET rankings page
  SWIC              swic.edu schedule table; record from the Region 24 feed
  Region 24 rivals  Vincennes plus any other Region 24 Division I team (SWIC's conference) in
                    the NJCAA DI poll; games and records from the Region 24 schedule RSS feed
                    (its web pages answer scripts with a bot challenge). Watched
                    for rank and results only: their games never reach NEXT UP or the title
  D2 / D3 / NAIA    each school's own Sidearm athletics site (schedule page rows and the
                    "Overall" record in its header); ESPN does not carry these teams.
                    Ranks: the NABC poll on ncaa.com for D2; for D3 and NAIA the
                    "#3 Basketball" a school puts in its own site menu, because
                    d3hoops.com and naia.org answer scripts with a bot challenge
  St. Louis arenas  ESPN's daily Division I scoreboards for the next 60 days, filtered to the
                    "arenas" venues, so a game between two untracked teams is still found
  NJCAA DI poll     NJCAA public GraphQL API (publishedPolls)

Config (optional)   ~/.config/swiftbar-plugins/bball.json — every key has a default; see
                    DEFAULT_CONFIG. Edit it to add or drop teams without a redeploy.
Cache               ~/.cache/swiftbar-plugins/bball_cache.json — last good data per team,
                    shown (marked stale) when a source fails.
                    bball_arenas.json beside it holds the 60-day arena scan, redone once a
                    day; other refreshes re-read only today's scoreboard.

CLI
  ./bball.6h.py            SwiftBar output
  ./bball.6h.py --check    one line per source with rows seen / games parsed; exit 1 on
                           any failure. Run this before the season starts.
  ./bball.6h.py --today    today's local games as plain sentences for the iPhone Shortcut
                           "Local games" (Run Script over SSH -> Show Result), which Siri
                           reads aloud when asked by voice and shows when tapped
  ./bball.6h.py --week     the next 7 days of local games, one dated line each, for a
                           Shortcut's Use Model action to answer a spoken question from
Env
  BBALL_FAKE_TODAY=YYYY-MM-DD   pretend it is another day (layout testing)
  BBALL_NO_CACHE=1              ignore the cache
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urljoin
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import aiohttp
import truststore
from bs4 import BeautifulSoup

# --- CONFIGURATION -------------------------------------------------------------------

CONFIG_PATH = Path(os.path.expanduser("~/.config/swiftbar-plugins/bball.json"))
_XDG_CACHE = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
CACHE_FILE = Path(_XDG_CACHE) / "swiftbar-plugins" / "bball_cache.json"
CACHE_MAX_AGE_DAYS = 14
ARENA_CACHE_FILE = CACHE_FILE.with_name("bball_arenas.json")
ARENA_SCAN_DAYS = 60
ARENA_SCAN_MAX_FAILURES = 3   # then stop asking, so an ESPN outage cannot hold up the menu

DEFAULT_CONFIG: dict[str, Any] = {
    "high_schools": [
        {"url": "https://www.maxpreps.com/il/belleville/belleville-east-lancers/basketball/schedule/"},
        {"url": "https://www.maxpreps.com/il/ofallon/ofallon-panthers/basketball/schedule/"},
        {"url": "https://www.maxpreps.com/il/mascoutah/mascoutah-indians/basketball/schedule/"},
        {"url": "https://www.maxpreps.com/il/belleville/belleville-west-maroons/basketball/schedule/"},
        {"url": "https://www.maxpreps.com/il/east-st-louis/east-st-louis-flyers/basketball/schedule/"},
        {"url": "https://www.maxpreps.com/mo/st-louis/vashon-wolverines/basketball/schedule/"},
    ],
    "colleges": [
        {"espn_id": 139, "net_name": "Saint Louis"},
        {"espn_id": 2565, "net_name": "SIUE"},
        {"espn_id": 356, "net_name": "Illinois"},
        {"espn_id": 2815, "net_name": "Lindenwood"},
    ],
    # Vincennes is not local: it is watched in REGION 24 RIVALS for its rank and results.
    "community_colleges": {"swic": True, "vincennes": True},
    # Any school whose athletics site runs on Sidearm (the schedule lives at
    # <base>/sports/mens-basketball/schedule/<season>). "level" is the tag shown in the menu;
    # "poll_names" are other spellings the D2 poll may use for the school.
    "small_colleges": [
        {"name": "McKendree", "level": "D2", "base": "https://mckbearcats.com"},
        {"name": "UMSL", "level": "D2", "base": "https://umsltritons.com",
         "poll_names": ["Missouri-St. Louis"]},
        {"name": "Maryville", "level": "D2", "base": "https://maryvillesaints.com"},
        {"name": "WashU", "level": "D3", "base": "https://washubears.com"},
        {"name": "Harris-Stowe", "level": "NAIA", "base": "https://hornetsathletics.com"},
        {"name": "Missouri Baptist", "level": "NAIA", "base": "https://mbuspartans.com"},
    ],
    # A neutral-site game is listed when its venue city (D1) or tournament name (high
    # school) contains one of these.
    "local_venue_cities": [
        "St. Louis", "Saint Louis", "St Louis", "Belleville", "O'Fallon", "Edwardsville",
        "Collinsville", "Mascoutah", "East St. Louis", "Alton", "Granite City", "St. Charles",
        "Lebanon, IL",
    ],
    # Every D1 game here is listed in BIG GAMES IN ST. LOUIS, whoever plays, except a tracked
    # team's own home games. "espn_id" is the venue id in ESPN's scoreboard JSON.
    "arenas": [
        {"name": "Chaifetz Arena", "espn_id": 1947},
        {"name": "Enterprise Center", "espn_id": 1839},
    ],
    # Ranked high school players, starred next to their team on upcoming games. Kept by hand:
    # the free lists are short and change a few times a year. List a player only for a published
    # rank, a named top-50 spot or a Division I commitment, best first within a school.
    # "school" is the name MaxPreps prints (--check reports one that matches nothing); "rank" is
    # text with its source, never compared across sources, and is within the player's class.
    "players_checked": "2026-12-29",
    "players": [
        {"name": "J'Dyn Lloyd", "school": "Belleville West", "class": 2027,
         "rank": "IL #3, US #295 (247Sports)", "commit": "Missouri State"},
        {"name": "Emurion Jackson", "school": "East St. Louis", "class": 2029, "rank": "IL #3 (Prep Hoops)"},
        {"name": "Phillip Jones", "school": "East St. Louis", "class": 2027, "rank": "IL top 50, all classes (Sun-Times)"},
        {"name": "Ryan Howard", "school": "Alton", "class": 2027, "rank": "IL #10 (Sun-Times)", "commit": "SIUE"},
        {"name": "Gavin Rahm", "school": "Wesclin", "class": 2027, "rank": "IL top 50, all classes (Sun-Times)"},
        {"name": "Brady Pettigrew", "school": "Bolingbrook", "class": 2028, "rank": "IL #1, US #12 (247Sports)"},
        {"name": "Darrius Hawkins Jr.", "school": "Homewood-Flossmoor", "class": 2028,
         "rank": "IL top 50, all classes (Sun-Times)"},
        {"name": "Jaylan Mitchell", "school": "Vashon", "class": 2027, "rank": "MO #5, US #123 (247Sports)"},
        {"name": "Jimmy McKinney III", "school": "Vashon", "class": 2027, "rank": "MO #8, US #141 (247Sports)"},
        {"name": "Leon Powell Jr.", "school": "Vashon", "class": 2027, "rank": "MO #13, US #280 (247Sports)"},
        {"name": "Keller Daugherty", "school": "Lee's Summit", "class": 2027, "rank": "MO #2, US #92 (247Sports)"},
    ],
    "max_past_games": 2,
    "next_up_count": 5,
    "players_to_watch_count": 5,
}

FETCH_TIMEOUT_SECONDS = 15
FETCH_RETRY_COUNT = 1
FETCH_LIMIT_PER_HOST = 3
OFF_SEASON_WINDOW_DAYS = 10
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

SWIC_URL = "https://www.swic.edu/students/services/student-life/athletics/mens-basketball/"
SIDEARM_SCHEDULE_PATH = "/sports/mens-basketball/schedule/{season}"
REGION24_SCHEDULE_URL = "https://www.njcaaregion24.com/sports/mbkb/{season}/schedule"   # RSS: + "?print=rss"
NCAA_NET_URL = "https://www.ncaa.com/rankings/basketball-men/d1/ncaa-mens-basketball-net-rankings"
SMALL_COLLEGE_POLLS = {   # level: (poll name, page with the Top 25 table)
    "D2": ("NABC", "https://www.ncaa.com/rankings/basketball-men/d2/nabc-coaches"),
}
ESPN_API = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
NJCAA_GRAPHQL_URL = "https://public-graphql-api.ardorsportshub.com/public/graphql"
NJCAA_TENANT_ID = "404933495157163011"
NJCAA_SPORT_ID = "2"   # basketball
NJCAA_GENDER_ID = "1"  # men
NJCAA_RANKINGS_PAGE = "https://www.njcaa.org/sports/rankings?sport=mbkb"

REGION24_NAMES = {"swic": "Southwestern Illinois College", "vincennes": "Vincennes University"}
# SWIC's conference. The feed also carries Division II teams, unlabeled.
REGION24_D1_TEAMS = (
    "John A. Logan College", "Kaskaskia College", "Lake Land College", "Lincoln Trail College",
    "Olney Central College", "Shawnee Community College", "Southwestern Illinois College",
    "Vincennes University", "Wabash Valley College",
)
# Sites publish venue-local times; everything is converted to this Mac's time zone.
EASTERN = ZoneInfo("America/New_York")
CENTRAL = ZoneInfo("America/Chicago")          # MaxPreps (IL/MO schools) and SWIC
# Sidearm schools tag a tipoff that is not in their own zone: "12 p.m. ET", "2 p.m. MDT".
TZ_TAGS = {"E": EASTERN, "C": CENTRAL, "M": ZoneInfo("America/Denver"), "P": ZoneInfo("America/Los_Angeles")}

COLOR_MUTED = "#888888"
COLOR_TODAY = "#FFA500"
COLOR_OFFSEASON = "#8E8E93"


# --- MODELS --------------------------------------------------------------------------

@dataclass
class Game:
    date: datetime                     # local calendar date (time 00:00)
    home_away: str                     # "Home" | "Away" | "Neutral"
    opponent: str
    tipoff_time: Optional[datetime] = None   # local date+time, None when TBD
    game_url: Optional[str] = None
    result: Optional[str] = None       # "W" | "L"
    score: Optional[str] = None        # "65-58", our score first
    venue: Optional[str] = None        # neutral-site venue or tournament name
    note: Optional[str] = None         # "Scrimmage", "Exhibition", ...
    local: bool = True                 # False for a neutral game outside the local area


@dataclass
class School:
    key: str
    url: str
    name: Optional[str] = None
    short: Optional[str] = None            # "Belleville East", "Illinois"
    level: Optional[str] = None            # "D2" | "D3" | "NAIA": shown before the rank, if any
    record: Optional[str] = None
    ranking: Optional[int] = None          # state rank (HS), AP rank (D1), poll rank (JUCO, D2, D3, NAIA)
    division_rank: str | None = None       # HS class rank as the menu shows it: "4A #20"
    net_rank: Optional[int] = None
    rankings_tooltip: Optional[str] = None
    streak: Optional[int] = None
    streak_type: Optional[str] = None
    schedule: list[Game] = field(default_factory=list)
    last_season_record: Optional[str] = None
    fetch_error: Optional[str] = None      # the source failed; cached data is shown instead
    warning: Optional[str] = None          # something degraded but the data is usable
    rows_seen: int = 0
    rows_parsed: int = 0
    last_successful_update: Optional[datetime] = None
    stale_since: Optional[datetime] = None

    @property
    def healthy(self) -> bool:
        return not self.fetch_error and self.rows_parsed > 0

    @property
    def problem(self) -> Optional[str]:
        if self.fetch_error:
            return self.fetch_error
        if self.rows_seen == 0:
            return "no schedule rows found"
        if self.rows_parsed == 0:
            return f"0 of {self.rows_seen} rows parsed (layout changed?)"
        return None


# --- TIME HELPERS --------------------------------------------------------------------

def today() -> date:
    fake = os.environ.get("BBALL_FAKE_TODAY")
    if fake:
        return date.fromisoformat(fake)
    return date.today()


def now_local() -> datetime:
    fake = os.environ.get("BBALL_FAKE_TODAY")
    if fake:
        return datetime.combine(date.fromisoformat(fake), datetime.now().time())
    return datetime.now()


def season_start_year(d: Optional[date] = None) -> int:
    """Basketball seasons roll over in October: Oct 2026 - Sep 2027 is the 2026-27 season."""
    d = d or today()
    return d.year if d.month >= 10 else d.year - 1


def season_slug(start_year: Optional[int] = None) -> str:
    y = season_start_year() if start_year is None else start_year
    return f"{y}-{str(y + 1)[-2:]}"


def year_for_month(month: int, start_year: Optional[int] = None) -> int:
    """Calendar year of a month inside the season (Jul-Dec -> start year, Jan-Jun -> next)."""
    y = season_start_year() if start_year is None else start_year
    return y if month >= 7 else y + 1


def to_local(dt: datetime) -> datetime:
    """Aware datetime -> naive datetime in this Mac's zone (DST-aware for that instant)."""
    return dt.astimezone().replace(tzinfo=None)


def parse_tipoff_time(time_str: str) -> Optional[datetime]:
    """'7:00PM', '7:00 pm', '3:30' (assumed PM) -> time-only datetime; None for TBA."""
    cleaned = time_str.strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    m = re.match(r"^(\d{1,2}):(\d{2})$", cleaned)
    if m:
        return datetime.strptime(f"{m.group(1)}:{m.group(2)} PM", "%I:%M %p")
    return None


def at_time(day: date, t: Optional[datetime], source_tz: ZoneInfo = CENTRAL) -> Optional[datetime]:
    """Combine a date with a venue-local time and convert to this Mac's time zone."""
    return to_local(datetime.combine(day, t.time(), tzinfo=source_tz)) if t else None


def format_relative_date(game_date: datetime) -> str:
    delta = (game_date.date() - today()).days
    if delta == 0:
        return "TODAY"
    if delta == 1:
        return "TOMORROW"
    if 2 <= delta <= 6:
        return game_date.strftime("%a").upper()
    return game_date.strftime("%b %d")


def is_local_venue(text: Optional[str], local_cities: list[str]) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(c.lower() in t for c in local_cities)


# --- CONFIG & CACHE ------------------------------------------------------------------

def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text())
            if isinstance(user, dict):
                cfg.update(user)
        except Exception:
            pass
    return cfg


def _game_to_dict(g: Game) -> dict:
    d = asdict(g)
    d["date"] = g.date.isoformat()
    d["tipoff_time"] = g.tipoff_time.isoformat() if g.tipoff_time else None
    return d


def _game_from_dict(d: dict) -> Game:
    d = dict(d)
    d["date"] = datetime.fromisoformat(d["date"])
    d["tipoff_time"] = datetime.fromisoformat(d["tipoff_time"]) if d.get("tipoff_time") else None
    return Game(**d)


def school_to_dict(s: School) -> dict:
    d = asdict(s)
    d["schedule"] = [_game_to_dict(g) for g in s.schedule]
    for k in ("last_successful_update", "stale_since"):
        d[k] = getattr(s, k).isoformat() if getattr(s, k) else None
    return d


def school_from_dict(d: dict) -> School:
    d = dict(d)
    d["schedule"] = [_game_from_dict(g) for g in d.get("schedule", [])]
    for k in ("last_successful_update", "stale_since"):
        d[k] = datetime.fromisoformat(d[k]) if d.get(k) else None
    return School(**d)


def load_cache() -> dict[str, School]:
    if os.environ.get("BBALL_NO_CACHE"):
        return {}
    try:
        payload = json.loads(CACHE_FILE.read_text())
        age = datetime.now() - datetime.fromisoformat(payload["timestamp"])
        if age > timedelta(days=CACHE_MAX_AGE_DAYS):
            return {}
        return {k: school_from_dict(v) for k, v in payload["schools"].items()}
    except Exception:
        return {}


def save_cache(schools: list[School], previous: dict[str, School]) -> None:
    """Healthy schools overwrite their cache entry; failed ones keep the old entry."""
    try:
        merged = {k: school_to_dict(v) for k, v in previous.items()}
        for s in schools:
            if s.healthy:
                merged[s.key] = school_to_dict(s)
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps({"timestamp": datetime.now().isoformat(), "schools": merged}))
    except Exception:
        pass


def apply_cache(school: School, cached: dict[str, School]) -> School:
    """Substitute the last good copy of a school whose fetch failed, marked stale."""
    if school.healthy or school.key not in cached:
        return school
    old = cached[school.key]
    old.fetch_error = school.problem
    old.stale_since = old.last_successful_update or datetime.now()
    return old


# --- FETCH ---------------------------------------------------------------------------

async def fetch(session: aiohttp.ClientSession, url: str, *, json_body: Optional[dict] = None,
                want_json: bool = False, encoding: Optional[str] = None) -> tuple[Any, Optional[str]]:
    """GET (or POST json_body) with one retry. Returns (text_or_json, error).
    `encoding` is for a source whose HTTP header does not name its charset."""
    headers = {"User-Agent": USER_AGENT}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    empty = {} if want_json else ""
    error = "Unknown error"
    for attempt in range(FETCH_RETRY_COUNT + 1):
        try:
            req = session.post(url, json=json_body, headers=headers) if json_body is not None \
                else session.get(url, headers=headers)
            async with req as response:
                if response.status == 200:
                    if want_json:
                        return await response.json(content_type=None), None
                    return await response.text(encoding=encoding), None
                error = f"HTTP {response.status}"
                backoff = 2.0 if response.status == 429 else 0.5 * (attempt + 1)
        except asyncio.TimeoutError:
            error = "Timeout"
            backoff = 0.5 * (attempt + 1)
        except Exception as e:
            error = f"{type(e).__name__}"
            backoff = 0.5 * (attempt + 1)
        if attempt < FETCH_RETRY_COUNT:
            await asyncio.sleep(backoff)
    return empty, error


def soup_of(html: str) -> BeautifulSoup:
    return BeautifulSoup(html or "", "html.parser")


# --- MAXPREPS (high schools) ---------------------------------------------------------

def _next_data(soup: BeautifulSoup) -> dict:
    """The page's own data: {"teamContext": ..., "contests": ...}, or {} if there is none.
    Since December 2026 MaxPreps streams it in self.__next_f.push([1, "..."]) scripts, where
    each key's value appears once and later mentions are "$..." references to it."""
    script = soup.find("script", id="__NEXT_DATA__")
    if script and script.string:
        try:
            return json.loads(script.string).get("props", {}).get("pageProps", {}) or {}
        except ValueError:
            return {}
    decoder = json.JSONDecoder()
    out: dict = {}
    try:
        stream = "".join(json.loads(m.group(1))[1] for s in soup.find_all("script")
                         if (m := re.fullmatch(r"self\.__next_f\.push\((\[1,.*\])\);?", (s.string or "").strip(), re.S)))
        for key in ("teamContext", "contests"):
            for m in re.finditer(rf'"{key}":(?=[\[{{])', stream):
                out.setdefault(key, decoder.raw_decode(stream, m.end())[0])
    except (ValueError, IndexError, TypeError):
        return {}
    return out


def _maxpreps_contests_to_games(contests: list, my_team_id: str, schedule_url: str,
                                local_cities: list[str]) -> list[Game]:
    """Decode MaxPreps' positional contest arrays. Raises ValueError if the shape is not
    the one this was written against, so the caller can fall back to the HTML table.

    contest[0]   two team entries: [1] teamId, [5] "W"/"L", [6] score,
                 [11] site (0 home, 1 away, 2 neutral), [14] school name
    contest[3]   True for placeholder entries without a game page (skipped)
    contest[5]   venue / tournament name
    contest[11]  local ISO datetime
    contest[18]  game page URL
    contest[21]  "Game"
    """
    games: list[Game] = []
    site_map = {0: "Home", 1: "Away", 2: "Neutral"}
    for ct in contests:
        if not (isinstance(ct, list) and len(ct) > 21 and isinstance(ct[0], list)):
            raise ValueError("contest shape")
        teams = [t for t in ct[0] if isinstance(t, list) and len(t) > 21]
        if len(teams) != 2:
            raise ValueError("team shape")
        if ct[3] is True or ct[21] != "Game":
            continue
        me = next((t for t in teams if t[1] == my_team_id), None)
        opp = next((t for t in teams if t[1] != my_team_id), None)
        if me is None or opp is None:
            raise ValueError("team ids")
        try:
            dt = datetime.fromisoformat(ct[11])
        except (TypeError, ValueError):
            raise ValueError("date")
        if me[11] not in site_map:
            raise ValueError("site code")
        ha = site_map[me[11]]
        result = me[5] if me[5] in ("W", "L") else None
        score = f"{me[6]}-{opp[6]}" if isinstance(me[6], int) and isinstance(opp[6], int) else None
        venue = ct[5] if ha == "Neutral" and ct[5] else None
        games.append(Game(
            date=datetime.combine(dt.date(), datetime.min.time()),
            home_away=ha,
            opponent=opp[14] or "TBA",
            tipoff_time=at_time(dt.date(), dt) if dt.time() != datetime.min.time() else None,
            game_url=ct[18] or schedule_url,
            result=result,
            score=score,
            venue=venue,
            local=(ha != "Neutral") or is_local_venue(venue, local_cities),
        ))
    return games


def _maxpreps_table_to_games(soup: BeautifulSoup, schedule_url: str) -> tuple[list[Game], int]:
    """Fallback: read the schedule table by cell content, not column position."""
    games: list[Game] = []
    rows = soup.select("table tbody tr")
    for tr in rows:
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if not cells:
            continue
        joined = " | ".join(cells)
        m_date = re.search(r"\b(\d{1,2})/(\d{1,2})\b", joined)
        if not m_date:
            continue
        month, day = int(m_date.group(1)), int(m_date.group(2))
        try:
            game_day = date(year_for_month(month), month, day)
        except ValueError:
            continue
        m_time = re.search(r"\b(\d{1,2}:\d{2}\s*[ap]m)\b", joined, re.I)
        m_res = re.search(r"\b([WL])\s*(\d+)-(\d+)\b", joined)
        name_el = tr.find("span", class_="name")
        # The hat is "vs" or "@" followed by a space; "\b" after "@" never matches that.
        opp_cell = next((c for c in cells if re.match(r"^(vs|@)(\s|$)", c)), "")
        opponent = (name_el.get_text(strip=True) if name_el else re.sub(r"^(vs|@)\s*", "", opp_cell)).rstrip("*").strip()
        ha = "Away" if opp_cell.startswith("@") else "Home"
        link = tr.find("a", href=re.compile(r"/game/"))
        games.append(Game(
            date=datetime.combine(game_day, datetime.min.time()),
            home_away=ha,
            opponent=opponent,
            tipoff_time=at_time(game_day, parse_tipoff_time(m_time.group(1))) if m_time else None,
            game_url=urljoin(schedule_url, link["href"]) if link else schedule_url,
            result=m_res.group(1) if m_res else None,
            score=f"{m_res.group(2)}-{m_res.group(3)}" if m_res else None,
        ))
    return games, len(rows)


def parse_maxpreps_schedule(html: str, schedule_url: str, local_cities: list[str]) -> School:
    """Pure parser for a MaxPreps team schedule page."""
    school = School(key=schedule_url, url=schedule_url)
    soup = soup_of(html)
    props = _next_data(soup)
    if not props:
        school.warning = "no page data (layout changed?), so no record or rank; used the HTML table"
    team_ctx = props.get("teamContext") or {}
    data = team_ctx.get("data") or {}

    if data.get("schoolName"):
        school.name = " ".join(x for x in (data.get("schoolName"), data.get("schoolMascot")) if x)
        school.short = data["schoolName"]
    else:
        title = soup.select_one(".sub-title")
        school.name = title.get_text(strip=True) if title else None

    standing = (team_ctx.get("standingsData") or {}).get("overallStanding") or {}
    school.record = standing.get("overallWinLossTies")
    school.streak = standing.get("streak")
    school.streak_type = standing.get("streakResult")
    last = (team_ctx.get("lastYearStandingsData") or {}).get("overallStanding") or {}
    school.last_season_record = last.get("overallWinLossTies")

    contests = props.get("contests")
    games: list[Game] = []
    if isinstance(contests, list) and contests and data.get("teamId"):
        try:
            # A tournament named for the school ("Vashon Shootout") is at the school.
            own = [data["schoolName"]] if data.get("schoolName") else []
            games = _maxpreps_contests_to_games(contests, data["teamId"], schedule_url, local_cities + own)
            school.rows_seen = len(contests)
        except ValueError as e:
            school.warning = f"contests JSON shape changed ({e}); used the HTML table"
            games = []
    if not games:
        games, rows = _maxpreps_table_to_games(soup, schedule_url)
        school.rows_seen = max(school.rows_seen, rows)
    school.schedule = games
    school.rows_parsed = len(games)
    return school


def parse_maxpreps_rankings(html: str, state_abbrev: str) -> tuple[int | None, str | None, str | None]:
    """Returns (state_rank, division_rank, tooltip) from a MaxPreps team rankings page.

    division_rank is the class rank as the menu shows it: "Illinois Division 4A" #20 is
    "4A #20", and Missouri's "Division 4" (MSHSAA Class 4) #1 is "C4 #1".
    """
    soup = soup_of(html)
    rank_list = ((_next_data(soup).get("teamContext") or {}).get("rankingsData") or {}).get("data") or []
    state_rank = div_rank = stl_rank = None
    division = None
    for r in rank_list:
        val = r.get("rank")
        if not isinstance(val, int):
            continue
        ctx = r.get("contextName") or ""
        if r.get("rankingType") == 1:
            state_rank = val
        elif "Division" in ctx or "Class" in ctx:
            div_rank = val
            label = ctx.split()[-1]
            division = f"{'C' if label.isdigit() else ''}{label} #{val}"
        elif "St. Louis" in ctx:
            stl_rank = val
    if state_rank is None:  # HTML fallback
        text = soup.get_text()
        m = re.search(r"(Illinois|Missouri)\s+#(\d+)", text)
        if m:
            state_rank = int(m.group(2))
        m = re.search(r"St\. Louis\s+#(\d+)", text)
        if m:
            stl_rank = int(m.group(1))
    parts = []
    if state_rank is not None:
        parts.append(f"{state_abbrev}# {state_rank}")
    if div_rank is not None:
        parts.append(f"{state_abbrev} Div# {div_rank}")
    if stl_rank is not None:
        parts.append(f"STL# {stl_rank}")
    return state_rank, division, (" | ".join(parts) if parts else None)


async def process_high_school(session: aiohttp.ClientSession, schedule_url: str, cfg: dict) -> School:
    rankings_url = schedule_url.replace("/schedule/", "/rankings/")
    (html_sched, err_sched), (html_rank, err_rank) = await asyncio.gather(
        fetch(session, schedule_url), fetch(session, rankings_url))
    if err_sched:
        return School(key=schedule_url, url=schedule_url, fetch_error=f"schedule: {err_sched}")
    try:
        school = parse_maxpreps_schedule(html_sched, schedule_url, cfg["local_venue_cities"])
    except Exception as e:
        return School(key=schedule_url, url=schedule_url, fetch_error=f"parse error: {type(e).__name__}")
    state = "MO" if "/mo/" in schedule_url.lower() else "IL"
    if err_rank:
        school.fetch_error = (school.fetch_error + "; " if school.fetch_error else "") + f"rankings: {err_rank}"
    else:
        try:
            school.ranking, school.division_rank, school.rankings_tooltip = parse_maxpreps_rankings(html_rank, state)
        except Exception:
            pass
    if school.healthy:
        school.last_successful_update = datetime.now()
    return school


# --- ESPN (Division I) ---------------------------------------------------------------

def espn_day_and_tipoff(ev: dict, comp: dict, start: datetime) -> tuple[date, Optional[datetime]]:
    if comp.get("timeValid", ev.get("timeValid", True)):
        local_start = to_local(start)
        return local_start.date(), local_start
    # ESPN stores TBD games at midnight Eastern; read the date in that zone.
    return start.astimezone(EASTERN).date(), None


def parse_espn_schedule(data: dict, team_id: str, local_cities: list[str]) -> tuple[list[Game], int]:
    """Pure parser for ESPN's team schedule JSON. Returns (games, events_seen)."""
    events = data.get("events") or []
    games: list[Game] = []
    for ev in events:
        try:
            comp = ev["competitions"][0]
            competitors = comp["competitors"]
            me = next(c for c in competitors if str(c["team"]["id"]) == team_id)
            opp = next(c for c in competitors if str(c["team"]["id"]) != team_id)
            start = datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
        except (KeyError, IndexError, StopIteration, ValueError):
            continue
        game_day, tipoff = espn_day_and_tipoff(ev, comp, start)
        neutral = bool(comp.get("neutralSite"))
        ha = "Neutral" if neutral else ("Home" if me.get("homeAway") == "home" else "Away")
        venue_info = comp.get("venue") or {}
        venue = venue_info.get("fullName")
        city = (venue_info.get("address") or {}).get("city")
        result = score = None
        if (comp.get("status") or {}).get("type", {}).get("completed"):
            my_s, op_s = (me.get("score") or {}).get("displayValue"), (opp.get("score") or {}).get("displayValue")
            if my_s and op_s:
                score = f"{my_s}-{op_s}"
            if me.get("winner") is True:
                result = "W"
            elif me.get("winner") is False:
                result = "L"
        link = next((l["href"] for l in ev.get("links", []) if "desktop" in l.get("rel", [])), None)
        games.append(Game(
            date=datetime.combine(game_day, datetime.min.time()),
            home_away=ha,
            opponent=opp["team"].get("shortDisplayName") or opp["team"].get("displayName", "?"),
            tipoff_time=tipoff,
            game_url=link,
            result=result,
            score=score,
            venue=venue if neutral else None,
            local=(not neutral) or is_local_venue(city, local_cities) or is_local_venue(venue, local_cities),
        ))
    return games, len(events)


def parse_espn_team(data: dict) -> tuple[Optional[str], Optional[str], Optional[int], Optional[str], Optional[str]]:
    """Returns (display name, short name, overall record, AP rank, clubhouse URL)."""
    team = data.get("team") or {}
    record = None
    for item in (team.get("record") or {}).get("items") or []:
        if item.get("type") == "total" and item.get("summary"):
            record = item["summary"]
            break
    rank = team.get("rank") if isinstance(team.get("rank"), int) else None
    url = next((l["href"] for l in team.get("links", []) if "clubhouse" in l.get("rel", [])), None)
    return team.get("displayName"), team.get("shortDisplayName"), record, rank, url


async def process_college(session: aiohttp.ClientSession, espn_id: int, cfg: dict,
                          season_end_year: Optional[int] = None) -> School:
    team_id = str(espn_id)
    end_year = season_end_year or season_start_year() + 1
    key = f"espn:{team_id}"
    team_url = f"{ESPN_API}/teams/{team_id}"
    sched_urls = [f"{ESPN_API}/teams/{team_id}/schedule?season={end_year}&seasontype={t}" for t in (2, 3)]
    (team_data, err_team), (reg, err_reg), (post, err_post) = await asyncio.gather(
        fetch(session, team_url, want_json=True),
        *(fetch(session, u, want_json=True) for u in sched_urls))
    school = School(key=key, url=f"https://www.espn.com/mens-college-basketball/team/_/id/{team_id}")
    if err_team:
        school.fetch_error = f"team: {err_team}"
    else:
        name, short, record, rank, url = parse_espn_team(team_data)
        school.name, school.short, school.record, school.ranking = name, short, record or "0-0", rank
        if url:
            school.url = url
    if err_reg:
        school.fetch_error = (school.fetch_error + "; " if school.fetch_error else "") + f"schedule: {err_reg}"
        return school
    games, seen = parse_espn_schedule(reg, team_id, cfg["local_venue_cities"])
    if not err_post:
        more, more_seen = parse_espn_schedule(post, team_id, cfg["local_venue_cities"])
        games += more
        seen += more_seen
    school.schedule = sorted(games, key=lambda g: g.date)
    school.rows_seen, school.rows_parsed = seen, len(games)
    if school.healthy:
        school.last_successful_update = datetime.now()
    return school


async def fetch_espn_last_season_record(session: aiohttp.ClientSession, espn_id: int) -> Optional[str]:
    """Final record of last season, read from our entry in the last completed game."""
    url = f"{ESPN_API}/teams/{espn_id}/schedule?season={season_start_year()}&seasontype=2"
    data, err = await fetch(session, url, want_json=True)
    if err:
        return None
    best: Optional[str] = None
    for ev in data.get("events") or []:
        try:
            comp = ev["competitions"][0]
            if not comp["status"]["type"]["completed"]:
                continue
            me = next(c for c in comp["competitors"] if str(c["team"]["id"]) == str(espn_id))
            summary = next((r.get("displayValue") for r in me.get("record", []) if r.get("type") == "total"), None)
            if summary:
                best = summary
        except (KeyError, IndexError, StopIteration):
            continue
    return best


# --- NCAA NET ------------------------------------------------------------------------

def parse_net_rankings(html: str) -> tuple[dict[str, int], Optional[date]]:
    """Returns ({school: rank}, through-games date if shown)."""
    soup = soup_of(html)
    result: dict[str, int] = {}
    table = soup.find("table")
    if table:
        for tr in (table.find("tbody") or table).find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) >= 2 and tds[0].get_text(strip=True).isdigit():
                result[tds[1].get_text(strip=True)] = int(tds[0].get_text(strip=True))
    return result, date_after(r"Through Games", soup.get_text(" "))


def date_after(label: str, text: str) -> Optional[date]:
    """The date printed after `label` (a regex): "Through Games DEC. 20, 2026"."""
    m = re.search(label + r"\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", text, re.I)
    try:
        return datetime.strptime(" ".join(m.groups()), "%b %d %Y").date() if m else None
    except ValueError:
        return None


def net_rank_for(net_name: Optional[str], rankings: dict[str, int]) -> Optional[int]:
    if not net_name or not rankings:
        return None
    if net_name in rankings:
        return rankings[net_name]
    return next((r for n, r in rankings.items() if n.lower() == net_name.lower()), None)


async def fetch_net_rankings(session: aiohttp.ClientSession) -> tuple[dict[str, int], Optional[str]]:
    """NET table for the current season; empty (with a reason) while NCAA still shows last season."""
    html, err = await fetch(session, NCAA_NET_URL)
    if err:
        return {}, f"NET: {err}"
    rankings, through = parse_net_rankings(html)
    if not rankings:
        return {}, "NET: no table"
    if through and through < date(season_start_year(), 10, 1):
        return {}, f"NET: last season's table (through {through:%b %d})"
    return rankings, None


# --- NJCAA POLL ----------------------------------------------------------------------

NJCAA_SEASONS_QUERY = "query { listSeasons { seasons { seasonId season } } }"
NJCAA_POLLS_QUERY = """
query Polls($tenantId: ID!, $seasonId: ID!, $sportId: ID!, $genderId: ID, $limit: Int) {
  publishedPolls(tenantId: $tenantId, seasonId: $seasonId, sportId: $sportId, genderId: $genderId, limit: $limit) {
    publication { title divisionCode genderCode publishedAt }
    results { rank ranked teamName record }
  }
}"""


def parse_njcaa_polls(data: dict, division: str = "d1") -> tuple[dict[str, int], Optional[str]]:
    """Most recent poll for the division: ({team name: rank}, poll title)."""
    polls = ((data.get("data") or {}).get("publishedPolls")) or []
    polls = [p for p in polls if (p.get("publication") or {}).get("divisionCode") == division]
    polls.sort(key=lambda p: p["publication"].get("publishedAt") or "", reverse=True)
    if not polls:
        return {}, None
    poll = polls[0]
    ranks = {r["teamName"]: int(r["rank"]) for r in poll.get("results") or []
             if r.get("ranked", True) and isinstance(r.get("rank"), int) and r.get("teamName")}
    return ranks, poll["publication"].get("title")


def _team_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def poll_rank(team: str, ranks: dict[str, int]) -> Optional[int]:
    """The poll and the Region 24 site spell some names differently ("John A Logan College"
    vs "John A. Logan College"), so match on letters and digits only."""
    key = _team_key(team)
    return next((r for n, r in ranks.items() if _team_key(n) == key), None)


async def fetch_njcaa_rankings(session: aiohttp.ClientSession) -> tuple[dict[str, int], Optional[str]]:
    seasons, err = await fetch(session, NJCAA_GRAPHQL_URL, json_body={"query": NJCAA_SEASONS_QUERY}, want_json=True)
    if err:
        return {}, f"NJCAA: {err}"
    slug = season_slug()
    season_id = next((s.get("seasonId") for s in ((seasons.get("data") or {}).get("listSeasons") or {}).get("seasons", [])
                      if s.get("season") == slug), None)
    if not season_id:
        return {}, f"NJCAA: season {slug} not listed"
    body = {"query": NJCAA_POLLS_QUERY, "variables": {
        "tenantId": NJCAA_TENANT_ID, "seasonId": season_id, "sportId": NJCAA_SPORT_ID,
        "genderId": NJCAA_GENDER_ID, "limit": 12}}
    data, err = await fetch(session, NJCAA_GRAPHQL_URL, json_body=body, want_json=True)
    if err:
        return {}, f"NJCAA: {err}"
    ranks, _title = parse_njcaa_polls(data)
    return ranks, (None if ranks else "NJCAA: no DI poll yet")


# --- REGION 24 (SWIC's record, and the rivals) ---------------------------------------

def parse_region24_feed(xml: str) -> dict[str, list[Game]]:
    """{team: its games} from the PrestoSports schedule RSS feed, which lists each game once:
    "Away vs. Home" before tipoff, "Away 82, Home 91 Final" (or "Final - OT") after. A neutral
    game reads the same, but its <ps:opponent> starts with "vs." instead of "at"."""
    out: dict[str, list[Game]] = {}
    for item in ElementTree.fromstring(xml).iter("item"):
        title = (item.findtext("title") or "").strip()
        opponent = item.findtext("{http://www.prestosports.com/rss/schedule}opponent") or ""
        described = re.search(r" on (\w{3} \d{1,2}, \d{4})( at \d)?", item.findtext("description") or "")
        if "Jamboree" in title or not described:
            continue
        scored = re.fullmatch(r"(.+?) (\d+), (.+?) (\d+) (.+)", title)
        if scored:
            away, away_pts, home, home_pts = scored[1], int(scored[2]), scored[3], int(scored[4])
        else:
            away, _, home = title.partition(" vs. ")
        if not home:
            continue
        try:
            day, tipoff = datetime.strptime(described[1], "%b %d, %Y"), None
            if described[2]:   # the date in words has no zone; <dc:date> is the same moment in UTC
                stamp = item.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
                tipoff = to_local(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
                day = datetime.combine(tipoff.date(), datetime.min.time())
        except ValueError:
            continue
        final = scored and scored[5].startswith("Final") and away_pts != home_pts
        neutral = opponent.startswith("vs.")
        for team, other, site in ((away, home, "Away"), (home, away, "Home")):
            result = score = None
            if final:
                mine, theirs = (away_pts, home_pts) if team == away else (home_pts, away_pts)
                result, score = "W" if mine > theirs else "L", f"{mine}-{theirs}"
            out.setdefault(team, []).append(Game(
                date=day, home_away="Neutral" if neutral else site, opponent=other, tipoff_time=tipoff,
                game_url=item.findtext("link"), result=result, score=score, local=not neutral))
    return out


def games_record(games: list[Game]) -> Optional[str]:
    wins, losses = (sum(g.result == r for g in games) for r in "WL")
    return f"{wins}-{losses}" if wins or losses else None


async def fetch_region24(session: aiohttp.ClientSession, slug: Optional[str] = None
                         ) -> tuple[dict[str, list[Game]], Optional[str]]:
    """({team: games}, error) for the whole region, from one request."""
    url = REGION24_SCHEDULE_URL.format(season=slug or season_slug()) + "?print=rss"
    xml, err = await fetch(session, url, encoding="iso-8859-1")
    if err:
        return {}, err
    try:
        games = parse_region24_feed(xml)
    except ElementTree.ParseError:
        return {}, "not an RSS feed"
    return games, (None if games else "no games in the feed")


def rival_name(team: str) -> str:
    """'John A. Logan College' -> 'John A. Logan'."""
    return re.sub(r"\s+(Community College|College|University)$", "", team)


def region24_rival(team: str, region: dict[str, list[Game]], err: Optional[str]) -> School:
    key = next((k for k, name in REGION24_NAMES.items() if name == team), f"r24:{team}")
    games = sorted(region.get(team, []), key=lambda g: g.date)
    school = School(key=key, url=REGION24_SCHEDULE_URL.format(season=season_slug()), name=rival_name(team),
                    schedule=games, rows_seen=len(games), rows_parsed=len(games),
                    fetch_error=f"schedule: {err}" if err else None)
    if school.healthy:
        school.last_successful_update = datetime.now()
    return school


# --- SWIC ----------------------------------------------------------------------------

def parse_swic_schedule(html: str) -> School:
    school = School(key="swic", url=SWIC_URL, name="SWIC")
    soup = soup_of(html)
    games: list[Game] = []
    rows_seen = 0
    tbody = soup.find("tbody")
    for row in (tbody.find_all("tr") if tbody else []):
        cols = row.find_all("td")
        if len(cols) < 5:
            continue
        d_str = cols[0].get_text(" ", strip=True)
        if not d_str or d_str.lower() == "date":
            continue
        rows_seen += 1
        if "-" in d_str and d_str[:3].isalpha():      # "Oct 17-18"
            d_str = d_str.split("-")[0].strip()
        try:
            month = datetime.strptime(d_str.split()[0][:3], "%b").month
            game_day = date(year_for_month(month), month, int(d_str.split()[1]))
        except (ValueError, IndexError):
            continue
        parts = [p for p in cols[2].get_text("\n", strip=True).split("\n") if p]
        if not parts:
            continue
        note = None
        if len(parts) > 1 and re.search(r"scrimmage|jamboree|tournament|classic", parts[0], re.I):
            note, opponent = parts[0], " ".join(parts[1:])
        else:
            opponent = " ".join(parts)
        loc = cols[3].get_text(" ", strip=True)
        is_home = loc.lower() == "home" or any(x in loc for x in ("Belleville", "SWIC", "Sam Wolf"))
        result = score = None
        if len(cols) >= 6:
            m = re.search(r"([WL])?\s*(\d+)\s*-\s*(\d+)", cols[5].get_text(" ", strip=True))
            if m:
                result, score = m.group(1), f"{m.group(2)}-{m.group(3)}"
        games.append(Game(
            date=datetime.combine(game_day, datetime.min.time()),
            home_away="Home" if is_home else "Away",
            opponent=opponent,
            tipoff_time=at_time(game_day, parse_tipoff_time(cols[4].get_text(" ", strip=True))),
            game_url=SWIC_URL,
            result=result,
            score=score,
            note=note,
        ))
    school.schedule, school.rows_seen, school.rows_parsed = games, rows_seen, len(games)
    return school


async def process_swic(session: aiohttp.ClientSession) -> School:
    html, err = await fetch(session, SWIC_URL)
    if err:
        return School(key="swic", url=SWIC_URL, name="SWIC", fetch_error=f"schedule: {err}")
    try:
        school = parse_swic_schedule(html)
    except Exception as e:
        return School(key="swic", url=SWIC_URL, name="SWIC", fetch_error=f"parse error: {type(e).__name__}")
    if school.healthy:
        school.last_successful_update = datetime.now()
    return school


# --- D2 POLL ---------------------------------------------------------------------------

def parse_poll_table(html: str) -> tuple[dict[str, int], Optional[date]]:
    """({school: rank}, poll date if shown) from an ncaa.com Top 25 page.
    Votes and state are cut from the name: "Gannon, Pa. (15 first place votes)" -> "Gannon"."""
    soup = soup_of(html)
    ranks: dict[str, int] = {}
    for table in soup.find_all("table"):
        rank_col = name_col = None
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if rank_col is None:
                heads = [c.upper() for c in cells]
                name_col = next((i for i, h in enumerate(heads) if h.startswith("INSTITUTION")), None)
                rank_col = heads.index("RANK") if "RANK" in heads and name_col is not None else None
            elif len(cells) > max(rank_col, name_col) and cells[rank_col].isdigit():
                name = re.sub(r"\s*\(.*?\)", "", cells[name_col])
                ranks.setdefault(re.sub(r",[^,]*$", "", name).strip(), int(cells[rank_col]))
        if ranks:
            break
    return ranks, date_after(r"Through Games", soup.get_text(" "))


async def fetch_small_college_poll(session: aiohttp.ClientSession, level: str) -> tuple[dict[str, int], Optional[str]]:
    """The level's Top 25; empty (with a reason) when unreadable or still last season's."""
    label, url = SMALL_COLLEGE_POLLS[level]
    html, err = await fetch(session, url)
    if err:
        return {}, f"{level} poll: {err}"
    ranks, polled = parse_poll_table(html)
    if not ranks:
        return {}, f"{level} poll: no table"
    if polled and polled < date(season_start_year(), 10, 1):
        return {}, f"{level} poll: last season's ({polled:%b %d})"
    return ranks, None


def small_college_rank(entry: dict, ranks: dict[str, int]) -> Optional[int]:
    names = [entry.get("name") or "", *(entry.get("poll_names") or [])]
    return next((r for r in (poll_rank(n, ranks) for n in names if n) if r), None)


# --- SIDEARM (Division II, Division III, NAIA) ----------------------------------------

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September",
     "October", "November", "December"], 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
MONTHS["Sept"] = 9

def sidearm_schedule_url(base: str, slug: Optional[str] = None) -> str:
    return base.rstrip("/") + SIDEARM_SCHEDULE_PATH.format(season=slug or season_slug())


def parse_sidearm_time(text: str) -> tuple[Optional[datetime], ZoneInfo]:
    """'7:00 PM', '6 p.m.', 'Noon (CT)', '12 p.m. ET' -> (time-only datetime, zone).

    TBA/TBD or an empty string gives (None, CENTRAL). An untagged time is Central: every
    school this parser serves is in the St. Louis area and posts its own local time.
    """
    tag = re.search(r"\b([ECMP])[SD]?T\b", text)
    tz = TZ_TAGS[tag.group(1)] if tag else CENTRAL
    if re.search(r"\bnoon\b", text, re.I):
        return datetime.strptime("12:00 PM", "%I:%M %p"), tz
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b", text, re.I)
    if not m:
        return None, tz
    try:
        return datetime.strptime(f"{m.group(1)}:{m.group(2) or '00'} {m.group(3).upper()}M", "%I:%M %p"), tz
    except ValueError:
        return None, tz


def parse_sidearm_record(html_or_soup: Any) -> Optional[str]:
    """Overall record from the "Season Record" strip at the top of a Sidearm schedule."""
    soup = soup_of(html_or_soup) if isinstance(html_or_soup, str) else html_or_soup
    block = soup.select_one(".sidearm-schedule-record")
    m = re.search(r"Overall\s+(\d+-\d+)", block.get_text(" ", strip=True)) if block else None
    return m.group(1) if m else None


def parse_sidearm_site_rank(soup: BeautifulSoup) -> Optional[int]:
    """The men's rank a school puts in its site menu: "#3 Basketball" -> 3. With two polls
    ("#19/20 Basketball") it is the first."""
    for a in soup.select('a[href$="/sports/mens-basketball"]'):
        m = re.match(r"(?:#|No\.)\s*(\d{1,2})\b", a.get_text(" ", strip=True))
        if m:
            return int(m.group(1))
    return None


def parse_sidearm_schedule(html: str, schedule_url: str, local_cities: list[str]) -> School:
    """Pure parser for a Sidearm men's basketball schedule page.

    One <li class="sidearm-schedule-game"> per game. The li's classes carry home / away /
    neutral and, once played, W or L. Some sites (UMSL) repeat the inner blocks for mobile
    and desktop, so only the first match of each selector inside the li is read.
    """
    school = School(key=schedule_url, url=schedule_url)
    soup = soup_of(html)
    school.record = parse_sidearm_record(soup)
    games: list[Game] = []
    rows = soup.select("li.sidearm-schedule-game")
    for row in rows:
        classes = row.get("class") or []
        opp_el = row.select_one(".sidearm-schedule-game-opponent-name")
        # A "|" would end the SwiftBar title ("(2) | RV William Jewell College").
        opponent = re.sub(r"\s*\|\s*", " ", opp_el.get_text(" ", strip=True)) if opp_el else ""
        # "Lewis University vs. Kentucky Wesleyan College": another pair's game in a
        # tournament this school hosts.
        if not opponent or re.search(r"\svs\.?\s", opponent, re.I):
            continue
        result_el = row.select_one(".sidearm-schedule-game-result")
        result_txt = result_el.get_text(" ", strip=True) if result_el else ""
        if re.search(r"cancel|postpon", result_txt, re.I):
            continue
        date_el = row.select_one(".sidearm-schedule-game-opponent-date")
        spans = [s.get_text(" ", strip=True) for s in date_el.find_all("span", recursive=False)] if date_el else []
        dm = re.match(r"([A-Za-z]+)\.?\s+(\d{1,2})", spans[0]) if spans else None
        if not dm or dm.group(1)[:3].title() not in MONTHS:
            continue
        month = MONTHS[dm.group(1)[:3].title()]
        try:
            game_day = date(year_for_month(month), month, int(dm.group(2)))
        except ValueError:
            continue
        # The time is the second date span on most sites; UMSL only has it in the
        # opponent link's aria-label ("UHSP on November 21 6 p.m.").
        link = opp_el.find("a")
        am = re.search(r" on [A-Za-z]+ \d{1,2}\b(.*)$", link.get("aria-label") or "") if link else None
        tip, tz = parse_sidearm_time(am.group(1) if am else " ".join(spans[1:]))
        note = None
        if re.search(r"[\[(]\s*exh[^\])]*[\])]", opponent, re.I):
            opponent = re.sub(r"\s*[\[(]\s*exh[^\])]*[\])]", "", opponent, flags=re.I).strip()
            note = "Exhibition"
        elif re.search(r"\balumni\b|\bscrimmage\b", opponent, re.I):
            note = "Exhibition"
        if "sidearm-schedule-home-game" in classes:
            ha = "Home"
        elif "sidearm-schedule-neutral-game" in classes:
            ha = "Neutral"
        else:
            ha = "Away"
        loc_el = row.select_one(".sidearm-schedule-game-location")
        location = re.sub(r"\s+", " ", loc_el.get_text(" ", strip=True).replace("|", "/")) if loc_el else ""
        result = score = None
        if "sidearm-schedule-game-completed" in classes:
            result = "W" if "W" in classes else "L" if "L" in classes else None
            sm = re.search(r"(\d+)\s*-\s*(\d+)", result_txt)
            if sm:
                score = f"{sm.group(1)}-{sm.group(2)}"
        box = row.select_one(".sidearm-schedule-game-links-boxscore a")
        games.append(Game(
            date=datetime.combine(game_day, datetime.min.time()),
            home_away=ha,
            opponent=opponent,
            tipoff_time=at_time(game_day, tip, tz),
            game_url=urljoin(schedule_url, box["href"]) if box and box.get("href") else schedule_url,
            result=result,
            score=score,
            venue=(location.split(" / ")[-1] or None) if ha == "Neutral" else None,
            note=note,
            local=ha != "Neutral" or is_local_venue(location, local_cities),
        ))
    school.schedule, school.rows_seen, school.rows_parsed = games, len(rows), len(games)
    if any(g.result and not g.note for g in games):   # before that it may be last season's
        school.ranking = parse_sidearm_site_rank(soup)
    return school


def small_college_key(entry: dict) -> str:
    return "sidearm:" + re.sub(r"^https?://(www\.)?", "", str(entry.get("base", ""))).strip("/")


async def process_small_college(session: aiohttp.ClientSession, entry: dict, cfg: dict) -> School:
    key, name, level = small_college_key(entry), entry.get("name"), entry.get("level")
    url = sidearm_schedule_url(entry["base"])
    blank = School(key=key, url=url, name=name, short=name, level=level)
    html, err = await fetch(session, url)
    if err:
        blank.fetch_error = f"schedule: {err}"
        return blank
    try:
        school = parse_sidearm_schedule(html, url, cfg["local_venue_cities"])
    except Exception as e:
        blank.fetch_error = f"parse error: {type(e).__name__}"
        return blank
    school.key, school.name, school.short, school.level = key, name, name, level
    if school.healthy:
        school.last_successful_update = datetime.now()
    return school


async def fetch_sidearm_last_season_record(session: aiohttp.ClientSession, entry: dict) -> Optional[str]:
    html, err = await fetch(session, sidearm_schedule_url(entry["base"], season_slug(season_start_year() - 1)))
    return None if err else parse_sidearm_record(html)


# --- ST. LOUIS ARENAS (any Division I teams) -----------------------------------------

def parse_arena_games(data: dict, arenas: list[dict], tracked_ids: set[str]) -> list[School]:
    """Games at the configured arenas on one ESPN scoreboard, minus tracked teams' own home
    games (their sections list those). Each game is a one-game School named for the visitor,
    so the NEXT UP, --today and --week code can use it unchanged."""
    venue_ids = {str(a["espn_id"]) for a in arenas}

    def label(c: dict) -> str:
        rank = (c.get("curatedRank") or {}).get("current") or 99   # 99 = unranked
        name = c["team"].get("shortDisplayName") or c["team"].get("displayName")
        if not name:
            raise ValueError("team without a name")
        return f"#{rank} {name}" if rank <= 25 else name

    out: list[School] = []
    for ev in data.get("events") or []:
        try:
            comp = ev["competitions"][0]
            venue = comp.get("venue") or {}
            if str(venue.get("id")) not in venue_ids:
                continue
            home = next(c for c in comp["competitors"] if c["homeAway"] == "home")
            away = next(c for c in comp["competitors"] if c["homeAway"] == "away")
            if not comp.get("neutralSite") and str(home["team"]["id"]) in tracked_ids:
                continue
            status = (comp.get("status") or {}).get("type") or {}
            if status.get("name") in ("STATUS_CANCELED", "STATUS_POSTPONED"):
                continue
            start = datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
            game_day, tipoff = espn_day_and_tipoff(ev, comp, start)
            result = score = None
            if status.get("completed"):
                score = f"{away.get('score')}-{home.get('score')}"
                result = "W" if away.get("winner") else "L"
            url = f"https://www.espn.com/mens-college-basketball/game/_/gameId/{ev['id']}"
            name = label(away)
            out.append(School(key=f"arena:{ev['id']}", url=url, name=name, short=name, schedule=[Game(
                date=datetime.combine(game_day, datetime.min.time()), home_away="Neutral", opponent=label(home),
                tipoff_time=tipoff, game_url=url, result=result, score=score, venue=venue.get("fullName"))]))
        except (AttributeError, KeyError, IndexError, StopIteration, TypeError, ValueError):
            continue
    return out


def load_arena_cache(settings: list) -> tuple[dict[str, list[School]], datetime]:
    """({scoreboard day: games}, time of the last complete scan, datetime.min if none).
    Changed `settings` (arenas, tracked teams, this Mac's time zone) discard the cache."""
    if os.environ.get("BBALL_NO_CACHE"):
        return {}, datetime.min
    try:
        payload = json.loads(ARENA_CACHE_FILE.read_text())
        if payload["settings"] != settings:
            return {}, datetime.min
        days = {d: [school_from_dict(s) for s in games] for d, games in payload["days"].items()}
        return days, datetime.fromisoformat(payload["scanned"])
    except Exception:
        return {}, datetime.min


def save_arena_cache(days: dict[str, list[School]], settings: list, scanned: datetime) -> None:
    try:
        ARENA_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ARENA_CACHE_FILE.write_text(json.dumps({
            "scanned": scanned.isoformat(), "settings": settings,
            "days": {d: [school_to_dict(s) for s in games] for d, games in days.items()}}))
    except Exception:
        pass


async def process_arenas(session: aiohttp.ClientSession, cfg: dict, rescan: bool = False) -> list[School]:
    """Arena games for the next ARENA_SCAN_DAYS, one School each. The full scan runs on the
    first refresh of each day; later ones re-read only today's scoreboard, for tipoff changes
    and finals. Days that fail keep their cached games and add an "arenas" entry carrying the
    error; the scan then counts as incomplete, so the next refresh repeats it.

    One request per day on purpose: ESPN has no venue filter, rejects date ranges, and
    silently cuts a whole-month request off at 1000 games."""
    arenas = cfg.get("arenas") or []
    if not arenas:
        return []
    tracked_ids = {str(c["espn_id"]) for c in cfg["colleges"]}
    # Cached tipoffs are in this Mac's zone, so a trip to another zone has to rescan.
    settings = [arenas, sorted(tracked_ids), f"{datetime.now().astimezone():%Z%z}"]
    cached, scanned = load_arena_cache(settings)
    now = now_local()   # one clock reading, so a scan that crosses midnight is stamped with its own day
    scan = rescan or scanned.date() != now.date()
    days = [f"{now + timedelta(days=i):%Y%m%d}" for i in range(ARENA_SCAN_DAYS)]
    by_day = {d: cached.get(d, []) for d in days}
    errors: list[str] = []
    # Waiting for a free connection counts against a request's timeout, so queue here instead.
    slots = asyncio.Semaphore(FETCH_LIMIT_PER_HOST)

    async def read_day(d: str) -> None:
        async with slots:
            if len(errors) >= ARENA_SCAN_MAX_FAILURES:
                return
            data, err = await fetch(session, f"{ESPN_API}/scoreboard?groups=50&limit=1000&dates={d}", want_json=True)
        if err or not isinstance(data, dict) or not isinstance(data.get("events"), list):
            errors.append(err or "unexpected response")
        else:
            by_day[d] = parse_arena_games(data, arenas, tracked_ids)

    await asyncio.gather(*(read_day(d) for d in (days if scan else days[:1])))
    save_arena_cache(by_day, settings, now if scan and not errors else scanned)
    games = list({s.key: s for found in by_day.values() for s in found}.values())
    if errors:
        games.append(School(key="arenas", url="", name="St. Louis arenas",
                            fetch_error=f"{'scan incomplete' if scan else 'today not refreshed'} ({errors[0]})"))
    return games


def espn_event_id(g: Game) -> Optional[str]:
    m = re.search(r"/gameId/(\d+)", g.game_url or "")
    return m.group(1) if m else None


def with_arena_games(schools: list[School], arena: list[School]) -> list[School]:
    """`schools` plus the arena games none of them already lists. A team shown from the stale
    cache gives up its copy of an arena game, because the scoreboard's is newer."""
    arena_ids = {a.key.removeprefix("arena:") for a in arena}
    schools = [replace(s, schedule=[g for g in s.schedule if espn_event_id(g) not in arena_ids])
               if s.fetch_error else s for s in schools]
    listed = {espn_event_id(g) for s in schools for g in listed_games(s)}
    return schools + [a for a in arena if a.key.removeprefix("arena:") not in listed]


# --- SEASON STATE --------------------------------------------------------------------

def listed_games(s: School) -> list[Game]:
    """Games that belong in the menu: home games and local neutral games."""
    return [g for g in s.schedule if g.home_away == "Home" or (g.home_away == "Neutral" and g.local)]


def season_state(schools: list[School]) -> tuple[str, Optional[date]]:
    """('in', None) | ('pre', first game date) | ('over', None), judged on the games we list."""
    t = today()
    dates = sorted({g.date.date() for s in schools for g in listed_games(s) if not g.note})
    if any(abs((d - t).days) <= OFF_SEASON_WINDOW_DAYS for d in dates):
        return "in", None
    future = [d for d in dates if d > t]
    if future:
        return "pre", future[0]
    return "over", None


def menu_state(local: list[School], arena: list[School]) -> tuple[str, Optional[date]]:
    """The tracked teams' season state, except that an arena game nearby always means "in",
    e.g. a March tournament after the last home game."""
    state, first_game = season_state(local)
    return ("in", None) if season_state(arena)[0] == "in" else (state, first_game)


def sort_schools(schools: list[School]) -> list[School]:
    def key(s: School):
        r = s.net_rank or s.ranking
        return (r is None, r or 0, s.level or "", s.name or "")
    return sorted(schools, key=key)


# --- DISPLAY -------------------------------------------------------------------------

def school_line(s: School, rank_scope: str, state: str = "in") -> str:
    streak_txt = ""
    if s.streak and s.streak_type and s.streak > 2:
        streak_txt = f"{'🔥' if s.streak_type == 'W' else '❄️'}{s.streak_type}{s.streak}"
    has_game_today = any(g.date.date() == today() for g in listed_games(s))
    dot = "🟠" if has_game_today else ""
    warn = "⚠️ " if s.fetch_error else ""
    rec = f"({s.record})" if s.record else ""
    if state == "pre" and s.last_season_record:
        rec = f"({s.last_season_record}) last season"
    if rank_scope:   # high schools: class rank "[4A #20]", else state rank "[IL #123]"
        rank_col = (f"[{s.division_rank}]" if s.division_rank else
                    f"[{rank_scope} #{s.ranking}]" if s.ranking else "[  -  ]").ljust(10)
        name_col = (s.name or "Unknown").ljust(24)
        text = f"{warn}{rank_col} {name_col} {rec.ljust(6)} {streak_txt.ljust(4)} {dot}"
    else:            # colleges: NET (D1) or poll rank, after the level if it has one: "[D3 #3]"
        r = s.net_rank or s.ranking
        rank_col = (f"[{rank_tag(s)}]" if r and s.level else f"[# {r}]" if r else
                    f"[{s.level}]" if s.level else "[  -  ]").ljust(11)
        name_col = (s.name or "Unknown").ljust(25)
        text = f"{warn}{rank_col}{name_col} {rec.ljust(6)} {streak_txt.ljust(4)} {dot}"
    return text.rstrip()


def school_tooltip(s: School, rank_scope: str) -> str:
    parts = []
    if s.rankings_tooltip:
        parts.append(s.rankings_tooltip)
    if not rank_scope:
        if s.net_rank:
            parts.append(f"NET #{s.net_rank}")
        if s.ranking:
            source = ("AP" if s.key.startswith("espn:") else "NJCAA" if not s.level else
                      f"{SMALL_COLLEGE_POLLS[s.level][0]} poll" if s.level in SMALL_COLLEGE_POLLS else
                      "On the school's site:")
            parts.append(f"{source} #{s.ranking}")
    if s.stale_since:
        parts.append(f"Showing cached data from {s.stale_since:%b %d %H:%M}")
    elif s.last_successful_update:
        parts.append(f"Updated: {s.last_successful_update:%b %d %H:%M}")
    if s.fetch_error:
        parts.append(f"Problem: {s.fetch_error}")
    if s.warning:
        parts.append(f"Note: {s.warning}")
    return " | ".join(parts).replace('"', "'")


def game_label(g: Game) -> str:
    """'Opponent' plus venue/note tags."""
    label = g.opponent
    if g.home_away == "Neutral":
        label += f" (N) {g.venue}" if g.venue else " (N)"
    if g.note:
        label += f" · {g.note}"
    return label


def players_at(s: School, school_name: str, players: list[dict]) -> list[dict]:
    """The listed players of `school_name`, a team in one of `s`'s games. Only high school games
    have any, so a college never picks up a same-named school's players. Graduates drop out."""
    if "maxpreps.com" not in s.key:
        return []
    return [p for p in players if _team_key(p["school"]) == _team_key(school_name)
            and p["class"] > season_start_year()]


def star_tag(stars: list[dict]) -> str:
    """What follows a team's name, " (★Jackson, Jones)": two surnames at most, then "+1"."""
    if not stars:
        return ""
    names = [re.sub(r"\s+(Jr\.?|Sr\.?|II|III|IV)$", "", p["name"]).split()[-1] for p in stars]
    more = f" +{len(names) - 2}" if len(names) > 2 else ""
    return f" (★{', '.join(names[:2])}{more})"


def player_text(p: dict) -> str:
    """One player as "J'Dyn Lloyd '27 · IL #3 (247Sports) · Missouri State commit"."""
    commit = f"{p['commit']} commit" if p.get("commit") else ""
    return " · ".join(x for x in (f"{p['name']} '{p['class'] % 100}", p.get("rank"), commit) if x)


def star_tooltip(stars: list[dict]) -> str:
    """A game row's tooltip parameter: every listed player on either team."""
    text = "; ".join(f"{p['school']}: {player_text(p)}" for p in stars).replace('"', "'")
    return f' tooltip="{text}"' if text else ""


def unmatched_players(schools: list[School], players: list[dict]) -> list[str]:
    """Players whose school is neither a tracked high school nor on one's schedule: usually a
    misspelled "school"."""
    hs = [s for s in schools if "maxpreps.com" in s.key]
    known = {_team_key(n) for s in hs for n in (short_name(s), *(g.opponent for g in s.schedule))}
    return [f"{p['name']}: no team or opponent is named {p['school']!r}"
            for p in players if _team_key(p["school"]) not in known]


def calendar_line(g: Game, school_name: str, depth: int, label: str, style: str = "") -> str:
    """The ⌥ alternate of a game row: hands Fantastical a natural-language sentence.
    SwiftBar swaps it in for the line printed just before it while Option is held, so it
    must directly follow its game row at the same depth. `label` is that row's text.
    A game with no tipoff yet becomes an all-day event tagged '(time TBD)'."""
    where = g.venue if g.home_away == "Neutral" and g.venue else school_name
    title = f"{g.opponent} at {school_name}" if g.home_away == "Home" else f"{school_name} vs {g.opponent}"
    if g.tipoff_time:
        appt = f'{g.date:%Y/%m/%d} at {g.tipoff_time:%H%M} "{title}" at {where}'
    else:
        appt = f'{g.date:%Y/%m/%d} "{title} (time TBD)" at {where}'
    return (f"{'-' * depth}Add to Calendar · {label} | href=x-fantastical3://parse?add=1&sentence={quote(appt)} "
            f"sfimage=calendar.badge.plus alternate=true terminal=false{style}")


def print_game_line(g: Game, s: School, depth: int, rival: bool = False, players: list[dict] = ()) -> None:
    """A rival's games include away games, so they say "vs"/"at" and get no calendar line.
    Only the opponent is starred: the school's own players head its submenu."""
    t = today()
    prefix = "-" * depth
    label = game_label(g)
    if rival:
        label = f"{'at' if g.home_away == 'Away' else 'vs'} {label}"
    if g.date.date() < t or (rival and g.result):   # a rival's final from today is a result
        emoji = "✅" if g.result == "W" else "❌" if g.result == "L" else "📊"
        res = f" ({g.result})" if g.result else ""
        score = f" {g.score}" if g.score else ""
        print(f'{prefix}{emoji} {g.date:%b %d}: {label}{res}{score} | href={g.game_url or s.url} size=11 color={COLOR_MUTED}')
        return
    when = f"@ {g.tipoff_time:%H%M}" if g.tipoff_time else "(TBD)"
    stars = players_at(s, g.opponent, players)
    label = label.replace(g.opponent, g.opponent + star_tag(stars), 1)
    msg = f"{format_relative_date(g.date)}: {label} {when}"
    is_today = g.date.date() == t
    md = f"**{msg}**" if is_today else msg
    color = f" color={COLOR_TODAY}" if is_today else ""
    print(f'{prefix}{md} | href={g.game_url or s.url} md=true{color}{star_tooltip(stars)}')
    if not rival:
        print(calendar_line(g, s.name or "", depth, md, f" md=true{color}"))


def print_section(schools: list[School], rank_scope: str, header: str, state: str, cfg: dict) -> None:
    if not schools:
        return
    print("---")
    print(f"{header} | size=13 color={COLOR_MUTED}")
    t = today()
    for s in sort_schools(schools):
        line = school_line(s, rank_scope, state)
        print(f'{line} | href={s.url} font=Menlo-Bold tooltip="{school_tooltip(s, rank_scope)}"')
        for p in players_at(s, short_name(s), cfg.get("players", [])):
            print(f"--★ {player_text(p)} | size=12")
        games = sorted(listed_games(s), key=lambda g: g.date)
        upcoming = [g for g in games if g.date.date() >= t]
        past = [g for g in games if g.date.date() < t]
        recent = past[-cfg["max_past_games"]:] if (state == "in" or not upcoming) else []
        if upcoming:
            word = "upcoming " if state == "in" else ""
            print(f"--{len(upcoming)} {word}home game{'s' if len(upcoming) != 1 else ''} | size=11 color=#666666")
        elif recent:
            print(f"--Last home games | size=11 color=#666666")
        for g in recent + upcoming:
            print_game_line(g, s, 2, players=cfg.get("players", []))


def print_rivals(schools: list[School], state: str, cfg: dict) -> None:
    """Teams watched for rank and form, not visited: last results and the next game."""
    if not schools:
        return
    print("---")
    print(f"REGION 24 RIVALS | size=13 color={COLOR_MUTED}")
    t = today()
    for s in sort_schools(schools):
        print(f'{school_line(s, "", state)} | href={s.url} font=Menlo-Bold tooltip="{school_tooltip(s, "")}"')
        games = sorted(s.schedule, key=lambda g: g.date)
        done = [g for g in games if g.date.date() < t or g.result]
        ahead = [g for g in games if g not in done]
        for g in done[-cfg["max_past_games"]:] + ahead[:1]:
            print_game_line(g, s, 2, rival=True)


def short_name(s: School) -> str:
    return s.short or s.name or "Unknown"


def upcoming_listed(schools: list[School]) -> list[tuple[School, Game]]:
    """All listed games from today on, across schools, soonest first; tracked-vs-tracked once."""
    t = today()
    pairs = [(s, g) for s in schools for g in listed_games(s) if g.date.date() >= t]
    pairs.sort(key=lambda sg: (sg[1].date, sg[1].tipoff_time or sg[1].date + timedelta(hours=23)))
    by_short = {short_name(o).lower(): o for o in schools}
    seen: set[tuple] = set()
    out = []
    for s, g in pairs:
        other = by_short.get(g.opponent.lower())
        key = (g.date.date(), frozenset((s.key, other.key))) if other and other is not s and g.home_away == "Neutral" else None
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append((s, g))
    return out


def print_big_games(arena: list[School]) -> None:
    print_game_rows("BIG GAMES IN ST. LOUIS", upcoming_listed(arena))


def no_big_games_note(arena: list[School], cfg: dict) -> list[str]:
    """A footer line in place of the hidden BIG GAMES section, so an empty scan does not look
    like a broken one. Left out when the scan failed, because the footer then says that."""
    if not cfg.get("arenas") or upcoming_listed(arena) or any(s.fetch_error for s in arena):
        return []
    return [f"No big games in St. Louis through {today() + timedelta(days=ARENA_SCAN_DAYS - 1):%b %-d}"]


def print_next_up(schools: list[School], count: int, arena: list[School], rivals: list[School] = (),
                  players: list[dict] = (), watch_count: int = 0) -> None:
    """The next `count` games, leaving out those already shown in BIG GAMES IN ST. LOUIS, then
    PLAYERS TO WATCH: the next `watch_count` games after those with a listed player on either team.
    Rivals never play here, but they rank an opponent: "#2 Vincennes University at SWIC"."""
    shown = {a.key.removeprefix("arena:") for a in arena}
    pairs = [(s, g) for s, g in upcoming_listed(schools) if espn_event_id(g) not in shown]
    starred = [(s, g) for s, g in pairs[count:]
               if players_at(s, short_name(s), players) or players_at(s, g.opponent, players)]
    for header, games in (("NEXT UP", pairs[:count]), ("PLAYERS TO WATCH", starred[:watch_count])):
        print_game_rows(header, games, ranked=[*schools, *rivals], players=players)


def rank_tag(s: School) -> str:
    """The rank a school's section row shows, as a name prefix: "4A #20" (high school class
    rank), "#12" (NET, else AP, for D1; NJCAA poll for JUCO), "D3 #3" (D2, D3 and NAIA polls), or "" when it has none.
    A high school's state rank is left out: "#394" in front of a name reads like a top 25."""
    if s.division_rank:
        return s.division_rank
    r = None if "maxpreps.com" in s.key else s.net_rank or s.ranking
    return (f"{s.level} " if s.level else "") + f"#{r}" if r else ""


def ranked_name(name: str, s: School | None) -> str:
    tag = rank_tag(s) if s else ""
    return f"{tag} {name}" if tag else name


def print_game_rows(header: str, pairs: list[tuple[School, Game]], ranked: list[School] = (),
                    players: list[dict] = ()) -> None:
    """One Menlo row per game. Teams in `ranked` get their rank in front of their name, the
    opponent too when it is one of them (matched like the poll: "Vincennes University" is the
    rival "Vincennes"). Either team's `players` are starred after its name."""
    if not pairs:
        return
    by_key = {_team_key(short_name(t)): t for t in ranked}
    print("---")
    print(f"{header} | size=13 color={COLOR_MUTED}")
    for s, g in pairs:
        when = f"{g.tipoff_time:%H%M}" if g.tipoff_time else "TBD "
        mine, theirs = players_at(s, short_name(s), players), players_at(s, g.opponent, players)
        me = ranked_name(short_name(s), s if ranked else None) + star_tag(mine)
        opp = ranked_name(g.opponent, by_key.get(_team_key(rival_name(g.opponent)))) + star_tag(theirs)
        if g.home_away == "Home":
            who = f"{opp} at {me}"
        else:
            who = f"{me} vs {opp}" + (f" · {g.venue}" if g.venue else "")
        if g.note:
            who += f" · {g.note}"
        is_today = g.date.date() == today()
        color = f" color={COLOR_TODAY}" if is_today else ""
        print(f"{format_relative_date(g.date).ljust(8)} {when}  {who} | href={g.game_url or s.url} font=Menlo{color}{star_tooltip(theirs + mine)}")
        print(calendar_line(g, s.name or "", 0, f"{format_relative_date(g.date)} {when.strip()}  {who}", f" font=Menlo{color}"))


def spoken_time(t: datetime) -> str:
    """'7 PM' / '7:30 PM': reads cleanly aloud, unlike the menu's 1900."""
    return t.strftime("%-I %p") if t.minute == 0 else t.strftime("%-I:%M %p")


def spoken_day(d: date) -> str:
    delta = (d - today()).days
    if delta == 1:
        return "tomorrow"
    if 2 <= delta <= 6:
        return d.strftime("%A")
    return d.strftime("%B %-d")


def spoken_game(s: School, g: Game, with_day: bool = False) -> str:
    """'SWIC hosts Lake Land at 7:30 PM' — one game as a sentence for --today."""
    name = short_name(s)
    if g.result and g.score:
        return f"{name} {'beat' if g.result == 'W' else 'lost to'} {g.opponent}, {g.score}"
    text = f"{name} hosts {g.opponent}" if g.home_away == "Home" else f"{name} plays {g.opponent}"
    if g.home_away != "Home" and g.venue:
        text += f" at {g.venue}"
    if g.note:
        text += f", {g.note.lower()}"
    if with_day:
        text += f" {spoken_day(g.date.date())}"
    return text + (f" at {spoken_time(g.tipoff_time)}" if g.tipoff_time else ", time to be announced")


def today_text(schools: list[School]) -> str:
    """Today's local games (the NEXT UP set, so rivals stay out) as sentences Siri can read.
    On a day without one it names the next game instead, so the answer is never just 'no'."""
    upcoming = upcoming_listed(schools)
    games = [(s, g) for s, g in upcoming if g.date.date() == today()]
    if games:
        parts = ["One local game today." if len(games) == 1 else f"{len(games)} local games today."]
        parts += [f"{spoken_game(s, g)}." for s, g in games]
    elif upcoming:
        parts = ["No local games today.", f"Next up: {spoken_game(*upcoming[0], with_day=True)}."]
    else:
        parts = ["No local games today."]
    stale = sum(1 for s in schools if s.fetch_error)
    if stale:
        parts.append(f"{stale} schedule{'s' if stale != 1 else ''} could not be refreshed and may be out of date.")
    return " ".join(parts)


def week_text(schools: list[School], arena: list[School], days: int = 7) -> str:
    """The next `days` days of NEXT UP games, one dated sentence per line (--week). It is
    context for a language model, not for reading aloud, so it opens with today's date:
    the model needs it to resolve 'tonight' or 'Saturday'. Teams with nothing in that
    window get their next game after it, so 'when does SWIC play next?' has an answer.
    Of the later arena games only the next is named, or a tournament would list them all."""
    schools = with_arena_games(schools, arena)
    t = today()
    lines = [f"Today is {t:%A, %B %-d, %Y}. Local basketball games in the next {days} days:"]
    upcoming = upcoming_listed(schools)
    games = [(s, g) for s, g in upcoming if (g.date.date() - t).days < days]
    lines += [f"{g.date:%a %b %-d}: {spoken_game(s, g)}." for s, g in games] or ["None."]
    later: dict[str, tuple[School, Game]] = {}
    for s, g in upcoming:
        if not s.key.startswith("arena:") and s.key not in later and all(s is not shown for shown, _ in games):
            later[s.key] = (s, g)
    for s, g in upcoming_listed(arena)[:1]:
        if (g.date.date() - t).days >= days and espn_event_id(g) not in {espn_event_id(x) for _, x in later.values()}:
            later[s.key] = (s, g)
    if later:
        lines.append(f"Next home or nearby game for teams with none in the next {days} days (a team can also appear above as a visitor):")
        lines += [f"{g.date:%a %b %-d}: {spoken_game(s, g)}." for s, g in sorted(later.values(), key=lambda sg: sg[1].date)]
    stale = [s.name or s.key for s in schools if s.fetch_error]
    if stale:
        lines.append(f"Could not refresh, so these may be out of date or missing: {', '.join(stale)}.")
    return "\n".join(lines)


def print_openers(schools: list[School], first_game: Optional[date]) -> None:
    """Off-season header: countdown and each team's first home game, grouped by date."""
    print("---")
    if first_game:
        days = (first_game - today()).days
        print(f"OFF-SEASON · first tip {first_game:%b %d} ({days} day{'s' if days != 1 else ''}) | size=13 color={COLOR_MUTED}")
    else:
        print(f"SEASON OVER · final records | size=13 color={COLOR_MUTED}")
        return
    firsts: dict[date, list[tuple[School, Game]]] = {}
    for s in schools:
        up = [g for g in listed_games(s) if g.date.date() >= today()]
        if up:
            firsts.setdefault(up[0].date.date(), []).append((s, up[0]))
    if not firsts:
        return
    print(f"Season openers | size=11 color=#666666")
    for d in sorted(firsts):
        parts = [f"{short_name(s)} vs {g.opponent}" + (f" · {g.note}" if g.note else "") for s, g in firsts[d]]
        print(f"{d:%b %d}  {' · '.join(parts)} | href={firsts[d][0][1].game_url or firsts[d][0][0].url} font=Menlo size=12")


def print_title(schools: list[School], state: str, first_game: Optional[date]) -> None:
    if state == "in":
        n_today = sum(1 for s in schools for g in listed_games(s) if g.date.date() == today())
        if n_today:
            print(f"{n_today} | sfimage=basketball.fill sfcolor={COLOR_TODAY}")
        else:
            print("| sfimage=basketball")
    elif state == "pre":
        print(f"| sfimage=basketball sfcolor={COLOR_OFFSEASON}")
    else:
        print(f"| sfimage=basketball sfcolor={COLOR_OFFSEASON}")


def print_footer(notes: list[str], calendar_hint: bool = False) -> None:
    print("---")
    for n in notes:
        print(f"{n} | size=11 color={COLOR_MUTED}")
    if calendar_hint:
        print(f"Hold ⌥ on a game to add it to your calendar | size=11 color={COLOR_MUTED}")
    print(f"Refresh | refresh=true")


# --- MAIN ----------------------------------------------------------------------------

def make_session() -> aiohttp.ClientSession:
    ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    connector = aiohttp.TCPConnector(limit_per_host=FETCH_LIMIT_PER_HOST, ssl=ctx)
    return aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS))


async def gather_all(cfg: dict, rescan_arenas: bool = False) -> tuple[dict[str, list[School]], list[str]]:
    """Fetch every source. Returns ({section: schools}, notes about rankings sources)."""
    notes: list[str] = []
    cc_cfg = cfg.get("community_colleges") or {}
    small_cfg = [e for e in (cfg.get("small_colleges") or []) if isinstance(e, dict) and e.get("base")]
    async with make_session() as session:
        hs_tasks = [process_high_school(session, hs["url"], cfg) for hs in cfg["high_schools"]]
        d1_tasks = [process_college(session, c["espn_id"], cfg) for c in cfg["colleges"]]
        cc_tasks = [process_swic(session)] if cc_cfg.get("swic", True) else []
        small_tasks = [process_small_college(session, e, cfg) for e in small_cfg]
        hs, d1, cc, small, (net, net_note), (njcaa, njcaa_note), (region, region_err) = await asyncio.gather(
            asyncio.gather(*hs_tasks, return_exceptions=True),
            asyncio.gather(*d1_tasks, return_exceptions=True),
            asyncio.gather(*cc_tasks, return_exceptions=True),
            asyncio.gather(*small_tasks, return_exceptions=True),
            fetch_net_rankings(session),
            fetch_njcaa_rankings(session),
            fetch_region24(session),
        )
        # One request per level that has a team configured.
        levels = [lv for lv in SMALL_COLLEGE_POLLS if any(e.get("level") == lv for e in small_cfg)]
        polls = dict(zip(levels, await asyncio.gather(*(fetch_small_college_poll(session, lv) for lv in levels))))
        # Not in the gather above: the teams' ESPN requests would hold the connections it needs.
        arena = await process_arenas(session, cfg, rescan_arenas)

        def ok(results, keys):
            out = []
            for r, k in zip(results, keys):
                out.append(r if isinstance(r, School) else School(key=k, url="", fetch_error=f"crash: {type(r).__name__}"))
            return out

        hs = ok(hs, [h["url"] for h in cfg["high_schools"]])
        d1 = ok(d1, [f"espn:{c['espn_id']}" for c in cfg["colleges"]])
        cc = ok(cc, ["swic"])
        small = ok(small, [small_college_key(e) for e in small_cfg])

        # Vincennes and any other nationally ranked team in SWIC's conference are watched,
        # not visited: they get their own section and stay out of NEXT UP and the title.
        rival_teams = [team for team in REGION24_D1_TEAMS if team != REGION24_NAMES["swic"]
                       and (cc_cfg.get("vincennes", True) if team == REGION24_NAMES["vincennes"] else poll_rank(team, njcaa))]
        rivals = [region24_rival(team, region, region_err) for team in rival_teams]

        def region24_team(s: School) -> str:
            return REGION24_NAMES.get(s.key) or s.key.removeprefix("r24:")

        for s, c in zip(d1, cfg["colleges"]):
            s.net_rank = net_rank_for(c.get("net_name"), net)
        for s, e in zip(small, small_cfg):
            if s.level in polls:   # D3 and NAIA keep the rank from their own site
                s.ranking = small_college_rank(e, polls[s.level][0])
        for s in cc + rivals:
            s.ranking = poll_rank(region24_team(s), njcaa)
            s.record = games_record(region.get(region24_team(s), []))
        for n in (net_note, njcaa_note, *(note for _, note in polls.values()), region_err and f"Region 24: {region_err}"):
            if n:
                notes.append(n)

        state, _ = season_state(hs + d1 + cc + small)
        if state == "pre":
            last_region, _ = await fetch_region24(session, season_slug(season_start_year() - 1))
            for s in cc + rivals:
                s.last_season_record = games_record(last_region.get(region24_team(s), []))
            finals = await asyncio.gather(*(fetch_espn_last_season_record(session, c["espn_id"]) for c in cfg["colleges"]))
            for s, rec in zip(d1, finals):
                s.last_season_record = rec
            finals = await asyncio.gather(*(fetch_sidearm_last_season_record(session, e) for e in small_cfg))
            for s, rec in zip(small, finals):
                s.last_season_record = rec

    sections = {
        "il": [s for s in hs if "/mo/" not in s.key.lower()],
        "mo": [s for s in hs if "/mo/" in s.key.lower()],
        "cc": cc,
        "d1": d1,
        "small": small,
        "rivals": rivals,
        "arena": arena,
    }
    return sections, notes


async def gather_cached(cfg: dict) -> tuple[dict[str, list[School]], list[str]]:
    """gather_all, then save the healthy schools and swap in the last good copy of failed ones."""
    cached = load_cache()
    sections, notes = await gather_all(cfg)
    save_cache([s for group in sections.values() for s in group], cached)
    for name, group in sections.items():
        sections[name] = [apply_cache(s, cached) for s in group]
    return sections, notes


def local_schools(sections: dict[str, list[School]]) -> list[School]:
    """Every tracked team except the Region 24 rivals, which are watched, not visited.
    Arena games are not teams; with_arena_games adds them where they belong."""
    return [s for name, group in sections.items() if name not in ("rivals", "arena") for s in group]


async def run_menu() -> None:
    cfg = load_config()
    sections, notes = await gather_cached(cfg)
    all_schools = [s for group in sections.values() for s in group]
    local = local_schools(sections)

    state, first_game = menu_state(local, sections["arena"])

    print_title(with_arena_games(local, sections["arena"]), state, first_game)
    print_big_games(sections["arena"])
    if state == "in":
        print_next_up(local, cfg["next_up_count"], sections["arena"], sections["rivals"], cfg.get("players", []),
                      cfg["players_to_watch_count"])
    else:
        print_openers(local, first_game)
    print_section(sections["il"], "IL", "ILLINOIS HIGH SCHOOLS", state, cfg)
    print_section(sections["mo"], "MO", "MISSOURI HIGH SCHOOLS", state, cfg)
    print_section(sections["cc"], "", "COMMUNITY COLLEGE", state, cfg)
    print_section(sections["d1"], "", "DIVISION I", state, cfg)
    print_section(sections["small"], "", "DIVISION II · III · NAIA", state, cfg)
    print_rivals(sections["rivals"], state, cfg)
    problems = [f"⚠️ {s.name or s.key}: {s.fetch_error}" for s in all_schools if s.fetch_error]
    has_upcoming = any(g.date.date() >= today() for s in local + sections["arena"] for g in listed_games(s))
    if cfg.get("players"):   # an unstarred team may just have nobody listed, so say where stars come from
        notes.append(f"★ = ranked player, from a hand-kept list checked {cfg.get('players_checked', '(no date)')}")
    print_footer(problems + notes + no_big_games_note(sections["arena"], cfg), calendar_hint=has_upcoming)


async def run_today() -> None:
    sections, _ = await gather_cached(load_config())
    print(today_text(with_arena_games(local_schools(sections), sections["arena"])))


async def run_week() -> None:
    sections, _ = await gather_cached(load_config())
    print(week_text(local_schools(sections), sections["arena"]))


async def run_check() -> int:
    cfg = load_config()
    sections, notes = await gather_all(cfg, rescan_arenas=True)
    arena = sections.pop("arena")
    failures = 0
    print(f"{'STATUS':6} {'TEAM':30} {'ROWS':>4} {'GAMES':>5} {'HOME':>4}  RECORD  RANK   DETAIL")
    for group in sections.values():
        for s in group:
            problem = s.problem or (f"warning: {s.warning}" if s.warning else None)
            status = "FAIL" if s.problem else ("WARN" if s.warning else "OK")
            failures += bool(s.problem)
            home = len(listed_games(s))
            rank = f"NET {s.net_rank}" if s.net_rank else (f"#{s.ranking}" if s.ranking else "-")
            print(f"{status:6} {(s.name or s.key)[:30]:30} {s.rows_seen:4d} {s.rows_parsed:5d} {home:4d}  {(s.record or '-'):7} {rank:6} {problem or ''}")
            failures += bool(s.warning)
    arena_error = next((s.fetch_error for s in arena if s.fetch_error), None)
    failures += bool(arena_error)
    print(f"{'FAIL' if arena_error else 'OK':6} St. Louis arenas: {sum(len(s.schedule) for s in arena)} games "
          f"in the next {ARENA_SCAN_DAYS} days {arena_error or ''}".rstrip())
    for n in notes + unmatched_players(local_schools(sections), cfg.get("players", [])):
        print(f"NOTE   {n}")
    state, first_game = menu_state(local_schools(sections), arena)
    print(f"season state: {state}" + (f", first game {first_game}" if first_game else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(asyncio.run(run_check()))
    if "--today" in sys.argv:
        asyncio.run(run_today())
        sys.exit()
    if "--week" in sys.argv:
        asyncio.run(run_week())
        sys.exit()
    asyncio.run(run_menu())
