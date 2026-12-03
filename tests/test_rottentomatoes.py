"""Rotten Tomatoes scores (via MDBList) with Plex's tomato and popcorn icons."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlparse

import httpx

from conftest import one
from test_ratings import FakeIMDb, FakeTMDB, wait_for_imdb
from tvdb_agent.mdblist import MDBListClient, RTScores, is_certified, parse_scores


class FakeMDBList:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        path = urlparse(str(request.url)).path
        if path == "/tvdb/show/1000":
            return httpx.Response(200, json={"title": "Galaxy Patrol", "type": "show", "ratings": [
                {"source": "imdb", "value": 8.1, "score": 81, "votes": 52000},
                {"source": "tomatoes", "value": 93, "score": 93, "votes": None},
                {"source": "popcorn", "value": 45, "score": 45, "votes": 1000},
                {"source": "tmdb", "value": 78, "score": 78},
            ], "keywords": [{"id": 5, "name": "space opera"}, {"id": 9, "name": "certified-fresh"}]})
        if path == "/imdb/show/tt3000000":  # legacy audience source name, no critic score
            return httpx.Response(200, json={"ratings": [
                {"source": "tomatoes", "value": None, "score": None},
                {"source": "tomatoesaudience", "value": 88, "score": 88},
            ]})
        return httpx.Response(404, json={"error": "Not found"})


def images(md):
    return [(r["image"], r["type"], r["value"]) for r in md.get("Rating", [])]


def test_parse_scores_and_icons():
    assert parse_scores({"ratings": [{"source": "tomatoes", "value": "93%"}, {"source": "popcorn", "score": 45}]}) == RTScores(93, 45)
    assert parse_scores({"ratings": [{"source": "tomatoesaudience", "value": 70}]}) == RTScores(None, 70)
    assert parse_scores({"ratings": [{"source": "tomatoes", "value": None}]}) == RTScores()
    assert parse_scores(None) == RTScores()
    assert RTScores(93, 45).plex_ratings() == [
        {"image": "rottentomatoes://image.rating.ripe", "type": "critic", "value": 9.3},
        {"image": "rottentomatoes://image.rating.spilled", "type": "audience", "value": 4.5},
    ]
    # 60% is the fresh / upright threshold.
    assert [r["image"] for r in RTScores(59, 60).plex_ratings()] == [
        "rottentomatoes://image.rating.rotten", "rottentomatoes://image.rating.upright"]
    assert RTScores().plex_ratings() == []


def test_show_gets_rotten_tomatoes_ratings(make_client):
    mdb = FakeMDBList()
    c = make_client(
        {"imdb": {"ratings": True}, "tmdb": {"api_key": "eyJ-test"}, "mdblist": {"api_key": "mdb-key"}},
        {"imdb_transport": FakeIMDb().transport, "tmdb_transport": FakeTMDB().transport,
         "mdblist_transport": mdb.transport},
    )
    wait_for_imdb(c)
    show = one(c.get("/library/metadata/series-1000"))
    assert images(show) == [
        ("imdb://image.rating", "audience", 8.1),
        ("rottentomatoes://image.rating.certified", "critic", 9.3),  # has the Certified Fresh keyword
        ("rottentomatoes://image.rating.spilled", "audience", 4.5),
        ("themoviedb://image.rating", "audience", 7.8),
    ]
    req = mdb.requests[0]
    assert urlparse(str(req.url)).path == "/tvdb/show/1000"
    query = parse_qs(urlparse(str(req.url)).query)
    assert query["apikey"] == ["mdb-key"] and query["append_to_response"] == ["keyword"]

    # Not found by TVDB id: falls back to the IMDb id (here found through TMDB).
    sp = one(c.get("/library/metadata/series-3000"))
    assert ("rottentomatoes://image.rating.upright", "audience", 8.8) in images(sp)
    assert not any(i.endswith((".ripe", ".rotten")) for i, _, _ in images(sp))  # no critic score
    assert [urlparse(str(r.url)).path for r in mdb.requests[1:]] == ["/tvdb/show/3000", "/imdb/show/tt3000000"]

    # Episodes don't get Rotten Tomatoes scores (RT rates shows).
    ep = one(c.get("/library/metadata/episode-1000-official-9001"))
    assert not any("rottentomatoes" in i for i, _, _ in images(ep))
    calls = len(mdb.requests)
    one(c.get("/library/metadata/series-1000"))
    assert len(mdb.requests) == calls  # cached


def test_scores_persist_across_restarts(tmp_path):
    mdb = FakeMDBList()

    async def run():
        first = MDBListClient("k", tmp_path, transport=mdb.transport)
        assert await first.show_scores(1000) == RTScores(93, 45, True)
        await first.aclose()  # saves DATA_DIR/mdblist.json
        second = MDBListClient("k", tmp_path, transport=mdb.transport)
        assert await second.show_scores(1000) == RTScores(93, 45, True)  # certified flag survives the restart
        await second.aclose()

    asyncio.run(run())
    assert len(mdb.requests) == 1
    assert (tmp_path / "mdblist.json").is_file()


def test_concurrent_lookups_share_one_request(tmp_path):
    mdb = FakeMDBList()

    async def run():
        client = MDBListClient("k", tmp_path, transport=mdb.transport)
        results = await asyncio.gather(*(client.show_scores(1000) for _ in range(5)))
        await client.aclose()
        return results

    assert asyncio.run(run()) == [RTScores(93, 45, True)] * 5
    assert len(mdb.requests) == 1


def test_bad_key_and_rate_limit_pause_lookups(tmp_path):
    for status in (401, 429):
        mdb = FakeMDBList()
        mdb.status = status

        async def run():
            client = MDBListClient("k", tmp_path / str(status), transport=mdb.transport)
            first = await client.show_scores(1000)
            second = await client.show_scores(3000)  # paused: no request
            await client.aclose()
            return first, second

        assert asyncio.run(run()) == (RTScores(), RTScores())
        assert len(mdb.requests) == 1
        assert not (tmp_path / str(status) / "mdblist.json").exists()  # failures not stored


# ------------------------------------------------------- Certified Fresh
def test_certified_fresh_keyword_variants():
    for name in ("certified-fresh", "Certified Fresh", "rt-certified-fresh", "certified_fresh"):
        assert is_certified({"keywords": [{"id": 1, "name": name}]}), name
    assert is_certified({"keywords": ["Certified Fresh"]})  # plain strings too
    assert not is_certified({"keywords": [{"name": "fresh start"}, {"name": "certified"}]})
    assert not is_certified({"keywords": [{"name": "certified-fresh"}]}, keyword=None)  # turned off
    assert not is_certified({})


def test_certified_badge_only_for_fresh_scores():
    record = {"ratings": [{"source": "tomatoes", "value": 88}], "keywords": [{"name": "certified-fresh"}]}
    assert parse_scores(record).plex_ratings()[0]["image"] == "rottentomatoes://image.rating.certified"
    assert parse_scores(record, certified_keyword=None).plex_ratings()[0]["image"] == "rottentomatoes://image.rating.ripe"
    # Inconsistent data (keyword but a rotten score): trust the score.
    assert RTScores(55, None, True).plex_ratings()[0]["image"] == "rottentomatoes://image.rating.rotten"
    assert RTScores(None, 80, True).plex_ratings() == [
        {"image": "rottentomatoes://image.rating.upright", "type": "audience", "value": 8.0}]


def test_audience_score_source_names():
    for source in ("popcorn", "tomatoesaudience", "audience", "rtaudience"):
        assert parse_scores({"ratings": [{"source": source, "value": 71}]}).audience == 71, source


def test_cached_entries_without_certified_flag_are_refreshed(tmp_path):
    import json
    import time

    (tmp_path / "mdblist.json").write_text(json.dumps({"tvdb:1000": {"t": time.time(), "c": 93, "a": 45}}))
    mdb = FakeMDBList()

    async def run():
        client = MDBListClient("k", tmp_path, transport=mdb.transport)
        scores = await client.show_scores(1000)
        again = await client.show_scores(1000)
        await client.aclose()
        return scores, again

    assert asyncio.run(run()) == (RTScores(93, 45, True), RTScores(93, 45, True))
    assert len(mdb.requests) == 1  # the old entry was fetched again once, then cached
    assert json.loads((tmp_path / "mdblist.json").read_text())["tvdb:1000"]["cf"] is True


def test_certified_keyword_setting():
    from tvdb_agent.config import build_settings

    assert build_settings({}, env=False).mdblist_certified_keyword == "certified fresh"
    assert build_settings({"mdblist": {"certified_keyword": "rt-cf"}}, env=False).mdblist_certified_keyword == "rt-cf"
    assert build_settings({"mdblist": {"certified_keyword": False}}, env=False).mdblist_certified_keyword is None
    assert build_settings({"mdblist": {"certified_keyword": "off"}}, env=False).mdblist_certified_keyword is None
