"""Jetons OAuth2 (client_credentials) de PISTE, mis en cache par environnement."""

from __future__ import annotations

import asyncio
import time

import httpx

from .config import ENVIRONMENTS, Settings


class AuthError(RuntimeError):
    pass


class TokenManager:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self._settings = settings
        self._http = http
        self._tokens: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, env: str) -> str:
        cached = self._tokens.get(env)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        lock = self._locks.setdefault(env, asyncio.Lock())
        async with lock:
            cached = self._tokens.get(env)
            if cached and cached[1] > time.time() + 60:
                return cached[0]
            token, ttl = await self._fetch(env)
            self._tokens[env] = (token, time.time() + ttl)
            return token

    def invalidate(self, env: str) -> None:
        self._tokens.pop(env, None)

    async def _fetch(self, env: str) -> tuple[str, float]:
        creds = self._settings.credentials.get(env)
        if creds is None:
            var = "PISTE_CLIENT_ID/PISTE_CLIENT_SECRET" if env == "production" else "PISTE_SANDBOX_CLIENT_ID/PISTE_SANDBOX_CLIENT_SECRET"
            raise AuthError(f"Aucun identifiant OAuth pour l'environnement {env!r} : définir {var}.")
        resp = await self._http.post(
            ENVIRONMENTS[env]["oauth"],
            data={
                "grant_type": "client_credentials",
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
                "scope": "openid",
            },
        )
        if resp.status_code != 200:
            raise AuthError(f"Échec de l'authentification PISTE ({env}) : HTTP {resp.status_code} {resp.text[:300]}")
        payload = resp.json()
        return payload["access_token"], float(payload.get("expires_in", 3600))
