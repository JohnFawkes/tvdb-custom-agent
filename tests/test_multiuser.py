"""Multi-user (hosted) mode: Plex sign-in, private per-user agent URLs, per-user
features and MDBList keys, a shared cache, and adding the agent to Plex."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import _merge, one
from test_plex import TOKEN as PMS_TOKEN, FakePlex
from test_ratings import FakeIMDb, wait_for_imdb
from test_rottentomatoes import FakeMDBList, images
from tvdb_agent.app import create_app
from tvdb_agent.config import ConfigError, Features, build_settings
from tvdb_agent.multiuser import MAX_QUEUE_WAIT, RateLimiter, is_public_url
from tvdb_agent.orders import ORDERS
from tvdb_agent.tvdb import TVDBClient
from tvdb_agent.users import Keyring, UserStore

PUBLIC = "https://agent.example"
CSRF = {"X-Requested-With": "tvdb-agent"}
ACCOUNTS = {
    "alice": {"id": 501, "username": "alice", "email": "alice@example.com", "title": "Alice"},
    "bob": {"id": 502, "username": "bob", "email": "bob@example.com", "title": "Bob"},
}


class FakePlexTV:
    """plex.tv's PIN sign-in, account and resources endpoints."""

    def __init__(self) -> None:
        self.signed_in: str | None = None  # account that completed the PIN sign-in
        self.pins = 0
        self.requests: list[httpx.Request] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlparse(str(request.url))
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if not request.headers.get("X-Plex-Client-Identifier"):
            return httpx.Response(400)
        if url.path == "/api/v2/pins" and request.method == "POST":
            self.pins += 1
            return httpx.Response(201, json={"id": 7000 + self.pins, "code": f"code{self.pins}", "authToken": None})
        if url.path.startswith("/api/v2/pins/"):
            if q.get("code") != f"code{self.pins}":
                return httpx.Response(404)
            token = f"token-{self.signed_in}" if self.signed_in else None
            return httpx.Response(200, json={"id": int(url.path.rsplit("/", 1)[1]), "authToken": token})
        token = request.headers.get("X-Plex-Token") or ""
        name = token.removeprefix("token-")
        if name not in ACCOUNTS:
            return httpx.Response(401)
        if url.path == "/api/v2/user":
            return httpx.Response(200, json=ACCOUNTS[name])
        if url.path == "/api/v2/resources":
            return httpx.Response(200, json=[
                {"name": "Home", "provides": "server", "owned": True, "clientIdentifier": "machine-1",
                 "accessToken": PMS_TOKEN, "connections": [
                     {"uri": "http://192.168.1.10:32400", "local": True, "relay": False},
                     {"uri": "https://plex-home.example:32400", "local": False, "relay": False},
                 ]},
                {"name": "Friend's server", "provides": "server", "owned": False, "clientIdentifier": "machine-2",
                 "accessToken": "other", "connections": [{"uri": "https://friend.example:32400"}]},
                {"name": "Phone", "provides": "client,player", "owned": True, "clientIdentifier": "phone"},
            ])
        return httpx.Response(404)


class FakePMS(FakePlex):
    """A Plex Media Server reached through its public address."""

    def __init__(self) -> None:
        super().__init__(reachable_prefix=PUBLIC + "/u/")
        self.hosts: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        if request.url.path == "/identity":
            return httpx.Response(200, json={"MediaContainer": {"machineIdentifier": "machine-1"}})
        return super().handle(request)


class KeyCheckingMDBList(FakeMDBList):
    def handle(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        if url.path == "/user":
            self.requests.append(request)
            if "bad" in parse_qs(url.query)["apikey"][0]:
                return httpx.Response(401, json={"error": "Invalid API key"})
            return httpx.Response(200, json={"api_requests": 1000, "api_requests_count": 3})
        return super().handle(request)


@pytest.fixture
def mu(fake, tmp_path):
    """Build multi-user test clients; returns (client, plextv, pms, mdblist)."""
    made = []

    def _make(config: dict | None = None, imdb: bool = False, base_url: str = PUBLIC):
        plextv, pms, mdb = FakePlexTV(), FakePMS(), KeyCheckingMDBList()
        data = _merge({
            "tvdb": {"api_key": "test-key"},
            "server": {"data_dir": str(tmp_path), "public_url": PUBLIC, "admin_token": "admin-secret"},
            "imdb": {"ratings": imdb},
            "multi_user": {"enabled": True},
        }, config or {})
        settings = build_settings(data, env=False)
        app = create_app(settings, tvdb=TVDBClient("test-key", transport=fake.transport),
                         plextv_transport=plextv.transport, plex_transport=pms.transport,
                         mdblist_transport=mdb.transport, imdb_transport=FakeIMDb().transport if imdb else None)
        app.state.multi_user.can_reach = _fake_reach
        client = TestClient(app, base_url=base_url)
        client.__enter__()
        made.append(client)
        return client, plextv, pms, mdb

    yield _make
    for c in made:
        c.__exit__(None, None, None)


async def _fake_reach(url: str) -> bool:
    return "192.168." not in url  # the hosted agent can't reach anyone's LAN


def sign_in(c: TestClient, plextv: FakePlexTV, who: str = "alice") -> dict:
    c.cookies.clear()
    plextv.signed_in = None
    res = c.post("/api/account/login", headers=CSRF)
    assert res.status_code == 200, res.text
    assert c.post("/api/account/login/check", headers=CSRF).json() == {"status": "pending"}
    plextv.signed_in = who
    res = c.post("/api/account/login/check", headers=CSRF)
    assert res.json() == {"status": "signed-in"}, res.text
    info = c.get("/api/account").json()
    assert info["signedIn"] and info["user"]["username"] == who
    return info


def user_path(info: dict, profile: str = "") -> str:
    url = next(u["url"] for u in info["urls"] if u["profile"] == profile)
    assert url.startswith(PUBLIC + "/u/")
    return urlparse(url).path


# ------------------------------------------------------------------ routing
def test_provider_paths_need_a_personal_url(mu):
    c, *_ = mu()
    res = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/account"
    for path in ("/", "/library/metadata/series-1000", "/profiles/dvd/library/metadata/series-1000"):
        res = c.get(path)
        assert res.status_code == 404 and "/account" in res.json()["error"], path
    res = c.get("/u/AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/library/metadata/series-1000")
    assert res.status_code == 404 and "Unknown agent URL" in res.json()["error"]
    assert c.get("/health").json()["multiUser"] is True
    assert "Sign in with Plex" in c.get("/account").text
    assert c.get("/api/account").json()["signedIn"] is False


def test_sign_in_with_plex_gives_a_private_url(mu):
    c, plextv, *_ = mu()
    res = c.post("/api/account/login")  # no CSRF header
    assert res.status_code == 403
    res = c.post("/api/account/login", headers=CSRF)
    auth = urlparse(res.json()["authUrl"])
    assert auth.netloc == "app.plex.tv"
    params = parse_qs(auth.fragment.lstrip("?"))
    assert params["code"] == ["code1"] and params["forwardUrl"] == [PUBLIC + "/account?signin=1"]
    assert params["clientID"] == [plextv.requests[0].headers["X-Plex-Client-Identifier"]]

    info = sign_in(c, plextv)
    root = user_path(info)
    token = root.removeprefix("/u/")
    assert len(token) == 32
    assert {u["profile"] for u in info["urls"] if u["default"]} == {"", "dvd", "absolute"}
    assert user_path(info, "dvd") == root + "/profiles/dvd"

    provider = c.get(root).json()["MediaProvider"]
    assert provider["identifier"] == "tv.plex.agents.custom.tvdbcustomagent"
    assert [f["key"] for f in provider["Feature"]] == ["/library/metadata", "/library/metadata/matches"]
    show = one(c.get(root + "/library/metadata/series-1000"))
    assert show["title"] == "Galaxy Patrol" and show["key"] == "/library/metadata/series-1000/children"
    assert one(c.get(root + "/profiles/dvd/library/metadata/series-1000"))["ratingKey"] == "series-1000"
    matches = c.post(root + "/library/metadata/matches", json={"type": 2, "title": "Galaxy Patrol"})
    assert matches.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "series-1000"

    # Signing in again finds the same user and URL.
    assert user_path(sign_in(c, plextv)) == root
    assert c.get("/api/account").json()["user"]["requests"] >= 4

    # Signing out ends every session of the account, including copies of the cookie.
    cookie = c.cookies.get("tvdb_agent_session")
    assert c.post("/api/account/logout", headers=CSRF).json() == {"signedIn": False}
    c.cookies.set("tvdb_agent_session", cookie, domain="agent.example")
    assert c.get("/api/account").json()["signedIn"] is False
    assert c.get(root + "/library/metadata/series-1000").status_code == 200  # the agent URL keeps working


def test_features_are_per_user(mu):
    c, plextv, *_ = mu(imdb=True)
    wait_for_imdb(c)
    alice = user_path(sign_in(c, plextv, "alice"))
    res = c.put("/api/account/features", headers=CSRF,
                json={"features": {"imdb": False, "theme_music": False, "season_titles": False, "episode_details": False}})
    assert res.status_code == 200, res.text
    feats = {f["key"]: f for f in res.json()["features"]}
    assert not feats["imdb"]["enabled"] and not feats["imdb"]["active"]
    assert feats["tmdb"]["offered"] is False and feats["tmdb"]["note"] == "Not available on this server"
    assert feats["mdblist"]["active"] is False and "MDBList API key" in feats["mdblist"]["note"]
    bob = user_path(sign_in(c, plextv, "bob"))
    assert alice != bob

    a_show, b_show = (one(c.get(p + "/library/metadata/series-1000")) for p in (alice, bob))
    assert "Rating" not in a_show and "theme" not in a_show
    assert images(b_show) == [("imdb://image.rating", "audience", 8.1)] and b_show["theme"]

    a_season, b_season = (one(c.get(p + "/library/metadata/season-1000-dvd-2")) for p in (alice, bob))
    assert (a_season["title"], b_season["title"]) == ("Season 2", "Volume Two")
    a_season, b_season = (one(c.get(p + "/library/metadata/season-1000-official-1", params={"includeChildren": 1}))
                          for p in (alice, bob))
    a_ep, b_ep = a_season["Children"]["Metadata"][0], b_season["Children"]["Metadata"][0]
    assert "Rating" not in a_ep and "Rating" in b_ep
    assert "Director" not in a_ep and b_ep["Director"]

    bad = c.put("/api/account/features", headers=CSRF, json={"features": {"nope": False}})
    assert bad.status_code == 400
    assert c.put("/api/account/features", json={"features": {"imdb": True}}).status_code == 403  # CSRF


def test_users_bring_their_own_mdblist_key(mu):
    # The operator's own MDBList key is never used for users.
    c, plextv, _, mdb = mu({"mdblist": {"api_key": "operator-key"}})
    alice = user_path(sign_in(c, plextv, "alice"))
    assert images(one(c.get(alice + "/library/metadata/series-1000"))) == []
    assert mdb.requests == []

    res = c.put("/api/account/mdblist", headers=CSRF, json={"apiKey": "bad-key-1234"})
    assert res.status_code == 400 and "rejected" in res.json()["detail"]
    res = c.put("/api/account/mdblist", headers=CSRF, json={"apiKey": "alice-key-1234"})
    assert res.status_code == 200 and res.json()["message"] == "Key works (1000 requests a day)"
    assert "alice-key-1234" not in res.text and res.json()["mdblist"] == {"configured": True, "problem": None}

    show = one(c.get(alice + "/library/metadata/series-1000"))
    assert ("rottentomatoes://image.rating.certified", "critic", 9.3) in images(show)
    lookups = [r for r in mdb.requests if r.url.path != "/user"]
    assert len(lookups) == 1 and parse_qs(lookups[0].url.query.decode())["apikey"] == ["alice-key-1234"]

    # Bob gets the cached scores with his own key, and chose the plain tomato.
    bob = user_path(sign_in(c, plextv, "bob"))
    c.put("/api/account/mdblist", headers=CSRF, json={"apiKey": "bob-key-5678"})
    c.put("/api/account/features", headers=CSRF, json={"features": {"certified_fresh": False}})
    show = one(c.get(bob + "/library/metadata/series-1000"))
    assert ("rottentomatoes://image.rating.ripe", "critic", 9.3) in images(show)
    assert len([r for r in mdb.requests if r.url.path != "/user"]) == 1

    # A key MDBList later rejects is reported on the account page.
    mdb.status = 401
    one(c.get(bob + "/library/metadata/series-3000"))
    assert c.get("/api/account").json()["mdblist"]["problem"] == "MDBList rejected this API key"
    mdb.status = 200
    res = c.delete("/api/account/mdblist", headers=CSRF)
    assert res.json()["mdblist"] == {"configured": False, "problem": None}
    assert images(one(c.get(bob + "/library/metadata/series-1000"))) == []


def test_secrets_are_not_stored_in_plain_text(mu, tmp_path):
    c, plextv, *_ = mu()
    info = sign_in(c, plextv)
    c.put("/api/account/mdblist", headers=CSRF, json={"apiKey": "alice-key-1234"})
    token = user_path(info).removeprefix("/u/")
    c.close()  # flush
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("users.db*"))
    assert b"alice-key-1234" not in raw and token.encode() not in raw
    assert os.stat(tmp_path / "secret.key").st_mode & 0o777 == 0o600
    assert os.stat(tmp_path / "users.db").st_mode & 0o777 == 0o600
    # The Plex token lives only in the (encrypted) session cookie.
    assert b"token-alice" not in raw
    session = c.cookies.get("tvdb_agent_session")
    assert session and "token-alice" not in session


def test_rotating_the_url_and_deleting_the_account(mu):
    c, plextv, *_ = mu()
    old = user_path(sign_in(c, plextv))
    res = c.post("/api/account/rotate", headers=CSRF)
    new = user_path(res.json())
    assert new != old
    assert c.get(old + "/library/metadata/series-1000").status_code == 404
    assert c.get(new + "/library/metadata/series-1000").status_code == 200

    assert c.delete("/api/account", headers=CSRF).json() == {"signedIn": False}
    assert c.get(new + "/library/metadata/series-1000").status_code == 404
    assert c.get("/api/account").json()["signedIn"] is False
    assert c.put("/api/account/features", headers=CSRF, json={"features": {}}).status_code == 401


def test_add_to_plex(mu):
    c, plextv, pms, _ = mu()
    info = sign_in(c, plextv)
    assert info["canAddToPlex"] is True
    assert c.get("/api/account/servers").json() == {"servers": [{"id": "machine-1", "name": "Home"}]}

    # Someone's self-hosted agent already uses the DVD identifier: leave it alone.
    pms.providers.append({"id": 50, "identifier": "tv.plex.agents.custom.tvdbcustomagent.dvd", "title": "x",
                          "uri": "http://192.168.1.5:8000/profiles/dvd", "agentType": "primary"})
    res = c.post("/api/account/register", headers=CSRF, json={"server": "machine-1", "profiles": ["", "dvd"]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["server"] == "Home" and body["ok"] is False
    root_result, dvd_result = body["results"]
    assert root_result["error"] is None and root_result["provider"] == "created"
    assert root_result["uri"] == PUBLIC + user_path(info)
    assert "already has a provider" in dvd_result["error"]
    assert next(p for p in pms.providers if p["id"] == 50)["uri"] == "http://192.168.1.5:8000/profiles/dvd"
    assert set(pms.hosts) == {"plex-home.example"}  # the LAN address was never tried

    # After a new URL, adding again updates the providers it created.
    new = user_path(c.post("/api/account/rotate", headers=CSRF).json())
    res = c.post("/api/account/register", headers=CSRF, json={"server": "machine-1", "profiles": [""]}).json()
    assert res["ok"] and res["results"][0]["provider"] == "updated"
    assert any(p["uri"] == PUBLIC + new for p in pms.providers)

    assert c.post("/api/account/register", headers=CSRF, json={"server": "machine-2"}).status_code == 404


def test_add_to_plex_without_a_public_address(mu):
    c, plextv, *_ = mu()
    sign_in(c, plextv)

    async def nowhere(url: str) -> bool:
        return False

    c.app.state.multi_user.can_reach = nowhere
    res = c.post("/api/account/register", headers=CSRF, json={"server": "machine-1"})
    assert res.status_code == 502 and "Remote Access" in res.json()["detail"]


def test_private_server_addresses_are_never_contacted():
    async def check():
        return [await is_public_url(u) for u in (
            "http://192.168.1.10:32400", "http://127.0.0.1:32400", "http://169.254.169.254/latest",
            "http://[::1]:32400", "http://10.0.0.5", "https://8.8.8.8:32400", "not a url",
        )]

    assert asyncio.run(check()) == [False, False, False, False, False, True, False]


def test_invite_only_and_user_limit(mu):
    c, plextv, *_ = mu({"multi_user": {"allowed_users": ["Bob@Example.com"], "max_users": 1}})
    assert c.get("/api/account").json()["inviteOnly"] is True
    c.post("/api/account/login", headers=CSRF)
    plextv.signed_in = "alice"
    res = c.post("/api/account/login/check", headers=CSRF)
    assert res.status_code == 403 and "invite-only" in res.json()["detail"]
    sign_in(c, plextv, "bob")  # listed by email
    c.cookies.clear()
    assert c.get("/api/account").json()["signupsOpen"] is False
    sign_in(c, plextv, "bob")  # existing users can still sign in


def test_admin_manages_users(mu):
    c, plextv, *_ = mu()
    path = user_path(sign_in(c, plextv))
    assert c.get("/admin/api/users").status_code == 401
    admin = {"X-Admin-Token": "admin-secret"}
    users = c.get("/admin/api/users", headers=admin).json()["users"]
    assert [(u["id"], u["username"], u["disabled"]) for u in users] == [(1, "alice", False)]
    assert c.get("/admin/api/status", headers=admin).json()["multiUser"] is True
    assert c.post("/admin/api/plex/register", headers=admin, json={}).status_code == 400

    c.post("/admin/api/users/1/disable", headers=admin)
    assert c.get(path + "/library/metadata/series-1000").status_code == 403
    assert c.get("/api/account").json()["user"]["disabled"] is True
    c.post("/admin/api/users/1/enable", headers=admin)
    assert c.get(path + "/library/metadata/series-1000").status_code == 200
    assert c.delete("/admin/api/users/1", headers=admin).json() == {"users": []}
    assert c.get(path + "/library/metadata/series-1000").status_code == 404


def test_admin_page_needs_a_token_in_multi_user_mode(mu):
    c, *_ = mu({"server": {"admin_token": None}})
    res = c.get("/admin/api/status")
    assert res.status_code == 403 and "ADMIN_TOKEN" in res.json()["detail"]


def test_rate_limit(mu):
    limiter = RateLimiter(120)  # 2 a second, bursts of 120
    assert all(limiter.delay(1) == 0 for _ in range(120))
    assert 0 < limiter.delay(1) <= 0.6  # queued, not refused
    assert limiter.delay(2) == 0  # per user
    assert RateLimiter(0).delay(1) == 0

    c, plextv, *_ = mu({"multi_user": {"rate_limit": 1}})
    path = user_path(sign_in(c, plextv))
    assert c.get(path + "/library/metadata/series-1000").status_code == 200
    res = c.get(path + "/library/metadata/series-1000")
    assert res.status_code == 429 and int(res.headers["Retry-After"]) > MAX_QUEUE_WAIT


def test_request_log_never_shows_user_urls(mu, caplog):
    c, plextv, *_ = mu()
    path = user_path(sign_in(c, plextv))
    token = path.removeprefix("/u/")
    with caplog.at_level(logging.DEBUG, logger="tvdb_agent"):
        c.get(path + "/library/metadata/series-1000")
        c.get(path + "/library/metadata/series-999999")
        c.get("/u/BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB/library/metadata/series-1000")
        c.get("/admin/api/status?token=admin-secret")
        c.get("/api/account/search", params={"q": "Galaxy Patrol"})
    assert "GET /library/metadata/series-1000 -> 200" in caplog.text
    assert "/u/<unknown>/library/metadata/series-1000 -> 404" in caplog.text
    assert token not in caplog.text and "BBBBBBBB" not in caplog.text
    assert "admin-secret" not in caplog.text and "token=***" in caplog.text
    assert "/api/account/search?q=<title> -> 200" in caplog.text  # what people search for stays private
    lines = c.get("/admin/api/users/1/log", headers={"X-Admin-Token": "admin-secret"}).json()["lines"]
    assert lines and not any(token in line["text"] for line in lines)


def test_multi_user_settings():
    with pytest.raises(ConfigError, match="PUBLIC_URL"):
        build_settings({"multi_user": {"enabled": True}}, env=False)
    s = build_settings({"multi_user": True, "server": {"public_url": "https://agent.example/"}}, env=False)
    assert s.multi_user.enabled and s.public_url == "https://agent.example"
    os.environ.update({"MULTI_USER": "true", "PUBLIC_URL": "https://x.example",
                       "MULTI_USER_ALLOWED_USERS": "Alice, bob@example.com", "MULTI_USER_RATE_LIMIT": "0",
                       "MULTI_USER_LOG_LINES": "0", "MULTI_USER_LOG_DAYS": "7"})
    try:
        s = build_settings({}, env=True)
    finally:
        for k in ("MULTI_USER", "PUBLIC_URL", "MULTI_USER_ALLOWED_USERS", "MULTI_USER_RATE_LIMIT",
                  "MULTI_USER_LOG_LINES", "MULTI_USER_LOG_DAYS"):
            os.environ.pop(k)
    assert s.multi_user.allowed_users == ["alice", "bob@example.com"] and s.multi_user.rate_limit == 0
    assert (s.multi_user.log_lines, s.multi_user.log_days) == (0, 7)
    assert build_settings({"multi_user": True, "server": {"public_url": PUBLIC}}, env=False).multi_user.log_lines == 1000
    with pytest.raises(ConfigError, match="log_days"):
        build_settings({"multi_user": {"enabled": True, "log_days": 0}, "server": {"public_url": PUBLIC}}, env=False)
    assert not build_settings({}, env=False).multi_user.enabled


def test_features_limited_to():
    offered = Features(tmdb=False)
    assert offered.limited_to({"imdb": False, "tmdb": True}) == Features(imdb=False, tmdb=False)
    assert offered.limited_to(None) == offered


def test_single_user_mode_is_unchanged(make_client, tmp_path):
    c = make_client({"server": {"public_url": PUBLIC}})
    assert c.get("/").json()["MediaProvider"]["identifier"] == "tv.plex.agents.custom.tvdbcustomagent"
    assert one(c.get("/library/metadata/series-1000"))["title"] == "Galaxy Patrol"
    assert c.get("/account").status_code == 404
    assert c.get("/api/account").status_code == 404
    assert not (tmp_path / "users.db").exists() and not (tmp_path / "secret.key").exists()


# ------------------------------------------------------- per-user overrides
def season_keys(c: TestClient, path: str, **params) -> list[str]:
    show = one(c.get(path + "/library/metadata/series-1000", params={"includeChildren": 1, **params}))
    return [s["ratingKey"] for s in show["Children"]["Metadata"]]


def test_per_user_overrides(mu):
    # The operator puts series 1000 in absolute order for everybody.
    c, plextv, *_ = mu({"show_overrides": {1000: "absolute"}})
    bob = user_path(sign_in(c, plextv, "bob"))
    alice_info = sign_in(c, plextv, "alice")
    alice = user_path(alice_info)
    assert alice_info["overrides"] == [] and alice_info["orderNames"]["dvd"]

    results = c.get("/api/account/search", params={"q": "Galaxy Patrol"}).json()["results"]
    assert results[0]["seriesId"] == 1000 and results[0]["title"] == "Galaxy Patrol"
    show = c.get("/api/account/series/1000").json()
    assert show["title"] == "Galaxy Patrol" and show["override"] is None
    assert {o["slug"] for o in show["orders"]} == {"official", "dvd", "absolute"}
    assert all(o["episodes"] > 0 for o in show["orders"])

    assert c.put("/api/account/overrides/1000", json={"order": "dvd"}).status_code == 403  # CSRF
    res = c.put("/api/account/overrides/1000", headers=CSRF, json={"order": "DVD"})
    assert res.status_code == 200, res.text
    assert [(o["seriesId"], o["order"], o["title"]) for o in res.json()["overrides"]] == [(1000, "dvd", "Galaxy Patrol")]
    assert c.get("/api/account/series/1000").json()["override"] == "dvd"

    # Alice's choice beats the operator's override and the show's ordering in Plex; Bob keeps the operator's.
    absolute = next(o.plex_id for o in ORDERS if o.slug == "absolute")
    assert all("-dvd-" in k for k in season_keys(c, alice))
    assert all("-dvd-" in k for k in season_keys(c, alice, episodeOrder=absolute))
    assert all("-absolute-" in k for k in season_keys(c, bob))

    for bad, why in (({"order": "nonsense"}, "unknown episode order"), ({"order": "regional"}, "has no")):
        res = c.put("/api/account/overrides/1000", headers=CSRF, json=bad)
        assert res.status_code == 400 and why in res.json()["detail"]
    assert c.put("/api/account/overrides/424242", headers=CSRF, json={"order": "dvd"}).status_code == 404
    assert c.get("/api/account/series/424242").status_code == 404

    # "TheTVDB default" is a choice too: it undoes the operator's override for Alice only.
    c.put("/api/account/overrides/1000", headers=CSRF, json={"order": "default"})
    assert all("-official-" in k for k in season_keys(c, alice))
    admin = {"X-Admin-Token": "admin-secret"}
    users = {u["username"]: u for u in c.get("/admin/api/users", headers=admin).json()["users"]}
    assert users["alice"]["overrides"] == 1 and users["bob"]["overrides"] == 0

    assert c.delete("/api/account/overrides/1000", headers=CSRF).json() == {"overrides": []}
    assert c.delete("/api/account/overrides/1000", headers=CSRF).status_code == 404
    assert all("-absolute-" in k for k in season_keys(c, alice))


def test_overrides_go_with_the_account(mu, tmp_path):
    c, plextv, *_ = mu()
    sign_in(c, plextv)
    c.put("/api/account/overrides/1000", headers=CSRF, json={"order": "dvd"})
    c.delete("/api/account", headers=CSRF)
    c.close()
    db = sqlite3.connect(tmp_path / "users.db")
    assert db.execute("SELECT COUNT(*) FROM overrides").fetchone()[0] == 0


def test_override_search_needs_sign_in(mu):
    c, *_ = mu()
    assert c.get("/api/account/search", params={"q": "Galaxy"}).status_code == 401
    assert c.get("/api/account/series/1000").status_code == 401


def test_user_store_upgrades_a_version_1_database(tmp_path):
    db = sqlite3.connect(tmp_path / "users.db")
    db.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, plex_id INTEGER NOT NULL UNIQUE,
            username TEXT NOT NULL, nonce TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
            session_version INTEGER NOT NULL DEFAULT 1, mdblist_key TEXT, choices TEXT NOT NULL DEFAULT '{}',
            disabled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, last_seen REAL,
            requests INTEGER NOT NULL DEFAULT 0);
        INSERT INTO users (plex_id, username, nonce, token_hash, created_at) VALUES (501, 'alice', 'n1', 'h1', 0);
        PRAGMA user_version = 1;
    """)
    db.close()
    store = UserStore(tmp_path, Keyring("secret"))
    user = store.by_plex_id(501)
    assert user is not None and user.overrides == {}
    store.set_override(user.id, 1000, "dvd", "Galaxy Patrol")
    assert store.get(user.id).overrides == {1000: "dvd"}
    assert sqlite3.connect(tmp_path / "users.db").execute("PRAGMA user_version").fetchone()[0] == 2
    store.close()


# ----------------------------------------------------------- per-user logs
ADMIN = {"X-Admin-Token": "admin-secret"}


def texts(lines: list[dict]) -> str:
    return "\n".join(f"{line['level']} {line['text']}" for line in lines)


def test_users_read_their_own_log_and_the_admin_a_redacted_copy(mu, monkeypatch):
    import fake_tvdb

    c, plextv, *_ = mu()
    alice = user_path(sign_in(c, plextv))
    row = next(r for r in fake_tvdb.SEARCH_RESULTS["galaxy patrol"] if r["tvdb_id"] == "1000")
    monkeypatch.setitem(fake_tvdb.SEARCH_RESULTS, "my secret show", [dict(row, name="My Secret Show", translations={})])
    match = alice + "/library/metadata/matches"
    c.post(match, json={"type": 2, "title": "My Secret Show", "year": 2001,
                        "filename": "/mnt/alice-private/My Secret Show (2001)/S01E01.mkv"})
    c.post(match, json={"type": 2, "title": "Nothing Like It", "year": 1999})
    assert c.get(alice + "/library/metadata/series-1000").status_code == 200
    assert c.get(alice + "/library/metadata/series-999999").status_code == 404

    own = c.get("/api/account/log").json()
    assert own["log"] == {"enabled": True, "lines": 1000, "days": 30}
    full = texts(own["lines"])
    assert "Matched 'My Secret Show' (2001) to TVDB 1000 'My Secret Show' (2001), score" in full
    assert "No match for 'Nothing Like It' (1999)" in full
    assert "GET /library/metadata/series-999999 -> 404" in full
    assert "series-1000 -> 200" not in full  # requests that went fine aren't kept
    assert c.get("/api/account").json()["log"]["enabled"] is True

    assert c.get("/admin/api/users/1/log").status_code == 401
    seen = c.get("/admin/api/users/1/log", headers=ADMIN).json()
    assert seen["user"] == {"id": 1, "username": "alice"}
    redacted = texts(seen["lines"])
    assert "Matched <title> (2001) to TVDB 1000 <name> (2001), score" in redacted
    assert "No match for <title> (1999)" in redacted
    assert "GET /library/metadata/series-999999 -> 404" in redacted
    for private in ("Secret", "Nothing Like It", "alice-private"):
        assert private not in redacted
    assert len(seen["lines"]) == len(own["lines"])
    assert c.get("/admin/api/users/9/log", headers=ADMIN).status_code == 404

    sign_in(c, plextv, "bob")  # everyone sees only their own log
    assert c.get("/api/account/log").json()["lines"] == []


def test_account_page_actions_go_to_the_users_log(mu):
    c, plextv, *_ = mu()
    sign_in(c, plextv)
    c.put("/api/account/overrides/1000", headers=CSRF, json={"order": "dvd"})
    c.post("/api/account/rotate", headers=CSRF)
    log = texts(c.get("/api/account/log").json()["lines"])
    assert "Set TVDB 1000 to dvd order" in log and "Made a new agent URL" in log


def test_refusals_are_logged_for_the_user(mu):
    c, plextv, *_ = mu({"multi_user": {"rate_limit": 1}})
    path = user_path(sign_in(c, plextv))
    c.get(path + "/library/metadata/series-1000")
    assert c.get(path + "/library/metadata/series-1000").status_code == 429
    c.post("/admin/api/users/1/disable", headers=ADMIN)
    assert c.get(path + "/library/metadata/series-1000").status_code == 403
    log = texts(c.get("/admin/api/users/1/log", headers=ADMIN).json()["lines"])
    assert "WARNING Over the request limit (1 a minute); refused GET /library/metadata/series-1000" in log
    assert "GET /library/metadata/series-1000 -> 403: this account is disabled" in log


def test_logs_go_with_the_account(mu):
    c, plextv, *_ = mu()
    alice = user_path(sign_in(c, plextv))
    c.get(alice + "/library/metadata/series-999999")
    logs = c.app.state.multi_user.logs
    assert logs.lines(1)
    c.delete("/api/account", headers=CSRF)
    assert logs.lines(1) == []

    bob = user_path(sign_in(c, plextv, "bob"))
    c.get(bob + "/library/metadata/series-999999")
    assert logs.lines(2)
    c.delete("/admin/api/users/2", headers=ADMIN)
    assert logs.lines(2) == []


def test_per_user_logs_can_be_turned_off(mu, tmp_path):
    c, plextv, *_ = mu({"multi_user": {"log_lines": 0}})
    path = user_path(sign_in(c, plextv))
    c.get(path + "/library/metadata/series-999999")
    assert c.get("/api/account/log").json() == {"log": {"enabled": False, "lines": 0, "days": 30}, "lines": []}
    assert c.get("/admin/api/users/1/log", headers=ADMIN).json()["lines"] == []
    assert not (tmp_path / "logs.db").exists()
