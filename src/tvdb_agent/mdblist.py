"""Rotten Tomatoes scores for shows via MDBList (https://mdblist.com).

Rotten Tomatoes has no public API or dataset; MDBList aggregates its
Tomatometer (critics) and Popcornmeter (audience) scores and looks shows up
by TVDB or IMDb id. Enabled when ``MDBLIST_API_KEY`` is set (free account:
mdblist.com > Preferences > API; 1,000 requests a day).

Results are kept for a week in ``DATA_DIR/mdblist.json`` so restarts don't
spend the daily request allowance again.

MDBList has no "Certified Fresh" field, but certified titles carry a
Certified Fresh keyword (``append_to_response=keyword``, same request). Those
get Plex's Certified Fresh badge (``rottentomatoes://image.rating.certified``)
instead of the plain tomato.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

BASE_URL = "https://api.mdblist.com"
FRESH = 60  # Rotten Tomatoes: >= 60% is fresh (critics) / upright popcorn (audience)
CERTIFIED_KEYWORD = "certified fresh"
# Names MDBList has used for the Popcornmeter (its media ratings, list filters and sorts).
AUDIENCE_SOURCES = ("popcorn", "tomatoesaudience", "audience", "rtaudience", "popcornmeter")
CACHE_VERSION = 2  # 2: entries include the Certified Fresh flag


@dataclass(frozen=True)
class RTScores:
    critic: int | None = None  # Tomatometer, 0-100
    audience: int | None = None  # Popcornmeter, 0-100
    certified: bool = False  # Certified Fresh

    def plex_ratings(self) -> list[dict]:
        """Plex Rating entries with the matching tomato / popcorn icons."""
        out = []
        if self.critic is not None:
            if self.critic >= FRESH:
                icon = "certified" if self.certified else "ripe"
            else:
                icon = "rotten"
            out.append({"image": f"rottentomatoes://image.rating.{icon}", "type": "critic",
                        "value": round(self.critic / 10, 1)})
        if self.audience is not None:
            icon = "upright" if self.audience >= FRESH else "spilled"
            out.append({"image": f"rottentomatoes://image.rating.{icon}", "type": "audience",
                        "value": round(self.audience / 10, 1)})
        return out


def _score(entry: dict) -> int | None:
    for field in ("value", "score"):
        value = entry.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
            return int(round(value))
        if isinstance(value, str):
            try:
                number = float(value.rstrip("%"))
            except ValueError:
                continue
            if 0 <= number <= 100:
                return int(round(number))
    return None


def _norm(text: object) -> str:
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def is_certified(record: dict | None, keyword: str | None = CERTIFIED_KEYWORD) -> bool:
    """True when the record's keywords include ``keyword``, ignoring case,
    spaces and punctuation ("certified-fresh", "Certified Fresh", ...)."""
    wanted = _norm(keyword)
    if not wanted:
        return False
    for kw in (record or {}).get("keywords") or []:
        name = kw.get("name") if isinstance(kw, dict) else kw
        if wanted in _norm(name):
            return True
    return False


def parse_scores(record: dict | None, certified_keyword: str | None = CERTIFIED_KEYWORD) -> RTScores:
    """Pick the Rotten Tomatoes scores out of an MDBList title record."""
    critic = audience = None
    for entry in (record or {}).get("ratings") or []:
        source = str(entry.get("source") or "").lower()
        if source == "tomatoes" and critic is None:
            critic = _score(entry)
        elif source in AUDIENCE_SOURCES and audience is None:
            audience = _score(entry)
    return RTScores(critic, audience, is_certified(record, certified_keyword))


class _Unavailable(Exception):
    pass


class MDBListClient:
    def __init__(
        self,
        api_key: str,
        data_dir: str | os.PathLike | None = None,
        *,
        base_url: str = BASE_URL,
        ttl: float = 7 * 24 * 3600,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 20.0,
        max_concurrency: int = 4,
        certified_keyword: str | None = CERTIFIED_KEYWORD,
    ) -> None:
        self.api_key = api_key.strip()
        self.certified_keyword = certified_keyword
        self.ttl = ttl
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                       headers={"Accept": "application/json", "User-Agent": "tvdb-custom-agent"})
        self._sem = asyncio.Semaphore(max_concurrency)
        self._paused_until = 0.0
        self._inflight: dict[str, asyncio.Future] = {}
        self.path = Path(data_dir) / "mdblist.json" if data_dir else None
        self._cache: dict[str, dict] = self._load()
        self._dirty = 0

    # ------------------------------------------------------------ storage
    def _load(self) -> dict[str, dict]:
        if not self.path or not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as exc:
            log.warning("Ignoring unreadable %s: %s", self.path, exc)
            return {}

    def save(self) -> None:
        if not self.path or not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            keep = {k: v for k, v in self._cache.items() if now - v.get("t", 0) < self.ttl}
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(keep, fh)
            os.replace(tmp, self.path)
            self._dirty = 0
        except OSError as exc:
            log.warning("Could not save %s: %s", self.path, exc)

    async def aclose(self) -> None:
        self.save()
        await self._http.aclose()

    # ------------------------------------------------------------- lookup
    async def _request(self, path: str) -> dict:
        if time.time() < self._paused_until:
            raise _Unavailable("paused")
        async with self._sem:
            try:
                resp = await self._http.get(path, params={"apikey": self.api_key, "append_to_response": "keyword"})
            except httpx.HTTPError as exc:
                raise _Unavailable(f"MDBList {path} failed: {exc}") from exc
        if resp.status_code == 404:
            return {}
        if resp.status_code in (401, 403):
            self._paused_until = time.time() + 600
            log.error("MDBList rejected MDBLIST_API_KEY (%s): %s", resp.status_code, resp.text[:200])
            raise _Unavailable("bad key")
        if resp.status_code == 429:
            retry = resp.headers.get("Retry-After", "")
            wait = float(retry) if retry.isdigit() else 3600
            self._paused_until = time.time() + min(wait, 6 * 3600)
            log.warning("MDBList request limit reached; Rotten Tomatoes ratings paused for %d min", wait // 60)
            raise _Unavailable("rate limited")
        if resp.status_code >= 400:
            raise _Unavailable(f"MDBList {path} -> {resp.status_code}")
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise _Unavailable(f"MDBList {path}: {data['error']}")
        return data if isinstance(data, dict) else {}

    async def show_scores(self, tvdb_id: int | None, imdb_id: str | None = None) -> RTScores:
        """Rotten Tomatoes scores of a show, by TVDB id (falling back to IMDb id)."""
        key = f"tvdb:{tvdb_id}" if tvdb_id else f"imdb:{imdb_id}"
        if not tvdb_id and not imdb_id:
            return RTScores()
        hit = self._cache.get(key)
        if hit and hit.get("v") == CACHE_VERSION and time.time() - hit.get("t", 0) < self.ttl:
            return RTScores(hit.get("c"), hit.get("a"), bool(hit.get("cf")))
        pending = self._inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        store = False
        try:
            scores = await self._fetch(tvdb_id, imdb_id)
            store = True
        except _Unavailable as exc:
            log.debug("%s", exc)
            scores = RTScores()  # failures are not stored
        except Exception as exc:  # never let ratings break metadata
            log.warning("MDBList lookup for %s failed: %s", key, exc)
            scores = RTScores()
        finally:
            self._inflight.pop(key, None)
        if store:
            self._cache[key] = {"v": CACHE_VERSION, "t": time.time(), "c": scores.critic,
                                "a": scores.audience, "cf": scores.certified}
            self._dirty += 1
            if self._dirty >= 25:
                self.save()
        future.set_result(scores)
        return scores

    async def _fetch(self, tvdb_id: int | None, imdb_id: str | None) -> RTScores:
        record: dict = {}
        if tvdb_id:
            record = await self._request(f"/tvdb/show/{int(tvdb_id)}")
        if not record.get("ratings") and imdb_id:
            record = await self._request(f"/imdb/show/{imdb_id}")
        return parse_scores(record, self.certified_keyword)
