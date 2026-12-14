"""Unit tests for helpers that don't need the HTTP stack."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from tvdb_agent import keys, mapper, matching, orders
from tvdb_agent.cache import TTLCache
from tvdb_agent.config import ConfigError, build_settings
from tvdb_agent.i18n import to_tvdb_language


@pytest.mark.parametrize(
    "value,expected",
    [
        ("aired", "official"), ("Aired Order", "official"), ("tvdbAiring", "official"), ("official", "official"),
        ("DVD", "dvd"), ("tvdbDvd", "dvd"), ("dvd-order", "dvd"), ("absolute", "absolute"), ("abs", "absolute"),
        ("alt", "alternate"), ("altdvd", "altdvd"), ("alt2", "alttwo"), ("default", "default"), ("2", "dvd"),
        ("tmdbAiring", None), ("", None), (None, None), ("bogus", None),
    ],
)
def test_parse_order(value, expected):
    assert orders.parse_order(value) == expected


def test_series_orders_and_season_types():
    series = {
        "defaultSeasonType": 2,
        "seasonTypes": [{"id": 1, "type": "official", "name": "Aired Order"}, {"id": 2, "type": "dvd", "name": "DVD Order"}],
        "seasons": [
            {"number": 1, "type": {"id": 1, "type": "official", "name": "Aired Order"}},
            {"number": 1, "type": {"id": 2, "type": "dvd", "name": "DVD Order"}},
            {"number": 1, "type": {"id": 4, "type": "alternate", "name": "Alternate Order", "alternateName": "Netflix"}},
        ],
    }
    assert orders.series_default_order(series) == "dvd"
    assert orders.series_available_orders(series) == ["dvd", "official", "alternate"]
    st = orders.plex_season_types(series, first="official")
    assert [s["id"] for s in st] == ["tvdbAiring", "tvdbDvd", "tvdbAlternate"]
    assert st[2]["title"] == "TheTVDB (Alternate Order (Netflix))"


@pytest.mark.parametrize(
    "value,expected",
    [("en-US", "eng"), ("en", "eng"), ("de-DE", "deu"), ("pt-BR", "pt"), ("pt-PT", "por"), ("zh-TW", "zhtw"),
     ("zh-CN", "zho"), ("ja", "jpn"), ("eng", "eng"), ("", None), (None, None)],
)
def test_language_mapping(value, expected):
    assert to_tvdb_language(value) == expected


def test_keys_roundtrip():
    assert keys.parse_key(keys.show_key(5)) == keys.Key("show", 5)
    assert keys.parse_key(keys.season_key(5, "dvd", 0)) == keys.Key("season", 5, "dvd", season=0)
    assert keys.parse_key(keys.episode_key(5, "absolute", 77)) == keys.Key("episode", 5, "absolute", episode_id=77)
    assert keys.parse_key("series-x") is None
    assert keys.parse_key("../etc") is None


def test_parse_tags_and_guids():
    hints = keys.parse_tags("Show (2001) {imdb-tt123} [tvdbid-42] {tmdb-9}")
    assert [(h.source, h.value) for h in hints] == [("tvdb", "42"), ("imdb", "tt123"), ("tmdb", "9")]
    assert keys.strip_tags("Show {tvdb-42}") == "Show"
    own = keys.parse_guid("tv.plex.agents.custom.foo.bar://show/series-42")
    assert (own.source, own.value, own.kind) == ("own", "series-42", "show")
    assert keys.parse_guid("themoviedb://99").source == "tmdb"
    assert keys.parse_guid("plex://show/abc") is None


def test_parse_id_title():
    def hint(text):
        h = keys.parse_id_title(text)
        return (h.source, h.value) if h else None

    assert hint("tvdb-121361") == ("tvdb", "121361")
    assert hint(" tvdbid=42 ") == ("tvdb", "42")
    assert hint("imdb-tt0944947") == ("imdb", "tt0944947")
    assert hint("tmdb-1399") == ("tmdb", "1399")
    assert hint("TVDB://121361") == ("tvdb", "121361")
    assert hint("themoviedb://1399") == ("tmdb", "1399")
    assert hint("Show {tvdb-42}") is None
    assert hint("tvdb-42 Show") is None
    assert hint("Galaxy Patrol") is None
    assert hint(None) is None


def test_external_guids_keep_only_usable_ids():
    rows = [
        {"id": "tt123", "sourceName": "IMDB"},
        {"id": "1399", "sourceName": "TheMovieDB.com"},
        {"id": "tv/1399", "sourceName": "TheMovieDB.com"},
        {"id": "nm1", "sourceName": "IMDB"},
    ]
    assert mapper.external_guids(rows) == [{"id": "imdb://tt123"}, {"id": "tmdb://1399"}]


def test_year_from_path():
    path = "TV/Tracker (2024)/Season 01/Tracker (2024) - S01E01.mkv"
    assert matching.year_from_path(path, "Tracker") == 2024
    assert matching.year_from_path("Anime\\Berserk [2016]\\e1.mkv", "Berserk") == 2016
    assert matching.year_from_path("TV/Trackers (2020)/e1.mkv", "Tracker") is None
    assert matching.year_from_path("TV/Tracker/e1.mkv", "Tracker") is None
    assert matching.year_from_path(None, "Tracker") is None


def test_alias_counts_a_little_less_than_a_name():
    assert matching.score("Berserk", 2016, ["Berserk"], 2016) == 100
    assert matching.score("Berserk", 2016, ["Berserk in the Pioneers' Waters"], 2016, aliases=["Berserk"]) == 96


def test_title_similarity_ignores_years_and_ranks_articles_just_below_exact():
    assert matching.title_similarity("Berserk", ["Berserk (2016)"]) == 1.0
    assert matching.title_similarity("Doctor Who (2005)", ["Doctor Who"]) == 1.0
    assert matching.title_similarity("War of the Worlds", ["War of the Worlds"]) == 1.0
    assert matching.title_similarity("War of the Worlds", ["The War of the Worlds"]) == matching.ARTICLE_MATCH
    assert matching.title_similarity("1899", ["1899"]) == 1.0


def test_names_in_other_languages_count_a_little_less():
    full = matching.score_points("Prison School", 2015, ["Prison School"], 2015)
    other = matching.score_points("Prison School", 2015, ["Prison School (MBS)"], 2015, others=["Prison School"])
    assert full == 100 and 95 < other < 100


def test_matching_scores():
    assert matching.normalize("The Office (US)") == "office us"
    assert matching.normalize("Amélie & Co.") == "amelie and co"
    assert matching.split_year("Doctor Who (2005)") == ("Doctor Who", 2005)
    exact = matching.score("Doctor Who", 2005, ["Doctor Who"], 2005)
    wrong_year = matching.score("Doctor Who", 2005, ["Doctor Who"], 1963)
    other = matching.score("Doctor Who", 2005, ["Doctor Foster"], 2005)
    assert exact == 100 and exact > wrong_year and exact > other


def test_config_validation():
    with pytest.raises(ConfigError):
        build_settings({"provider": {"identifier": "com.example.tvdb"}}, env=False)
    with pytest.raises(ConfigError):
        build_settings({"profiles": {"bad-name": {}}}, env=False)
    with pytest.raises(ConfigError):
        build_settings({"profiles": {"global": {}}}, env=False)
    with pytest.raises(ConfigError):
        build_settings({"show_overrides": {"123": "sideways"}}, env=False)
    with pytest.raises(ConfigError):
        build_settings({"profiles": {"x": {"episode_order": "nope"}}}, env=False)
    with pytest.raises(ConfigError):
        build_settings({"profiles": {"x": {"identifier": "tv.plex.agents.custom.tvdbcustomagent"}}}, env=False)
    s = build_settings({"show_overrides": {"123": "Aired", 456: "tvdbDvd"}, "defaults": {"language": "fr-FR"}}, env=False)
    assert s.show_overrides == {123: "official", 456: "dvd"}
    assert s.language == "fra"
    assert s.profile("dvd").identifier == "tv.plex.agents.custom.tvdbcustomagent.dvd"
    s = build_settings({"provider": {"builtin_profiles": False}}, env=False)
    assert s.profile("dvd") is None


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("TVDB_API_KEY", "from-env")
    monkeypatch.setenv("DEFAULT_EPISODE_ORDER", "dvd")
    monkeypatch.setenv("PROVIDER_IDENTIFIER", "tv.plex.agents.custom.me.tvdb")
    s = build_settings({"tvdb": {"api_key": "from-file"}})
    assert s.tvdb_api_key == "from-env"
    assert s.root.episode_order == "dvd"
    assert s.profile("absolute").identifier == "tv.plex.agents.custom.me.tvdb.absolute"


def test_cache_coalesces_concurrent_fetches():
    cache = TTLCache(max_entries=2)
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return calls

    async def run():
        return await asyncio.gather(*(cache.get_or_fetch("k", 60, fetch) for _ in range(5)))

    assert asyncio.run(run()) == [1] * 5
    assert calls == 1
    cache.set("a", 1, 60)
    cache.set("b", 2, 60)
    assert len(cache) == 2 and cache.get("k") == (False, None)  # LRU eviction


def test_cache_failure_is_not_cached():
    cache = TTLCache()
    attempts = 0

    async def boom():
        nonlocal attempts
        attempts += 1
        raise RuntimeError("x")

    async def run():
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await cache.get_or_fetch("k", 60, boom)

    asyncio.run(run())
    assert attempts == 2


def test_example_config_loads():
    from pathlib import Path

    from tvdb_agent.config import load_settings

    path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    s = load_settings(path, env=False)
    assert s.tvdb_api_key == "your-tvdb-v4-api-key"
    assert s.profile("anime").episode_order == "absolute"
    assert s.profile("anime").identifier == "tv.plex.agents.custom.tvdbcustomagent.anime"


def test_query_variants():
    assert matching.query_variants("Hanaori San Still Wants to Fight in the Next Life") == [
        "Hanaori-San Still Wants to Fight in the Next Life",
        "Hanaori San Still Wants to",
        "Fight in the Next Life",
    ]
    assert matching.query_variants("I Became a Legend After My 10 Year Long Last Stand") == [
        "I Became a Legend After My",
        "10 Year Long Last Stand",
    ]
    assert matching.query_variants("Kaguya Sama Love Is War") == ["Kaguya-Sama Love Is War", "Kaguya Sama Love", "Is War"]
    assert matching.query_variants("Galaxy Patrol") == []
    assert matching.query_variants("Oshi no Ko") == []  # short titles aren't split


# ------------------------------------------------------------ per-user logs
def _record(msg, *args, level=logging.INFO, name="tvdb_agent.test"):
    return logging.LogRecord(name, level, __file__, 1, msg, args, None)


def test_private_log_values_print_in_full_and_redact_to_placeholders():
    from tvdb_agent.userlog import private, private_error, private_fields, private_query, render

    rec = _record("Matched %r (%s) to TVDB %s %r, score %s", private("Dark Show"), 2016, 307111,
                  private("Dark Show (2016)", "name"), 98)
    assert render(rec) == "Matched 'Dark Show' (2016) to TVDB 307111 'Dark Show (2016)', score 98"
    assert render(rec, redacted=True) == "Matched <title> (2016) to TVDB 307111 <name>, score 98"
    assert str(private("x")) == "x" and f"{private('x')!r}" == "'x'"  # unchanged outside the per-user log

    body = {"type": 2, "title": "Dark Show", "year": 2016, "filename": "/mnt/me/Dark Show/S01E01.mkv", "guid": None}
    rec = _record("match request: %s", private_fields(body))
    assert "Dark Show" in render(rec) and "/mnt/me" in render(rec)
    assert render(rec, redacted=True) == ("match request: {'type': 2, 'title': <title>, 'year': 2016, "
                                          "'filename': <filename>, 'guid': None}")

    query = private_query("?includeChildren=1&title=Dark%20Show&X-Plex-Language=en")
    assert str(query) == "?includeChildren=1&title=Dark%20Show&X-Plex-Language=en"
    assert query.redacted() == "?includeChildren=1&title=<title>&X-Plex-Language=en"

    err = private_error("could not reach Plex at https://1-2-3-4.abc.plex.direct:32400: ConnectTimeout")
    assert err.redacted() == "could not reach Plex at <url>: ConnectTimeout"
    assert render(_record("%s and %d%%", "a", 5), redacted=True) == "a and 5%"


def test_console_keeps_users_routine_lines_out_and_redacts_the_rest():
    from tvdb_agent.userlog import ConsoleFilter, bind, private, unbind

    quiet, debug = ConsoleFilter(), ConsoleFilter(show_all=True)
    server = _record("Authenticated with TheTVDB")
    assert quiet.filter(server) and server.getMessage() == "Authenticated with TheTVDB"

    token = bind(None, 7)
    try:
        assert not quiet.filter(_record("Matched %r", private("Dark Show")))
        warning = _record("TVDB search for %r failed: %s", private("Dark Show"), "400", level=logging.WARNING)
        assert quiet.filter(warning)
        assert warning.getMessage() == "[user 7] TVDB search for <title> failed: 400"
        assert quiet.filter(warning) and warning.getMessage().count("[user 7]") == 1  # a second handler
        info = _record("Matched %r", private("100% Dark"))
        assert debug.filter(info) and info.getMessage() == "[user 7] Matched <title>"
    finally:
        unbind(token)


def test_user_log_store_keeps_the_newest_lines(tmp_path, monkeypatch):
    from tvdb_agent import userlog

    store = userlog.UserLogStore(tmp_path, max_lines=3, max_days=1)
    for i in range(5):
        store.add(1, "INFO", f"line {i}", f"redacted {i}")
    store.add(2, "WARNING", "bob's", "bob's redacted")
    assert [l["text"] for l in store.lines(1)] == ["line 2", "line 3", "line 4"]
    assert [l["text"] for l in store.lines(1, redacted=True)] == ["redacted 2", "redacted 3", "redacted 4"]
    assert store.lines(2) == [{"time": store.lines(2)[0]["time"], "level": "WARNING", "text": "bob's"}]

    store.add(3, "INFO", "old", "old", when=time.time() - 2 * 86400)
    assert store.lines(3) == []  # older than max_days
    store.delete_user(1)
    assert store.lines(1) == []
    store.close()
    reopened = userlog.UserLogStore(tmp_path, max_lines=3)
    assert [l["text"] for l in reopened.lines(2)] == ["bob's"]
    reopened.close()


def test_user_log_handler_only_keeps_lines_of_a_bound_user(tmp_path):
    from tvdb_agent import userlog

    store = userlog.UserLogStore(tmp_path)
    logger = logging.getLogger("tvdb_agent.test_userlog")
    logger.info("before anyone")
    token = userlog.bind(store, 5)
    try:
        logger.info("No match for %r", userlog.private("Dark Show"))
        logger.debug("debug lines are not kept")
        with userlog.server_line():
            logger.info("the server's own line")
    finally:
        userlog.unbind(token)
    logger.info("after")
    assert [(l["level"], l["text"]) for l in store.lines(5)] == [("INFO", "No match for 'Dark Show'")]
    assert [l["text"] for l in store.lines(5, redacted=True)] == ["No match for <title>"]
    store.close()
