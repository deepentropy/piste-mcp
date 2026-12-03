"""Client HTTP vers la passerelle PISTE : jeton, quotas, nouvelles tentatives."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from .auth import TokenManager
from .config import ENVIRONMENTS, Settings
from .quota import QuotaManager, _retry_after
from .registry import ApiDef


class PisteError(RuntimeError):
    pass


class PisteClient:
    def __init__(self, settings: Settings, quotas: QuotaManager, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.quotas = quotas
        self.http = http or httpx.AsyncClient(timeout=settings.timeout, follow_redirects=True)
        self.tokens = TokenManager(settings, self.http)

    async def aclose(self) -> None:
        await self.http.aclose()

    def build_url(self, api: ApiDef, path: str, path_params: dict[str, Any] | None, env: str) -> str:
        def substitute(match: re.Match[str]) -> str:
            name = match.group(1)
            if not path_params or name not in path_params:
                raise PisteError(f"Paramètre de chemin manquant : {name}")
            return quote(str(path_params[name]), safe="")

        path = re.sub(r"\{([^}]+)\}", substitute, path)
        if path.startswith("http://") or path.startswith("https://"):
            raise PisteError("Indiquer un chemin relatif à l'API, pas une URL complète.")
        base = api.effective_base_path
        if base is None:
            raise PisteError(
                f"Chemin de base inconnu pour {api.name}. Déposer sa spécification Swagger dans specs/{api.slug}.json "
                "ou indiquer un chemin complet commençant par le préfixe de la passerelle."
            )
        if not path.startswith("/"):
            path = "/" + path
        if not path.startswith(base + "/") and path != base:
            path = base + path
        return ENVIRONMENTS[env]["gateway"] + path

    async def request(
        self,
        api: ApiDef,
        method: str,
        path: str,
        *,
        path_params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        env: str | None = None,
        content_type: str = "application/json",
    ) -> dict[str, Any]:
        env = self.settings.resolve_env(env)
        url = self.build_url(api, path, path_params, env)
        req_headers = {"Accept": "application/json"}
        if api.cpro_account:
            account = self.settings.cpro_account.get(env)
            if account:
                req_headers["cpro-account"] = account
        req_headers.update(headers or {})
        params = {k: v for k, v in (query or {}).items() if v is not None}

        attempt, refreshed = 0, False
        while True:
            await self.quotas.acquire(api.slug)
            token = await self.tokens.get(env)
            kwargs: dict[str, Any] = {"params": params, "headers": {**req_headers, "Authorization": f"Bearer {token}"}}
            if body is not None:
                if content_type == "application/json":
                    kwargs["json"] = body
                elif content_type == "application/x-www-form-urlencoded":
                    kwargs["data"] = body
                else:
                    kwargs["content"] = body if isinstance(body, (str, bytes)) else json.dumps(body)
                    kwargs["headers"]["Content-Type"] = content_type
            try:
                resp = await self.http.request(method.upper(), url, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < self.settings.max_retries:
                    attempt += 1
                    await asyncio.sleep(2**attempt)
                    continue
                raise PisteError(f"Erreur réseau vers {url} : {exc}") from exc

            gateway = self.quotas.record_response(api.slug, resp.status_code, resp.headers)
            if resp.status_code == 401 and not refreshed:
                self.tokens.invalidate(env)
                refreshed = True
                continue
            if resp.status_code == 429 and attempt < self.settings.max_retries:
                # record_response a bloqué l'API jusqu'à Retry-After : quotas.acquire attendra (ou refusera si trop long)
                attempt += 1
                continue
            if resp.status_code in (502, 503, 504) and attempt < self.settings.max_retries:
                attempt += 1
                delay = _retry_after(resp.headers)
                delay = min(delay if delay is not None else 2**attempt, self.settings.max_wait_seconds)
                await asyncio.sleep(delay)
                continue
            return self._format(resp, env, gateway, attempt)

    def _format(self, resp: httpx.Response, env: str, gateway: dict[str, Any] | None, retries: int) -> dict[str, Any]:
        out: dict[str, Any] = {"status": resp.status_code, "ok": resp.is_success, "environment": env, "url": str(resp.request.url)}
        if retries:
            out["retries"] = retries
        if gateway:
            out["quota"] = gateway
        ctype = resp.headers.get("content-type", "")
        if "json" in ctype:
            try:
                out["data"] = resp.json()
            except ValueError:
                out["text"] = resp.text
        elif ctype.startswith("text/") or not resp.content:
            out["text"] = resp.text
        else:
            out["content_type"] = ctype
            out["bytes"] = len(resp.content)
            out["note"] = "Contenu binaire non affiché."
        if not resp.is_success:
            out["hint"] = _hint(resp)
        return out


def _hint(resp: httpx.Response) -> str:
    code = resp.status_code
    auth = resp.headers.get("www-authenticate", "")
    if code == 403:
        return ("Accès refusé. La passerelle PISTE renvoie aussi 403 pour un chemin qui n'existe pas dans l'API : "
                "vérifier d'abord le chemin (piste_list_operations). Sinon, l'API n'est pas cochée dans l'application PISTE "
                "(Applications → Modifier l'application → cocher l'API) ou ses CGU ne sont pas acceptées ; "
                "pour Chorus Pro et G2B, vérifier aussi le compte technique (en-tête cpro-account).")
    if code == 401 or "invalid_token" in auth:
        return "Jeton refusé : vérifier les identifiants OAuth et l'environnement (production / sandbox)."
    if code == 404:
        return "Ressource ou chemin introuvable : vérifier le chemin de base et l'opération."
    if code == 400:
        return "Requête invalide : vérifier les paramètres et le corps avec piste_describe_operation."
    if code == 429:
        return "Quota de la passerelle dépassé malgré les nouvelles tentatives ; réessayer plus tard (voir piste_quota_status)."
    return ""
