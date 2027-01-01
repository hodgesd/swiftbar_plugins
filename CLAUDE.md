# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a collection of SwiftBar/xBar plugins written in Python that display various information in the macOS menu bar. SwiftBar/xBar reads the stdout output from these scripts and renders them as menu bar items using a special formatting syntax.

## Development Setup

**Package Manager**: This project uses `uv` for dependency management.

**Bootstrap environment**:
```bash
just bootstrap
```

**Dependencies**: Managed via `pyproject.toml`:
- `aiohttp` - Async HTTP requests
- `avwx-engine` - Aviation weather (METAR) data
- `beautifulsoup4` - HTML parsing
- `feedparser` - RSS/Atom feed parsing
- `pydantic` - Data validation
- `requests` - HTTP requests

## Plugin Architecture

### SwiftBar Output Format

All plugins follow SwiftBar's stdout-based rendering format:
- First line: Menu bar icon/text
- `---` separator: Starts dropdown menu items
- `--` prefix: Creates submenu items (can be nested)
- Special parameters: `href=`, `color=`, `tooltip=`, `refresh=true`, `length=`, `trim=true`
- Interactive commands: `bash='path' param1='value' terminal=false refresh=true`

### Plugin Naming Convention

Filenames use format: `name.{interval}.py` where interval is:
- `1d` - Daily
- `6hr` - Every 6 hours
- `120m` - Every 120 minutes
- etc.

### Plugin Structure Patterns

**Shebang**: All plugins start with:
```python
#!/Users/hodgesd/PycharmProjects/swiftbar_plugins/.venv/bin/python3.12
```

**Metadata**: SwiftBar/xBar metadata in comments:
```python
# <xbar.title>Plugin Title</xbar.title>
# <xbar.version>v1.0</xbar.version>
# <xbar.author>Author Name</xbar.author>
# <xbar.desc>Description</xbar.desc>
# <xbar.dependencies>python,requests</xbar.dependencies>
```

**Common Patterns**:
1. **News/RSS aggregators**: Use `feedparser` or `BeautifulSoup` to scrape headlines, display with date stamps and URLs
2. **Interactive plugins**: Accept command-line arguments to handle user interactions (add/remove items, configuration)
3. **Async fetching**: Modern plugins use `asyncio` and `aiohttp` for concurrent data fetching (see `tech_news.py`)
4. **Data validation**: Newer plugins use `Pydantic` models for structured data (see `news.6hr.py`)

### Key Plugin Examples

**airport-wx.py**: Interactive METAR display with configuration management
- Uses JSON config files in SwiftBar's data directory
- Command-line interface for add/remove operations
- Color-coded flight rules (VFR=green, IFR=red, MVFR=blue, LIFR=purple)

**tech_news.py**: Async aggregator combining multiple sources
- Fetches Techmeme, Hacker News, and Lobsters concurrently
- Uses `StringIO` buffers and `asyncio.gather()` for parallel fetching
- Implements headline trimming with tooltips for full text

**news.6hr.py**: RSS/HTML parser with Pydantic models
- Defines `Article` and `NewsSource` models with validation
- Supports both RSS feeds and HTML scraping
- Date parsing with recency filtering (7 days by default)

**bball.6h.py**: Local basketball schedules (MaxPreps, ESPN API, SWIC, Vincennes, NJCAA GraphQL, Sidearm school sites)
- D2 / D3 / NAIA schools come from their own Sidearm athletics sites via `parse_sidearm_schedule`; add one with a `small_colleges` entry (`name`, `level`, `base`, and `poll_names` if a poll spells it differently)
- Their ranks ("[D3 #3]", "D3 #3 WashU" in NEXT UP): D2 from the NABC Top 25 on ncaa.com (`parse_poll_table`). D3 and NAIA come from the "#3 Basketball" link in a school's own site menu, if it puts one there (`parse_sidearm_site_rank`), ignored until the season's first result, because d3hoops.com (HTTP 202) and naia.org (HTTP 403) answer scripts with a bot challenge, and ncaa.com only links to the D3hoops poll
- REGION 24 RIVALS: Vincennes plus any other Region 24 Division I team (SWIC's conference) in the NJCAA DI poll, watched for rank, record and recent results only. Their games never reach NEXT UP, the openers, the season state or the title count. Games and records for all of them, and SWIC's record, come from one request: the Region 24 schedule RSS feed (`schedule?print=rss`, `parse_region24_feed`). The site's web pages and govutrailblazers.com answer scripts with an AWS bot challenge (HTTP 202), so don't go back to scraping them. The feed doesn't label divisions, so SWIC's conference is the `REGION24_D1_TEAMS` constant; poll and feed names are matched by `poll_rank` (punctuation differs)
- MaxPreps embeds its data in `self.__next_f.push` scripts since December 2026 (`_next_data` reads both that and the old `__NEXT_DATA__`). Without it only the HTML table is left, which has no record, rank or neutral sites, so that case sets a warning that `--check` reports
- BIG GAMES IN ST. LOUIS: every D1 game at the `arenas` venues (Chaifetz Arena 1947, Enterprise Center 1839) in the next 60 days, whoever plays, except tracked teams' own home games. With none, the footer says so (`no_big_games_note`). Games shown there are left out of NEXT UP; `--today` / `--week` include them once. ESPN has no venue filter, rejects date ranges and silently cuts a month request at 1000 games, so `process_arenas` reads one scoreboard per day: a full scan on the first refresh of each day (cached per Mac in `bball_arenas.json`), only today's scoreboard on other refreshes
- NEXT UP puts each team's rank in front of its name, the same rank its section row shows (`rank_tag`: HS class rank "4A #20", D1 NET else AP, JUCO poll, "D3 #3" for D2 / D3 / NAIA; a HS state rank is left out). An opponent is ranked only when it is one of ours, rivals included ("#2 Vincennes University at #9 SWIC"); `--today` / `--week` stay unranked
- ★ marks ranked high school players on upcoming games: after either team's name in NEXT UP, after the opponent's in a team's submenu (its own players are listed at the top), with class, rank and commitment in the row's tooltip. They come from the hand-kept `players` list in `DEFAULT_CONFIG`; a `players` list in `bball.json` replaces it whole. Update both `players` and `players_checked` when the rankings change, spell `school` as MaxPreps does (`--check` notes one that matches nothing), and delete a player who is hurt or transfers. Graduated classes hide themselves. PLAYERS TO WATCH, under NEXT UP, is the next `players_to_watch_count` (5) starred games that NEXT UP doesn't reach yet. Stars never change the order of games, and `--today` / `--week` leave them out. Sources: 247Sports Composite, the free top five on Prep Hoops, the Sun-Times top 50
- Pure `parse_*` functions per source, tested in `tests/test_bball_parsers.py` against trimmed fixtures
- `./bball.6h.py --check` prints rows seen / games parsed per source and exits 1 on any failure; run it before the season
- `./bball.6h.py --today` prints today's NEXT UP games (rivals excluded) as plain sentences for the iPhone Shortcut "Local games" (Run Script over SSH → Show Result, which Siri reads aloud by voice and shows when tapped); on a day without a game it names the next one, and it says when a schedule came from the stale cache. Spoken text lives in `today_text` / `spoken_game`
- `./bball.6h.py --week` prints the next 7 days of the same games, one dated line each under a "Today is …" line, as context for a Shortcut's Use Model action to answer a dictated question (`week_text`); teams with nothing in those 7 days get their next game after them, so "when does SWIC play next?" has an answer
- Teams in `~/.config/swiftbar-plugins/bball.json` (defaults in `DEFAULT_CONFIG`); last-good cache in `~/.cache/swiftbar-plugins/`
- `BBALL_FAKE_TODAY=YYYY-MM-DD` renders the in-season / off-season layouts on any day

**nba.1h.py**: NBA league tracker with tracked players (all ESPN)
- League first: the menu bar counts today's whole slate (orange while any game is live) and the dropdown leads with it. Tracked players (`players`, ESPN athlete IDs — LeBron 1966 and Harden 3992 by default) are a section under it, not the subject; their teams are re-derived from `athlete.team` every run, so a trade needs no config edit
- Endpoints and their traps, all probed 2026-10-25: scoreboard scores are strings but team-schedule scores are `{value, displayValue}`, and the records differ the same way (`records[].summary` vs `record[].displayValue`); the two also use different `broadcasts` shapes (`{market: "away", names: []}` vs `{market: {type: "National"}, media: {shortName}}`). Standings `entries` arrive unsorted, so rows are re-sorted by `playoffSeed`. Leaders categories must be matched by `name` (`pointsPerGame`), never `abbreviation` — PTS is shared by the per-game and the season-total category
- Career points for the milestone line come from `/athletes/{id}/stats` → `categories[name=totals].totals` (last column), not from GP × PPG
- Leaders abbreviations are not the overview endpoint's average labels, so the tracked-player row under a top ten translates via `LEADER_AVERAGE_LABELS` (MPG → MIN). 3PM has no overview average and is averaged from the game log's `3PT` makes; PER has no source at all and gets no row
- Days are decided in the configured zone (`set_zone`, called by both entry points), never the machine's, because every tipoff is converted to it. ESPN's "today" scoreboard is a UTC-ish day, so it routinely holds games that tipped the previous evening in Central — which is why a cached slate is dated by when it was *fetched* (the cache stamp), not by its tipoffs, and is dropped once that day is over. Every other cached section stays useful for days
- Menu: TODAY/LIVE slate → MY GUYS (averages, last-N game log, season highs, milestone, team standing, injury) → NEXT UP + HEAD TO HEAD → LEAGUE LEADERS → STANDINGS. Every Menlo table's header and rows come from one shared row builder (`slate_row`, `log_row`, `standings_row`, `leader_row`) so they cannot drift; `scrub()` deliberately keeps leading spaces because that is what aligns the columns. A slate row's numeric column is a record before tip and the score after, so its header reads REC, SCORE, or REC/SC for a mixed slate. `DIMMED` is empty on purpose (secondary text follows the system label color); rows meant to recede — finished games, seeds below the play-in — use `MUTED`
- `sf_symbol` config defaults to `figure.basketball` (a dribbling figure) to stay distinct from bball.6h.py's `basketball`
- `./nba.1h.py --check` prints per-source counts and exits 1 on failure; tests in `tests/test_nba_parsers.py`. Config `~/.config/swiftbar-plugins/nba.json`, per-section last-good cache in `~/.cache/swiftbar-plugins/nba_cache.json`, `NBA_FAKE_TODAY` / `NBA_NO_CACHE` for testing
- The interval is fixed at 1h by the filename; SwiftBar cannot speed a plugin up for a live game, so use the dropdown's Refresh for a live score

**home_comps_uv.8hr.py**: Neighborhood comps from Redfin (stdlib only)
- Redfin map-search JSON (`stingray/api/gis`) with a bounding `poly` around the home; `mpt=99` is required or the polygon is ignored. Status 9 = active + coming soon, 130 = pending, 9 + `sold_within_days` = sold
- The CSV endpoint returns no rows for the St. Louis MLS, and autocomplete / initialInfo return 403; the Redfin Estimate comes from the `stingray/api/home/details/avm` JSON (property id from the home URL) because the HTML home page gets an AWS WAF challenge (202). Year built isn't in the AVM, so it comes from the home lookup in `location.json`. Redfin requests are spaced `REDFIN_GAP` (1.5s) apart
- Home lat/lon come from the US Census geocoder and the home URL from a tiny-box sold-history search, both cached in `location.json`
- `listings_state.json` tracks first-seen dates and prices for the NEW and price-change badges; failed fetches fall back to the last good cache
- Results carry `uiPropertyType` (same codes as the `uipt` filter: 1 house, 2 condo, 3 townhouse, 5 land); `property_types` in config defaults to houses. Sold results have no list price or DOM, so sale-to-list / days-to-sell come from `listings_state.json` and fill in over time
- `listings_state.json` also keeps a daily Redfin Estimate history for the trend line
- Comps value: the 5 most similar sales in the last `comp_days` (default 365) within 75–133% of the home's sqft; each price is grown `appreciation` %/yr since sale and adjusted `SIZE_ADJ` ($50) per sqft toward the home's size, then the median gets `BED_ADJ` per extra bedroom. Scaling median $/sf by sqft was dropped because larger comps sell for less per sqft. It's the menu bar value unless `title` is `"redfin"`, falling back to the Redfin Estimate when no comps qualify
- Subdivisions come from Redfin's `location` field (MLS subdivision, free text); when it's empty or just the city, the St. Clair County parcel layer is queried by point and cached forever in `subdivisions.json`. `exclude_subdivisions` / `subdivision` match case-insensitive substrings, and exclusion wins (e.g. "Spyglass Vlg/Orchards")
- Menu layout (v2.3): the home is one title line (click → Redfin), then comps and estimate lines. The on-market table ("6 PENDING · 8 ACTIVE") puts pending rows (PEND, teal) above active ones, and SOLD is another. Addresses print without the street type (`short_address`; tooltips keep it) and every date is mm/dd/yy (`fmt_date`). Each table's title line doubles as its column header (Menlo-Bold, padded to line up) and links to Redfin's view-all search. Prices print as `$307K` via `fmt_short`. Colors are `color=<light>,<dark>` pairs so day mode stays readable; the comps submenu is a Menlo table with a header row and `short_subdiv` names (display only; matching uses the raw name)
- `./home_comps_uv.8hr.py --check` prints per-source counts and exits 1 on failure

**cprt.1h.py**: Chief Pilots Roundtable topics you haven't posted in yet (stdlib only, read-only — never log in or post)
- Invision Community RSS has no author field, so it diffs two member-keyed feeds: the forum's Latest Topics RSS minus an Activity Stream RSS (Topics, Ownership "Content I have posted in", Show me "Content items only"). Both sort by last activity, so the diff is exact within the latest 25 topics
- Feed URLs carry a private key: `CPRT_FEED_URL` / `CPRT_POSTED_FEED_URL`, or the sops-nix files `/run/secrets/cprt-feed-url` and `/run/secrets/cprt-posted-feed-url`
- HTML pages are login-gated behind a Cloudflare challenge and the host 429s request bursts; keep it to the two feed requests per run. Fetch attempts (good or failed) are at least `MIN_FETCH_INTERVAL` (5 min) apart, so wake / Refresh reruns replay the cache. A failed fetch shows the last good pair from `~/.cache/swiftbar-plugins/cprt/`, marked stale
- `./cprt.1h.py --check` prints per-feed counts and exits 1 on failure; tests in `tests/test_cprt.py`

**market_indices_uv.30m.py**: Five ETF proxies (VOO, QQQ, IWM, VXUS, GLD) with 50/200 EMA dip labels (yfinance, PEP 723 script)
- Labels say how far price sits below its EMAs (`DIP >5%`, `DIP`, `PULLBACK`); they were `STRONG BUY` / `BUY` / `ACCUMULATE` until v3.3 / v3.5, renamed because a dip below the 200 EMA is not a reliable buy signal. Each row also shows that 200 EMA distance (`· 200d -3.4%`), and `DIP >5%` is orange, not green. `WATCH` is purple so it can't be mistaken for `DIP >5%`. A Key submenu above Refresh lists every label from `SIGNAL_MEANINGS`; keep that in step with `evaluate_signal` (v3.4)
- `HISTORY_PERIOD` is `2y` because the EMA is SMA-seeded over 200 closes: with `1y` (252 closes) the "200 EMA" still carried 59% of the seed and read GLD 3% high, flipping its signal
- yfinance returns an empty table instead of raising when Yahoo is unreachable, so `main` merges fresh rows over cached ones and saves that merged result only when the fetch returned something, so a partial fetch can't drop symbols from the cache; any cached row turns the footer into an orange "cached …, fetch failed" line. The footer also shows the oldest close date when it isn't today (weekends, holidays)
- The menu bar is the icon alone, no text: it points down and tints red when the S&P (VOO) is down on the day, green when up, orange when any row is cached
- `./market_indices_uv.30m.py --check` prints per-symbol close date / price / 200 EMA distance / signal and exits 1 (FAIL line, no traceback) if the fetch fails or a symbol or its 200 EMA is missing; cache regression tests in `tests/test_market_indices.py`

## Configuration Management

Plugins that need persistent configuration use:
- `os.getenv('SWIFTBAR_PLUGIN_DATA_PATH')` to locate SwiftBar's data directory
- JSON files for storing user preferences (e.g., airport codes, feed URLs)
- Helper functions: `load_config()`, `save_config()` pattern

## Development Commands

**Lock dependencies** (update requirements.txt from requirements.in):
```bash
just lock
```

Note: The project is transitioning from `requirements.in/txt` to `pyproject.toml` + `uv.lock`. Some older workflows may reference requirements files, but new development should use `pyproject.toml`.

## Testing Plugins

**Run the parser tests** (bball, nba, home_comps, deals, cprt, market_indices):
```bash
uv run --with pytest --with aiohttp --with beautifulsoup4 --with truststore pytest tests/
```

**Test a plugin manually**:
```bash
python plugin_name.py
```

This outputs the SwiftBar menu format to stdout. Verify:
- First line is the menu bar text/icon
- `---` separators are in the right places
- Menu items use correct SwiftBar syntax (`href=`, `color=`, etc.)

**Test interactive features**:
```bash
python plugin_name.py command arg1 arg2
```

For example, testing airport addition:
```bash
python airport-wx.py add KSTL
```

## Creating New Plugins

When creating new plugins:
1. Copy shebang and metadata structure from existing plugins (use `tech_news.py` or `news.6hr.py` as templates)
2. Use appropriate data fetching library (async `aiohttp` for speed, `requests` for simplicity)
3. Implement error handling with fallback error messages in SwiftBar format (errors should still render as menu items)
4. For interactive plugins, handle command-line arguments in `if __name__ == '__main__'` block
5. Test output manually by running script - verify SwiftBar formatting renders correctly
6. Use SF Symbols for menu bar icons (e.g., `􀤦` for news, `✈️` for aviation)
