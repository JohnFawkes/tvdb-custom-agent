"""Tests for POST /library/metadata/matches."""

from __future__ import annotations

import pytest
from conftest import items, one

ROOT_ID = "tv.plex.agents.custom.tvdbcustomagent"
MATCH = "/library/metadata/matches"


def test_match_show_by_title_and_year(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "year": 2001}))
    assert md["ratingKey"] == "series-1000"
    assert md["guid"] == f"{ROOT_ID}://show/series-1000"
    assert md["score"] >= 90
    assert md["Genre"]  # best match carries full metadata


def test_match_show_without_year_prefers_exact_title(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol"}))
    assert md["ratingKey"] == "series-1000"


def test_match_show_title_with_year_suffix(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol (2001)"}))
    assert md["ratingKey"] == "series-1000"


def test_match_manual_returns_ranked_list(client):
    found = items(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "manual": 1}))
    assert [m["ratingKey"] for m in found] == ["series-1000", "series-2000"]
    assert found[0]["score"] > found[1]["score"]
    assert found[1]["year"] == 2010
    assert found[1]["guid"] == f"{ROOT_ID}://show/series-2000"


def test_match_include_children(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "year": 2001, "includeChildren": 1}))
    assert [c["index"] for c in md["Children"]["Metadata"]] == [0, 1, 2]


def test_match_include_children_with_episode_order(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "includeChildren": 1, "episodeOrder": "tvdbAbsolute"}))
    assert [c["ratingKey"] for c in md["Children"]["Metadata"]] == ["season-1000-absolute-1"]


def test_match_tvdb_tag_in_filename_skips_search(client, fake):
    body = {"type": 2, "title": "Something Else", "filename": "TV Shows/Galaxy Patrol (2001) {tvdb-1000}/S01E01.mkv"}
    md = one(client.post(MATCH, json=body))
    assert md["ratingKey"] == "series-1000"
    assert md["score"] == 100
    assert fake.count("/search") == 0


def test_match_by_tvdb_guid(client):
    assert one(client.post(MATCH, json={"type": 2, "title": "x", "guid": "tvdb://1000"}))["ratingKey"] == "series-1000"


def test_match_by_imdb_guid(client):
    assert one(client.post(MATCH, json={"type": 2, "title": "x", "guid": "imdb://tt7000001"}))["ratingKey"] == "series-1000"


def test_match_title_that_is_only_an_id(client, fake):
    # What Plex's Fix Match box and plexapi's library.getGuid() send.
    assert one(client.post(MATCH, json={"type": 2, "title": "tvdb-1000"}))["ratingKey"] == "series-1000"
    assert one(client.post(MATCH, json={"type": 2, "title": "tvdb://1000"}))["ratingKey"] == "series-1000"
    assert one(client.post(MATCH, json={"type": 2, "title": "imdb-tt7000001"}))["ratingKey"] == "series-1000"
    found = items(client.post(MATCH, json={"type": 2, "title": "tvdb-1000", "year": 1987, "manual": 1}))
    assert [m["ratingKey"] for m in found] == ["series-1000"]
    assert found[0]["score"] == 100
    assert fake.count("/search") == fake.count("/search/remoteid")  # no title search


def test_match_unknown_id_title_returns_nothing(client, fake):
    assert items(client.post(MATCH, json={"type": 2, "title": "tvdb-424242", "manual": 1})) == []
    assert items(client.post(MATCH, json={"type": 2, "title": "tvdb-424242"})) == []
    assert fake.count("/search") == 0


def test_match_by_own_guid_from_another_profile(client):
    guid = f"{ROOT_ID}.dvd://show/series-1000"
    md = one(client.post(MATCH, json={"type": 2, "title": "x", "guid": guid}))
    assert md["guid"] == f"{ROOT_ID}://show/series-1000"


def test_match_unknown_id_falls_back_to_search(client):
    md = one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "guid": "tvdb://424242"}))
    assert md["ratingKey"] == "series-1000"


def test_match_no_result(client):
    resp = client.post(MATCH, json={"type": 2, "title": "Nothing Like This"})
    container = resp.json()["MediaContainer"]
    assert container["size"] == 0 and container["Metadata"] == []


def test_match_low_confidence_returns_nothing(make_client):
    c = make_client({"defaults": {"match_min_score": 99}})
    assert items(c.post(MATCH, json={"type": 2, "title": "Galaxy Patrl", "year": 1990})) == []


def test_match_season(client):
    md = one(client.post(MATCH, json={"type": 3, "parentTitle": "Galaxy Patrol", "index": 2, "includeChildren": 1}))
    assert md["ratingKey"] == "season-1000-official-2"
    assert md["parentTitle"] == "Galaxy Patrol"
    assert len(md["Children"]["Metadata"]) == 2


def test_match_season_through_dvd_profile(client):
    md = one(client.post("/profiles/dvd" + MATCH, json={"type": 3, "parentTitle": "Galaxy Patrol", "index": 2}))
    assert md["ratingKey"] == "season-1000-dvd-2"
    assert md["guid"].startswith(f"{ROOT_ID}.dvd://season/")


def test_match_episode_by_index(client):
    md = one(client.post(MATCH, json={"type": 4, "grandparentTitle": "Galaxy Patrol", "parentIndex": 1, "index": 2}))
    assert md["ratingKey"] == "episode-1000-official-9002"
    assert md["title"] == "First Contact"


def test_match_episode_with_episode_order_in_body(client):
    body = {"type": 4, "grandparentTitle": "Galaxy Patrol", "parentIndex": "1", "index": "2", "episodeOrder": "tvdbDvd"}
    assert one(client.post(MATCH, json=body))["ratingKey"] == "episode-1000-dvd-9001"


def test_match_episode_by_date(client):
    md = one(client.post(MATCH, json={"type": 4, "grandparentTitle": "Galaxy Patrol", "date": "2002-09-16"}))
    assert md["ratingKey"] == "episode-1000-official-9006"


def test_match_episode_by_tvdb_episode_guid(client):
    md = one(client.post(MATCH, json={"type": 4, "grandparentTitle": "?", "guid": "tvdb://9004"}))
    assert md["ratingKey"] == "episode-1000-official-9004"


def test_match_episode_with_folder_tag(client, fake):
    body = {"type": 4, "grandparentTitle": "GP", "parentIndex": 2, "index": 1,
            "filename": "TV/Galaxy Patrol {tvdb-1000}/Season 02/GP S02E01.mkv"}
    assert one(client.post(MATCH, json=body))["ratingKey"] == "episode-1000-official-9005"
    assert fake.count("/search") == 0


def test_match_episode_not_found(client):
    assert items(client.post(MATCH, json={"type": 4, "grandparentTitle": "Galaxy Patrol", "parentIndex": 9, "index": 9})) == []


def test_match_bad_requests(client):
    assert client.post(MATCH, json={"type": 1, "title": "A Movie"}).status_code == 400
    assert client.post(MATCH, json={"title": "No type"}).status_code == 400
    assert client.post(MATCH, json=[1, 2]).status_code == 400


def test_match_response_customization(client):
    body = {
        "type": 2, "title": "Galaxy Patrol", "year": 2001, "includeChildren": 1,
        "includeElements": "Metadata,Children", "includeFields": "title,index,year",
    }
    md = one(client.post(MATCH, json=body))
    assert set(md) == {"ratingKey", "key", "guid", "type", "title", "year", "Children"}
    child = md["Children"]["Metadata"][1]
    assert set(child) == {"ratingKey", "key", "guid", "type", "title", "index", "year"}


def test_match_form_encoded_body(client):
    resp = client.post(MATCH, content="type=2&title=Galaxy+Patrol&year=2001",
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert one(resp)["ratingKey"] == "series-1000"


def test_match_language_header(client):
    md = one(client.post(MATCH + "?X-Plex-Language=de-DE", json={"type": 2, "title": "Galaxy Patrol", "year": 2001}))
    assert md["title"] == "Galaxie-Patrouille"


# --- titles TVDB's search doesn't find as written ---------------------------

LEGEND = "I Became a Legend After My 10 Year Long Last Stand"
HANAORI = "Hanaori San Still Wants to Fight in the Next Life"


def search_queries(fake) -> list[str]:
    from urllib.parse import parse_qs, urlparse

    return [parse_qs(urlparse(c).query)["query"][0] for c in fake.calls if c.startswith("/search?")]


def test_full_title_match_makes_one_search(client, fake):
    one(client.post(MATCH, json={"type": 2, "title": "Galaxy Patrol", "year": 2001}))
    assert search_queries(fake) == ["Galaxy Patrol"]


def test_hyphenated_honorific_search_finds_the_show(client, fake, monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, HANAORI.replace(" San ", "-san ").lower(), [
        {"id": "series-3000", "tvdb_id": "3000", "name": "Hanaori-san wa Tensei shitemo Kenka ga Shitai", "year": "2026",
         "type": "series", "translations": {"eng": "Hanaori-san Still Wants to Fight in the Next Life"}},
    ])
    md = one(client.post(MATCH, json={"type": 2, "title": HANAORI, "year": 2026}))
    assert md["ratingKey"] == "series-3000"
    assert md["score"] >= 90
    assert "Hanaori-San Still Wants to Fight in the Next Life" in search_queries(fake)


def test_weak_result_from_a_shortened_search_is_listed_but_not_matched(client, fake, monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "i became a legend after my", [
        {"id": "series-2000", "tvdb_id": "2000", "name": "I Became the Strongest With the Failure Frame", "year": "2026",
         "type": "series"},
    ])
    assert items(client.post(MATCH, json={"type": 2, "title": LEGEND, "year": 2026})) == []
    assert search_queries(fake) == [LEGEND, LEGEND, "I Became a Legend After My", "10 Year Long Last Stand"]
    found = items(client.post(MATCH, json={"type": 2, "title": LEGEND, "year": 2026, "manual": 1}))
    assert [m["ratingKey"] for m in found] == ["series-2000"]


class FakeTMDBSearch:
    """TMDB /search/tv and /tv/{id} with external ids."""

    def __init__(self, tvdb_id: int = 4000) -> None:
        self.paths: list[str] = []
        self.tvdb_id = tvdb_id

    @property
    def transport(self):
        import httpx

        return httpx.MockTransport(self.handle)

    def handle(self, request):
        import httpx

        self.paths.append(request.url.path)
        if request.url.path == "/3/search/tv":
            if request.url.params.get("query") != LEGEND:
                return httpx.Response(200, json={"results": []})
            return httpx.Response(200, json={"results": [
                {"id": 70001, "name": "I Became a Legend After My 10 Year-Long Last Stand",
                 "original_name": "10-nen Roujou Shita Ore wa Densetsu ni Natteita", "first_air_date": "2026-01-10",
                 "overview": "Ten years at the gate.", "poster_path": "/legend.jpg"},
                {"id": 70002, "name": "Something Unrelated", "first_air_date": "1999-01-01"},
            ]})
        if request.url.path == "/3/tv/70001":
            return httpx.Response(200, json={"id": 70001, "external_ids": {"tvdb_id": self.tvdb_id}})
        return httpx.Response(404, json={"status_code": 34})


@pytest.fixture
def legend_series(monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 4000, fake_tvdb.series_like(
        4000, "10-nen Roujou Shita Ore wa Densetsu ni Natteita", 2026,
        {"eng": "I Became a Legend After My 10 Year-Long Last Stand"}))


def test_tmdb_title_search_finds_the_tvdb_id(make_client, fake, legend_series):
    tmdb = FakeTMDBSearch()
    client = make_client({"tmdb": {"api_key": "eyJ-test-token"}}, {"tmdb_transport": tmdb.transport})
    md = one(client.post(MATCH, json={"type": 2, "title": LEGEND, "year": 2026}))
    assert md["ratingKey"] == "series-4000"
    assert md["score"] >= 90
    assert "/3/tv/70002" not in tmdb.paths  # weak TMDB results aren't looked up

    found = items(client.post(MATCH, json={"type": 2, "title": LEGEND, "year": 2026, "manual": 1}))
    assert found[0]["ratingKey"] == "series-4000"
    assert found[0]["title"] == "I Became a Legend After My 10 Year-Long Last Stand"
    assert found[0]["thumb"] == "https://image.tmdb.org/t/p/w342/legend.jpg"


def test_tmdb_tvdb_id_for_a_different_show_is_ignored(make_client, fake, caplog):
    # TMDB's TVDB ids are entered by hand; this one points at Galaxy Patrol.
    caplog.set_level("INFO", logger="tvdb_agent")
    tmdb = FakeTMDBSearch(tvdb_id=1000)
    client = make_client({"tmdb": {"api_key": "eyJ-test-token"}}, {"tmdb_transport": tmdb.transport})
    assert items(client.post(MATCH, json={"type": 2, "title": LEGEND, "year": 2026})) == []
    assert "whose titles don't match" in caplog.text


def test_admin_search_uses_the_fallbacks(make_client, fake, legend_series):
    tmdb = FakeTMDBSearch()
    client = make_client({"tmdb": {"api_key": "eyJ-test-token"}}, {"tmdb_transport": tmdb.transport})
    results = client.get("/admin/api/search", params={"q": LEGEND}).json()["results"]
    assert results[0]["seriesId"] == 4000


# ------------------------------------------------- year, aliases and outages
TRACKER_ROWS = [
    {"id": "series-5100", "tvdb_id": "5100", "name": "Tracker", "year": "2001", "type": "series"},
    {"id": "series-5300", "tvdb_id": "5300", "name": "Storm Tracker", "year": "2024", "type": "series"},
    # TVDB's search index doesn't have this one's year yet, so its year filter misses it.
    {"id": "series-5200", "tvdb_id": "5200", "name": "Tracker", "first_air_time": "2024-02-11", "type": "series"},
]


@pytest.fixture
def trackers(monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "tracker", TRACKER_ROWS)
    for sid, name, year in ((5100, "Tracker", 2001), (5200, "Tracker", 2024), (5300, "Storm Tracker", 2024)):
        monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, sid, fake_tvdb.series_like(sid, name, year))


def test_year_beats_an_older_show_with_the_same_title(client, trackers, caplog):
    caplog.set_level("INFO", logger="tvdb_agent")
    md = one(client.post(MATCH, json={"type": 2, "title": "Tracker", "year": 2024}))
    assert md["ratingKey"] == "series-5200"
    assert "Matched 'Tracker' (2024) to TVDB 5200" in caplog.text


def test_year_from_the_folder_name_when_plex_sends_none(client, trackers):
    body = {"type": 2, "title": "Tracker", "filename": "TV/Tracker (2024)/Season 01/Tracker (2024) - S01E01.mkv"}
    assert one(client.post(MATCH, json=body))["ratingKey"] == "series-5200"


def test_show_from_another_era_is_listed_but_not_matched(client, monkeypatch, caplog):
    import fake_tvdb

    caplog.set_level("INFO", logger="tvdb_agent")
    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "ludwig", [
        {"id": "series-5400", "tvdb_id": "5400", "name": "Ludwig", "year": "1977", "type": "series"},
    ])
    assert items(client.post(MATCH, json={"type": 2, "title": "Ludwig", "year": 2024})) == []
    assert "No match for 'Ludwig' (2024); best was TVDB 5400 'Ludwig' (1977)" in caplog.text
    found = items(client.post(MATCH, json={"type": 2, "title": "Ludwig", "year": 2024, "manual": 1}))
    assert [m["ratingKey"] for m in found] == ["series-5400"]


def test_show_named_the_title_beats_one_only_also_known_as_it(client, monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "berserk", [
        {"id": "series-5500", "tvdb_id": "5500", "name": "Berserk in the Pioneers' Waters", "year": "2016",
         "type": "series", "aliases": ["Berserk"]},
        {"id": "series-5600", "tvdb_id": "5600", "name": "Berserk", "year": "2016", "type": "series"},
    ])
    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 5600, fake_tvdb.series_like(5600, "Berserk", 2016))
    assert one(client.post(MATCH, json={"type": 2, "title": "Berserk", "year": 2016}))["ratingKey"] == "series-5600"


def test_tmdb_guid_only_matches_a_show_with_that_tmdb_id(client):
    # TVDB's remote id search also finds 70001 on Space Police, under another site.
    md = one(client.post(MATCH, json={"type": 2, "title": "x", "guid": "tmdb://70001"}))
    assert md["ratingKey"] == "series-1000"


def test_tvdb_outage_fails_the_match_instead_of_guessing(make_client, fake):
    tmdb = FakeTMDBSearch()
    client = make_client({"tmdb": {"api_key": "eyJ-test-token"}}, {"tmdb_transport": tmdb.transport})
    assert client.post(MATCH, json={"type": 2, "title": "Outage", "year": 2024}).status_code == 500
    assert "/3/search/tv" not in tmdb.paths


def test_query_tvdb_rejects_finds_nothing(client):
    assert items(client.post(MATCH, json={"type": 2, "title": "Bad;Query", "year": 2024})) == []


# -------------------------------------- ties between shows with the same name
def _row(sid, name, year, **extra):
    return {"id": f"series-{sid}", "tvdb_id": str(sid), "name": name, "year": str(year), "type": "series", **extra}


def test_year_in_tvdbs_name_is_not_held_against_it(client, monkeypatch):
    # From a user's report: TVDB names the 2016 series "Berserk (2016)", and lists
    # it below a 2016 special that has "Berserk" only as an alias.
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "berserk", [
        _row(100, "Berserk: The Golden Age Arc", 2016),
        _row(101, "Berserk: The Prototype", 2016),
        _row(102, "Berserk Recap", 2016),
        _row(307111, "Berserk (2016)", 2016),
        _row(103, "Berserk Specials", 2016),
        _row(104, "Berserk Shorts", 2016),
        _row(105, "Berserk Picture Drama", 2016),
        _row(307837, "Berserk in the pioneers' waters", 2016, aliases=["Berserk"]),
    ])
    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 307111, fake_tvdb.series_like(307111, "Berserk (2016)", 2016))
    assert one(client.post(MATCH, json={"type": 2, "title": "Berserk", "year": 2016}))["ratingKey"] == "series-307111"
    found = items(client.post(MATCH, json={"type": 2, "title": "Berserk", "year": 2016, "manual": 1}))
    assert [m["ratingKey"] for m in found[:2]] == ["series-307111", "series-307837"]
    assert found[0]["score"] > found[1]["score"]


def test_name_in_the_users_language_beats_one_in_another(client, monkeypatch):
    # The MBS entry is "Prison School" only in another language; in English it is
    # "Prison School (MBS)". It used to tie at 100 and win on TVDB's order.
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "prison school", [
        _row(300465, "監獄学園 プリズンスクール", 2015, translations={"eng": "Prison School (MBS)", "fra": "Prison School"}),
        _row(293267, "監獄学園", 2015, translations={"eng": "Prison School", "jpn": "監獄学園"}),
    ])
    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 293267, fake_tvdb.series_like(293267, "監獄学園", 2015, {"eng": "Prison School"}))
    md = one(client.post(MATCH, json={"type": 2, "title": "Prison School", "year": 2015}))
    assert md["ratingKey"] == "series-293267"


def test_exact_title_beats_one_with_a_leading_article(client, monkeypatch):
    import fake_tvdb

    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "war of the worlds", [
        _row(348204, "The War of the Worlds", 2019),
        _row(370139, "War of the Worlds", 2019),
    ])
    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 370139, fake_tvdb.series_like(370139, "War of the Worlds", 2019))
    md = one(client.post(MATCH, json={"type": 2, "title": "War of the Worlds", "year": 2019}))
    assert md["ratingKey"] == "series-370139"


# ------------------------------------------- a search hit TVDB can't load (#13)
def test_dead_best_hit_falls_through_to_the_next_one(client, fake, monkeypatch, caplog):
    # TVDB's search still lists 465973, but /series/465973 answers 404.
    import fake_tvdb

    caplog.set_level("INFO", logger="tvdb_agent")
    title = "Smoking Behind the Supermarket with You"
    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, title.lower(), [
        _row(465973, title, 2026),
        _row(483430, title, 2026),
    ])
    monkeypatch.setitem(fake_tvdb.EXTRA_SERIES, 483430, fake_tvdb.series_like(483430, title, 2026))
    md = one(client.post(MATCH, json={"type": 2, "title": title, "year": 2026}))
    assert md["ratingKey"] == "series-483430"
    assert "TVDB 465973" in caplog.text and "can't be loaded" in caplog.text

    # Fix Match no longer lists the dead entry, and the next match doesn't ask TVDB for it again.
    found = items(client.post(MATCH, json={"type": 2, "title": title, "year": 2026, "manual": 1}))
    assert [m["ratingKey"] for m in found] == ["series-483430"]
    one(client.post(MATCH, json={"type": 2, "title": title, "year": 2026}))
    assert fake.count("/series/465973") == 1


def test_season_match_skips_a_dead_show(client, monkeypatch):
    import fake_tvdb

    rows = fake_tvdb.SEARCH_RESULTS["galaxy patrol"]
    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "galaxy patrol", [_row(465973, "Galaxy Patrol", 2001), *rows])
    md = one(client.post(MATCH, json={"type": 3, "parentTitle": "Galaxy Patrol", "index": 1}))
    assert md["ratingKey"].startswith("season-1000-")
