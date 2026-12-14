"""Multi-user (hosted) mode.

One agent serves many Plex servers with the operator's TVDB key and one
shared cache. People sign in with Plex at ``/account`` and get a private
provider URL, ``PUBLIC_URL/u/<token>``; requests to it are handled as that
user, with the features they chose and their own MDBList key.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from importlib import resources
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import orders, userlog
from .config import Features, Settings
from .mdblist import MDBListClient
from .plex import PlexClient, PlexError, agent_title, default_profile_names, register, resolve_profiles
from .plextv import Pin, PlexTV, PlexTVError
from .userlog import UserLogStore, private_error
from .users import Keyring, User, UserStore

log = logging.getLogger(__name__)

USER_PATH = re.compile(r"^/u/([A-Za-z0-9_-]{16,64})(?=/|$)")
PROVIDER_PATH = re.compile(r"^/(?:$|library/|profiles/)")
SESSION_COOKIE = "tvdb_agent_session"
PIN_COOKIE = "tvdb_agent_pin"
PIN_MAX_AGE = 15 * 60
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "tvdb-agent"
MAX_QUEUE_WAIT = 15.0  # seconds a request may wait for the rate limit before getting 429

FEATURE_INFO: dict[str, tuple[str, str]] = {
    "imdb": ("IMDb ratings", "IMDb's rating for shows and episodes."),
    "tmdb": ("TMDB ratings and ids", "TMDB ratings, TMDB and IMDb ids TheTVDB lacks, and a TMDB search when TheTVDB finds nothing."),
    "mdblist": ("Rotten Tomatoes scores", "Tomatometer and Popcornmeter scores from MDBList, looked up with your MDBList API key."),
    "certified_fresh": ("Certified Fresh badge", "Rotten Tomatoes' Certified Fresh icon instead of the plain tomato for certified shows."),
    "episode_details": ("Episode cast and crew", "Guest stars, writers, directors and IMDb ids for every episode."),
    "theme_music": ("Theme music", "Theme songs from Plex's theme music service."),
    "season_titles": ("Season titles", "TheTVDB's season names instead of \"Season 1\", \"Season 2\"."),
}


class RateLimiter:
    """Token bucket per user: ``per_minute`` requests a minute, bursts up to
    the same number. Requests over the limit wait for their turn."""

    def __init__(self, per_minute: int) -> None:
        self.rate = per_minute / 60.0
        self.capacity = float(per_minute)
        self._buckets: dict[int, tuple[float, float]] = {}  # user -> (tokens, updated)

    def delay(self, key: int) -> float:
        """Seconds this request must wait. Over MAX_QUEUE_WAIT means "reject";
        anything less reserves the slot."""
        if self.rate <= 0:
            return 0.0
        now = time.monotonic()
        tokens, updated = self._buckets.get(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - updated) * self.rate)
        wait = 0.0 if tokens >= 1 else (1 - tokens) / self.rate
        if wait <= MAX_QUEUE_WAIT:
            tokens -= 1
        self._buckets[key] = (tokens, now)
        return wait


async def is_public_url(url: str) -> bool:
    """True when every address the URL's host resolves to is public. Server
    addresses come from the user's Plex account, so private ones (this host,
    its network, cloud metadata) are never contacted."""
    host = urlsplit(url).hostname
    if not host:
        return False
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except OSError:
            return False
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    return bool(addresses) and all(a.is_global for a in addresses)


class MultiUserState:
    def __init__(
        self,
        settings: Settings,
        users: UserStore,
        keyring: Keyring,
        mdblist: MDBListClient | None,
        offered: Features,
        plex_tv: PlexTV,
        plex_transport: Any = None,
        agent: Any = None,  # service.Agent, for show search and per-user overrides
    ) -> None:
        self.agent = agent
        self.settings = settings
        self.users = users
        self.keyring = keyring
        self.mdblist = mdblist
        self.offered = offered  # features this server can provide
        self.plex_tv = plex_tv
        self.plex_transport = plex_transport
        self.limiter = RateLimiter(settings.multi_user.rate_limit)
        mu = settings.multi_user
        self.logs = UserLogStore(settings.data_dir, mu.log_lines, mu.log_days) if mu.log_lines else None
        self._slots: dict[int, asyncio.Semaphore] = {}
        self.can_reach: Callable[[str], Awaitable[bool]] = is_public_url

    def slot(self, user_id: int) -> asyncio.Semaphore:
        sem = self._slots.get(user_id)
        if sem is None:
            sem = self._slots[user_id] = asyncio.Semaphore(self.settings.multi_user.max_concurrent)
        return sem

    def user_url(self, user: User) -> str:
        return f"{self.settings.public_url}/u/{user.token}"

    def log_info(self) -> dict:
        mu = self.settings.multi_user
        return {"enabled": self.logs is not None, "lines": mu.log_lines, "days": mu.log_days}

    def forget(self, user_id: int) -> None:
        """Remove what is kept about a user besides the account row."""
        if self.logs is not None:
            self.logs.delete_user(user_id)

    async def aclose(self) -> None:
        self.users.close()
        if self.logs is not None:
            self.logs.close()
        await self.plex_tv.aclose()


def _wants_html(scope: dict) -> bool:
    for name, value in scope.get("headers") or []:
        if name == b"accept":
            return b"text/html" in value
    return False


class UserPathMiddleware:
    """Route ``/u/<token>/...`` to the provider API as that user.

    The token is removed from the path before anything else sees it, so it
    never reaches the request log. What is logged while handling the request
    goes to the user's own log. Without a token, provider paths are not
    served in multi-user mode."""

    def __init__(self, app, state: MultiUserState) -> None:
        self.app = app
        self.state = state

    async def _reply(self, scope, receive, send, status: int, error: str, headers: dict | None = None) -> None:
        await JSONResponse({"error": error}, status_code=status, headers=headers)(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        method = scope.get("method", "GET")
        match = USER_PATH.match(path)
        if match is None:
            if PROVIDER_PATH.match(path):
                if path == "/" and _wants_html(scope):
                    await RedirectResponse("/account", status_code=303)(scope, receive, send)
                    return
                await self._reply(scope, receive, send, 404,
                                  f"This agent is shared: use your own provider URL from {self.state.settings.public_url}/account")
                return
            await self.app(scope, receive, send)
            return

        rest = path[match.end():] or "/"
        user = self.state.users.by_token(match.group(1))
        if user is None:
            log.info("%s /u/<unknown>%s -> 404", method, rest)
            await self._reply(scope, receive, send, 404,
                              f"Unknown agent URL. Copy yours from {self.state.settings.public_url}/account")
            return
        token = userlog.bind(self.state.logs, user.id)
        try:
            await self._serve(scope, receive, send, user, method, rest, match.end())
        finally:
            userlog.unbind(token)

    async def _serve(self, scope, receive, send, user: User, method: str, rest: str, prefix_len: int) -> None:
        if user.disabled:
            log.info("%s %s -> 403: this account is disabled", method, rest)
            await self._reply(scope, receive, send, 403, "This account is disabled")
            return
        wait = self.state.limiter.delay(user.id)
        if wait > MAX_QUEUE_WAIT:
            log.warning("Over the request limit (%s a minute); refused %s %s",
                        self.state.settings.multi_user.rate_limit, method, rest)
            await self._reply(scope, receive, send, 429, "Too many requests; slow down",
                              headers={"Retry-After": str(int(wait) + 1)})
            return
        if wait > 0:
            await asyncio.sleep(wait)

        raw = scope.get("raw_path") or scope["path"].encode()
        scope = dict(scope)
        scope["path"] = rest
        scope["raw_path"] = raw[prefix_len:] or b"/"
        scope["tvdb_user"] = user
        async with self.state.slot(user.id):
            self.state.users.seen(user.id)
            await self.app(scope, receive, send)


def install(app: FastAPI, state: MultiUserState) -> None:
    """Add the middleware and the account page + API."""
    settings = state.settings
    secure = (settings.public_url or "").startswith("https://")
    max_age = settings.multi_user.session_days * 86400
    app.add_middleware(UserPathMiddleware, state=state)

    # ---------------------------------------------------------- sessions
    def session_of(request: Request) -> tuple[User, dict] | None:
        data = state.keyring.decrypt_json(request.cookies.get(SESSION_COOKIE), max_age)
        if not data:
            return None
        user = state.users.get(int(data.get("u") or 0))
        if user is None or user.session_version != data.get("v"):
            return None
        return user, data

    def require_session(request: Request) -> tuple[User, dict]:
        found = session_of(request)
        if found is None:
            raise HTTPException(status_code=401, detail="Sign in with Plex first")
        # What this request logs goes to the user's log. Not unbound: every
        # request runs in its own task, whose context ends with it.
        userlog.bind(state.logs, found[0].id)
        return found

    def check_csrf(request: Request) -> None:
        # Browsers only send this header from our own page's fetch() calls.
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            raise HTTPException(status_code=403, detail=f"missing {CSRF_HEADER} header")

    def set_session(response: Response, user: User, plex_token: str | None) -> None:
        value = state.keyring.encrypt({"u": user.id, "v": user.session_version, "t": plex_token})
        response.set_cookie(SESSION_COOKIE, value, max_age=max_age, httponly=True, samesite="lax", secure=secure, path="/")

    def clear_cookies(response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
        response.delete_cookie(PIN_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")

    # ----------------------------------------------------------- account
    def features_view(user: User) -> list[dict]:
        active = user.features(state.offered)
        rows = []
        for name in Features.names():
            label, help_text = FEATURE_INFO[name]
            offered = getattr(state.offered, name)
            note = None
            if not offered:
                note = "Not available on this server"
            elif name == "mdblist" and not user.mdblist_key:
                note = "Add your MDBList API key below to use this"
            elif name == "certified_fresh" and not active.mdblist:
                note = "Needs Rotten Tomatoes scores"
            rows.append({
                "key": name,
                "label": label,
                "help": help_text,
                "offered": offered,
                "enabled": user.choices.get(name, True),
                "active": getattr(active, name),
                "note": note,
            })
        return rows

    def urls_view(user: User) -> list[dict]:
        base = state.user_url(user)
        defaults = set(default_profile_names(settings))
        rows = []
        for prof in settings.all_profiles():
            name = prof.name or ""
            rows.append({
                "profile": name,
                "agent": agent_title(settings, prof),
                "order": prof.episode_order,
                "url": base + prof.base_path,
                "default": name in defaults,
            })
        return rows

    def account_view(user: User, session: dict) -> dict:
        requests, last_seen = state.users.usage(user)
        problem = state.mdblist.key_errors.get(user.mdblist_key or "") if state.mdblist else None
        return {
            "signedIn": True,
            "title": settings.title,
            "user": {
                "username": user.username,
                "createdAt": user.created_at,
                "disabled": user.disabled,
                "requests": requests,
                "lastSeen": last_seen,
            },
            "urls": urls_view(user),
            "features": features_view(user),
            "mdblist": {"configured": bool(user.mdblist_key), "problem": problem},
            "canAddToPlex": bool(session.get("t")),
            "overrides": state.users.override_list(user.id),
            "orderNames": order_names(),
            "attribution": attribution(),
            "log": state.log_info(),
        }

    def order_names() -> dict[str, str]:
        return {orders.DEFAULT: "TheTVDB default"} | {o.slug: o.title for o in orders.ORDERS}

    def attribution() -> dict:
        return {"tmdb": state.offered.tmdb, "imdb": state.offered.imdb}

    def signups_open() -> bool:
        limit = settings.multi_user.max_users
        return not limit or state.users.count() < limit

    @app.get("/account", include_in_schema=False)
    async def account_page():
        html = resources.files("tvdb_agent").joinpath("static/account.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/api/account", include_in_schema=False)
    async def account_info(request: Request):
        found = session_of(request)
        if found is None:
            return {
                "signedIn": False,
                "title": settings.title,
                "signupsOpen": signups_open(),
                "inviteOnly": bool(settings.multi_user.allowed_users),
                "attribution": attribution(),
            }
        return account_view(*found)

    @app.post("/api/account/login", include_in_schema=False)
    async def login(request: Request):
        check_csrf(request)
        try:
            pin = await state.plex_tv.create_pin()
        except PlexTVError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        url = state.plex_tv.auth_url(pin, f"{settings.public_url}/account?signin=1")
        response = JSONResponse({"authUrl": url})
        response.set_cookie(PIN_COOKIE, state.keyring.encrypt({"id": pin.id, "code": pin.code}), max_age=PIN_MAX_AGE,
                            httponly=True, samesite="lax", secure=secure, path="/")
        return response

    @app.post("/api/account/login/check", include_in_schema=False)
    async def login_check(request: Request):
        check_csrf(request)
        data = state.keyring.decrypt_json(request.cookies.get(PIN_COOKIE), PIN_MAX_AGE)
        if not data:
            raise HTTPException(status_code=410, detail="This sign-in has expired; start again")
        pin = Pin(int(data["id"]), str(data["code"]))
        try:
            token = await state.plex_tv.check_pin(pin)
            if token is None:
                return {"status": "pending"}
            account = await state.plex_tv.account(token)
        except PlexTVError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        user = state.users.by_plex_id(account.id)
        if user is None:
            allowed = settings.multi_user.allowed_users
            if allowed and not (account.names() & set(allowed)):
                log.info("Refused sign-in by Plex account %s: not in allowed_users", account.id)
                raise HTTPException(status_code=403, detail="This server is invite-only and your Plex account is not on its list")
            if not signups_open():
                raise HTTPException(status_code=403, detail="This server has no room for more users")
            user = state.users.create(account.id, account.username)
            log.info("New user %s (Plex account %s)", user.id, account.id)
        elif user.username != account.username:
            state.users.set_username(user.id, account.username)
            user = state.users.get(user.id) or user
        response = JSONResponse({"status": "signed-in"})
        response.delete_cookie(PIN_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
        set_session(response, user, token)
        return response

    @app.post("/api/account/logout", include_in_schema=False)
    async def logout(request: Request):
        check_csrf(request)
        found = session_of(request)
        if found is not None:
            state.users.end_sessions(found[0].id)  # signs out every browser, so a copied cookie stops working too
        response = JSONResponse({"signedIn": False})
        clear_cookies(response)
        return response

    @app.put("/api/account/features", include_in_schema=False)
    async def set_features(request: Request):
        check_csrf(request)
        user, session = require_session(request)
        payload = await _json(request)
        chosen = payload.get("features") if isinstance(payload.get("features"), dict) else {}
        unknown = set(chosen) - set(Features.names())
        if unknown:
            raise HTTPException(status_code=400, detail=f"unknown features: {', '.join(sorted(unknown))}")
        choices = dict(user.choices)
        for name, value in chosen.items():
            if not isinstance(value, bool):
                raise HTTPException(status_code=400, detail=f"{name} must be true or false")
            choices[name] = value
        state.users.set_choices(user.id, choices)
        return account_view(state.users.get(user.id) or user, session)

    @app.put("/api/account/mdblist", include_in_schema=False)
    async def set_mdblist(request: Request):
        check_csrf(request)
        user, session = require_session(request)
        payload = await _json(request)
        key = str(payload.get("apiKey") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
            raise HTTPException(status_code=400, detail="That doesn't look like an MDBList API key")
        if state.mdblist is None:
            raise HTTPException(status_code=400, detail="Rotten Tomatoes scores are not available on this server")
        check = await state.mdblist.check_key(key)
        if check.ok is False:
            raise HTTPException(status_code=400, detail=check.message)
        state.mdblist.forget_key(user.mdblist_key)
        state.users.set_mdblist_key(user.id, key)
        view = account_view(state.users.get(user.id) or user, session)
        view["message"] = check.message if check.ok else f"Saved, but not tested: {check.message}"
        return view

    @app.delete("/api/account/mdblist", include_in_schema=False)
    async def clear_mdblist(request: Request):
        check_csrf(request)
        user, session = require_session(request)
        if state.mdblist is not None:
            state.mdblist.forget_key(user.mdblist_key)
        state.users.set_mdblist_key(user.id, None)
        return account_view(state.users.get(user.id) or user, session)

    @app.post("/api/account/rotate", include_in_schema=False)
    async def rotate(request: Request):
        check_csrf(request)
        user, session = require_session(request)
        user = state.users.rotate_token(user.id) or user
        log.info("Made a new agent URL; the old one no longer works")
        return account_view(user, session)

    @app.get("/api/account/servers", include_in_schema=False)
    async def servers(request: Request):
        _, session = require_session(request)
        if not session.get("t"):
            raise HTTPException(status_code=401, detail="Sign in with Plex again to list your servers")
        try:
            found = await state.plex_tv.servers(session["t"])
        except PlexTVError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"servers": [{"id": s.client_id, "name": s.name} for s in found]}

    @app.post("/api/account/register", include_in_schema=False)
    async def add_to_plex(request: Request):
        """Add this user's agent URLs to one of their Plex servers."""
        check_csrf(request)
        user, session = require_session(request)
        if user.disabled:
            raise HTTPException(status_code=403, detail="This account is disabled")
        if not session.get("t"):
            raise HTTPException(status_code=401, detail="Sign in with Plex again to add the agent to your server")
        payload = await _json(request)
        names = payload.get("profiles")
        try:
            profiles = resolve_profiles(settings, names if isinstance(names, list) else None)
            found = await state.plex_tv.servers(session["t"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PlexTVError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        server = next((s for s in found if s.client_id == payload.get("server")), None)
        if server is None:
            raise HTTPException(status_code=404, detail="That server is not one of the servers you own")

        tried = 0
        for url in server.urls():
            if not await state.can_reach(url):
                continue
            tried += 1
            client = PlexClient(url, server.token, transport=state.plex_transport, timeout=10, show_body=False)
            try:
                if await client.identity() != server.client_id:
                    continue
                results = await register(client, settings, profiles, state.user_url(user),
                                         owned_prefix=f"{settings.public_url}/u/")
            except PlexError as exc:
                log.info("Adding the agent to Plex: %s", private_error(exc))
                continue
            finally:
                await client.aclose()
            return {"ok": all(r.error is None for r in results), "server": server.name,
                    "results": [r.as_dict() for r in results]}
        reason = ("it has no public address (turn on Remote Access in Plex)" if not tried
                  else "none of its addresses answered")
        raise HTTPException(status_code=502, detail=f"Could not reach {server.name} from here: {reason}. "
                                                    "Add the URLs in Plex by hand instead.")

    # ------------------------------------------------- per-show overrides
    async def throttle(user: User) -> None:
        """Show lookups use the server's TheTVDB key, so they count towards
        the user's request limit like their Plex requests do."""
        wait = state.limiter.delay(user.id)
        if wait > MAX_QUEUE_WAIT:
            raise HTTPException(status_code=429, detail="Too many requests; try again in a minute")
        if wait > 0:
            await asyncio.sleep(wait)

    def user_ctx(user: User):
        return state.agent.make_ctx(settings.root, None, None, None, features=user.features(state.offered),
                                    user_overrides=user.overrides)

    @app.get("/api/account/search", include_in_schema=False)
    async def search_shows(request: Request, q: str = "", year: int | None = None):
        user, _ = require_session(request)
        q = q.strip()[:200]
        if not q:
            return {"results": []}
        await throttle(user)
        ctx = user_ctx(user)
        found = await state.agent._search(q, year, ctx)
        results = []
        for hit in found[:15]:
            md = state.agent._search_result_md(hit.row, hit.sid, hit.score, ctx)
            results.append({"seriesId": hit.sid, "title": md.get("title"), "year": md.get("year"), "thumb": md.get("thumb")})
        return {"results": results}

    @app.get("/api/account/series/{series_id}", include_in_schema=False)
    async def show_orders(request: Request, series_id: int):
        """The orderings TheTVDB has for a show, with season and episode counts."""
        user, _ = require_session(request)
        await throttle(user)
        ctx = user_ctx(user)
        series = await state.agent.series(series_id, ctx)
        names = orders.season_type_names(series)
        rows = []
        for slug in orders.series_available_orders(series):
            seasons = state.agent.season_infos(series, slug, await state.agent.episodes(series, slug, ctx))
            rows.append({
                "slug": slug,
                "name": names.get(slug) or order_names().get(slug, slug),
                "seasons": len([s for s in seasons if s.number != 0]),
                "episodes": sum(len(s.episodes) for s in seasons),
            })
        title, _ = state.agent._show_title(series, ctx)
        return {
            "seriesId": series_id,
            "title": title,
            "year": series.get("year"),
            "defaultOrder": orders.series_default_order(series),
            "orders": rows,
            "override": user.overrides.get(series_id),
        }

    @app.put("/api/account/overrides/{series_id}", include_in_schema=False)
    async def set_override(request: Request, series_id: int):
        check_csrf(request)
        user, _ = require_session(request)
        payload = await _json(request)
        order = orders.parse_order(payload.get("order"))
        if order is None:
            raise HTTPException(status_code=400, detail=f"unknown episode order '{payload.get('order')}'")
        await throttle(user)
        ctx = user_ctx(user)
        series = await state.agent.series(series_id, ctx)
        title, _ = state.agent._show_title(series, ctx)
        if order != orders.DEFAULT and order not in orders.series_available_orders(series):
            raise HTTPException(status_code=400, detail=f"TheTVDB has no {order_names().get(order, order)} for {title}")
        try:
            state.users.set_override(user.id, series_id, order, title)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("Set TVDB %s to %s order", series_id, order)
        return {"overrides": state.users.override_list(user.id)}

    @app.delete("/api/account/overrides/{series_id}", include_in_schema=False)
    async def delete_override(request: Request, series_id: int):
        check_csrf(request)
        user, _ = require_session(request)
        if not state.users.delete_override(user.id, series_id):
            raise HTTPException(status_code=404, detail="you have no override for that show")
        return {"overrides": state.users.override_list(user.id)}

    @app.get("/api/account/log", include_in_schema=False)
    async def account_log(request: Request):
        """The user's own log, in full."""
        user, _ = require_session(request)
        lines = state.logs.lines(user.id) if state.logs is not None else []
        return {"log": state.log_info(), "lines": lines}

    @app.delete("/api/account", include_in_schema=False)
    async def delete_account(request: Request):
        check_csrf(request)
        user, _ = require_session(request)
        if state.mdblist is not None:
            state.mdblist.forget_key(user.mdblist_key)
        state.users.delete(user.id)
        state.forget(user.id)
        with userlog.server_line():
            log.info("User %s deleted their account", user.id)
        response = JSONResponse({"signedIn": False})
        clear_cookies(response)
        return response


def admin_user_log(state: MultiUserState, user_id: int) -> list[dict]:
    """A user's log as the admin sees it: redacted."""
    return state.logs.lines(user_id, redacted=True) if state.logs is not None else []


def admin_users_view(state: MultiUserState) -> list[dict]:
    rows = []
    for u in state.users.all():
        requests, last_seen = state.users.usage(u)
        rows.append({
            "id": u.id,
            "username": u.username,
            "createdAt": u.created_at,
            "lastSeen": last_seen,
            "requests": requests,
            "disabled": u.disabled,
            "mdblistKey": bool(u.mdblist_key),
            "overrides": len(u.overrides),
            "featuresOff": sorted(k for k, v in u.choices.items() if not v),
        })
    return rows


async def _json(request: Request) -> dict:
    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    return payload if isinstance(payload, dict) else {}
