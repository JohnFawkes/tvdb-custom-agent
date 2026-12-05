"""Sign in with Plex (plex.tv PIN flow) and list a user's servers.

1. ``create_pin`` -> the browser goes to ``auth_url`` and signs in at plex.tv,
   which sends it back to ``forward_url``.
2. ``check_pin`` returns the account token once the PIN is authorised.
3. ``account`` and ``servers`` use that token.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx

PLEX_TV = "https://plex.tv"
AUTH_APP = "https://app.plex.tv/auth#?"


class PlexTVError(Exception):
    pass


@dataclass
class Pin:
    id: int
    code: str


@dataclass
class Account:
    id: int
    username: str
    email: str | None = None
    title: str | None = None

    def names(self) -> set[str]:
        """Lower-cased names this account can be listed under in allowed_users."""
        return {n.strip().lower() for n in (self.username, self.email, self.title) if n and n.strip()}


@dataclass
class Server:
    name: str
    client_id: str
    token: str | None
    connections: list[dict] = field(default_factory=list)

    def urls(self) -> list[str]:
        """Connection URLs, the ones a hosted service can most likely reach first:
        public addresses, then Plex's relay, then local network addresses."""

        def rank(c: dict) -> int:
            if c.get("relay"):
                return 1
            return 2 if c.get("local") else 0

        seen: list[str] = []
        for conn in sorted(self.connections, key=rank):
            uri = (conn.get("uri") or "").rstrip("/")
            if uri and uri not in seen:
                seen.append(uri)
        return seen


class PlexTV:
    def __init__(
        self,
        client_id: str,
        product: str,
        *,
        base_url: str = PLEX_TV,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.client_id = client_id
        self.product = product
        headers = {
            "Accept": "application/json",
            "X-Plex-Client-Identifier": client_id,
            "X-Plex-Product": product,
        }
        self._http = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, token: str | None = None, **params: Any) -> Any:
        headers = {"X-Plex-Token": token} if token else None
        try:
            resp = await self._http.request(method, path, params=params or None, headers=headers)
        except httpx.HTTPError as exc:
            raise PlexTVError(f"could not reach plex.tv ({type(exc).__name__})") from exc
        if resp.status_code == 401:
            raise PlexTVError("plex.tv did not accept the sign-in; sign in again")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise PlexTVError(f"plex.tv answered {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise PlexTVError("plex.tv sent an unexpected answer") from exc

    async def create_pin(self) -> Pin:
        data = await self._call("POST", "/api/v2/pins", strong="true")
        if not isinstance(data, dict) or not data.get("id") or not data.get("code"):
            raise PlexTVError("plex.tv did not create a sign-in code")
        return Pin(int(data["id"]), str(data["code"]))

    def auth_url(self, pin: Pin, forward_url: str) -> str:
        return AUTH_APP + urlencode({
            "clientID": self.client_id,
            "code": pin.code,
            "forwardUrl": forward_url,
            "context[device][product]": self.product,
        })

    async def check_pin(self, pin: Pin) -> str | None:
        """The account token once the user has signed in; None until then.
        Raises PlexTVError when the PIN has expired."""
        data = await self._call("GET", f"/api/v2/pins/{pin.id}", code=pin.code)
        if not isinstance(data, dict):
            raise PlexTVError("this sign-in has expired; start again")
        return data.get("authToken") or None

    async def account(self, token: str) -> Account:
        data = await self._call("GET", "/api/v2/user", token=token)
        if not isinstance(data, dict) or data.get("id") is None:
            raise PlexTVError("plex.tv did not return the account")
        return Account(
            id=int(data["id"]),
            username=str(data.get("username") or data.get("title") or data["id"]),
            email=data.get("email") or None,
            title=data.get("title") or None,
        )

    async def servers(self, token: str) -> list[Server]:
        """Servers this account owns (only an owner can add metadata agents)."""
        data = await self._call("GET", "/api/v2/resources", token=token, includeHttps="1", includeRelay="1")
        found = []
        for res in data if isinstance(data, list) else []:
            provides = str(res.get("provides") or "").split(",")
            if "server" not in provides or not res.get("owned"):
                continue
            found.append(Server(
                name=str(res.get("name") or "Plex Media Server"),
                client_id=str(res.get("clientIdentifier") or ""),
                token=res.get("accessToken") or token,
                connections=[c for c in res.get("connections") or [] if isinstance(c, dict)],
            ))
        return found
