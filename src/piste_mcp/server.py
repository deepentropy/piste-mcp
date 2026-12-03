"""Serveur MCP : outils génériques pour toutes les API PISTE + raccourcis Légifrance et JUDILIBRE."""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from mcp.server.mcpserver import MCPServer

from .client import PisteClient, PisteError
from .config import Settings
from .openapi import Spec
from .quota import GLOBAL, QuotaExceeded, QuotaManager
from .registry import Registry

INSTRUCTIONS = """\
Accès aux API publiques de l'État publiées sur PISTE (piste.gouv.fr) : Légifrance, JUDILIBRE,
Chorus Pro (Factures, Structures, Engagements…), DUME, DECP, facturation électronique G2B, etc.

Méthode conseillée :
1. piste_list_apis pour trouver l'identifiant de l'API ;
2. piste_list_operations puis piste_describe_operation pour connaître les paramètres ;
3. piste_call pour appeler l'opération (ou directement method + path).
Pour le droit français, préférer les raccourcis legifrance_* et judilibre_*.
Les quotas sont appliqués automatiquement ; piste_quota_status montre la consommation et ce qu'il reste.
"""

mcp = MCPServer("piste", instructions=INSTRUCTIONS)


class _State:
    def __init__(self) -> None:
        self.settings = Settings.from_env()
        self.registry = Registry(self.settings)
        self.quotas = QuotaManager(self.settings.state_dir, self.registry.default_limits(), self.settings.max_wait_seconds)
        self.client = PisteClient(self.settings, self.quotas)


_state: _State | None = None


def state() -> _State:
    global _state
    if _state is None:
        _state = _State()
    return _state


def _truncate(result: dict[str, Any], max_chars: int | None) -> dict[str, Any]:
    limit = max_chars or state().settings.max_response_chars
    for key in ("data", "text"):
        if key in result:
            text = result[key] if isinstance(result[key], str) else json.dumps(result[key], ensure_ascii=False)
            if len(text) > limit:
                result[key] = text[:limit]
                result["truncated"] = f"Réponse tronquée à {limit} caractères sur {len(text)} ; affiner la requête ou augmenter max_chars."
    return result


def _error(exc: Exception) -> dict[str, Any]:
    kind = "quota" if isinstance(exc, QuotaExceeded) else "error"
    return {"ok": False, kind: str(exc)}


# ====================================================================== outils génériques
@mcp.tool()
def piste_list_apis() -> dict[str, Any]:
    """Liste les API PISTE disponibles : identifiant, description, chemin de base, état de la spécification."""
    st = state()
    creds = {env: env in st.settings.credentials for env in ("production", "sandbox")}
    return {
        "default_environment": st.settings.default_env,
        "credentials_configured": creds,
        "specs_dir": str(st.settings.specs_dir),
        "apis": [api.summary() for api in st.registry.apis.values()],
    }


@mcp.tool()
def piste_list_operations(api: str, contains: str | None = None, tag: str | None = None, limit: int = 150) -> dict[str, Any]:
    """Liste les opérations d'une API (d'après sa spécification OpenAPI). Filtre optionnel par texte ou tag."""
    try:
        a = state().registry.get(api)
    except KeyError as exc:
        return _error(exc)
    if not a.spec:
        return {
            "api": a.slug,
            "operations": [],
            "note": (a.spec_error or "Aucune spécification chargée.")
            + f" Utiliser piste_install_spec ou déposer le fichier Swagger dans {state().settings.specs_dir / (a.slug + '.json')}."
            + (f" Documentation : {a.docs}" if a.docs else "")
            + " piste_call reste utilisable avec method + path.",
        }
    ops = a.spec.list(contains, tag)
    out: dict[str, Any] = {"api": a.slug, "base_path": a.effective_base_path, "count": len(ops), "operations": ops[:limit]}
    if len(ops) > limit:
        out["note"] = f"{len(ops) - limit} opérations non affichées ; filtrer avec contains ou tag."
    return out


@mcp.tool()
def piste_describe_operation(api: str, operation: str) -> dict[str, Any]:
    """Décrit une opération : paramètres, schéma du corps, réponses. operation = operationId ou « POST /chemin »."""
    try:
        a = state().registry.get(api)
    except KeyError as exc:
        return _error(exc)
    if not a.spec:
        return {"ok": False, "error": f"Pas de spécification pour {a.slug}."}
    op = a.spec.find(operation)
    if not op:
        return {"ok": False, "error": f"Opération {operation!r} introuvable ; voir piste_list_operations."}
    return a.spec.describe(op)


@mcp.tool()
async def piste_call(
    api: str,
    operation: str | None = None,
    method: str | None = None,
    path: str | None = None,
    path_params: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    body: Any = None,
    environment: str | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Appelle une API PISTE.

    Soit `operation` (operationId de la spec), soit `method` + `path` (relatif au chemin de base de l'API).
    `path_params` remplit les {variables} du chemin, `query` la chaîne de requête, `body` le corps JSON.
    `environment` : production (défaut) ou sandbox. Le résultat inclut l'état des quotas de la passerelle.
    """
    st = state()
    try:
        a = st.registry.get(api)
        content_type = "application/json"
        if operation:
            if not a.spec:
                raise PisteError(f"Pas de spécification pour {a.slug} : utiliser method + path.")
            op = a.spec.find(operation)
            if not op:
                raise PisteError(f"Opération {operation!r} introuvable.")
            method, path = op.method, op.path
            if op.request_body:
                content_type = op.request_body["content_type"]
        if not method or not path:
            raise PisteError("Indiquer `operation`, ou bien `method` et `path`.")
        result = await st.client.request(
            a, method, path, path_params=path_params, query=query, body=body, env=environment, content_type=content_type
        )
    except (PisteError, QuotaExceeded, KeyError, ValueError) as exc:
        return _error(exc)
    except Exception as exc:  # erreurs d'authentification, réseau…
        return _error(exc)
    return _truncate(result, max_chars)


@mcp.tool()
def piste_quota_status(api: str | None = None) -> dict[str, Any]:
    """Consommation et limites : appels du jour / du mois (UTC), limites locales, quotas restants signalés par PISTE."""
    st = state()
    try:
        key = None if api is None else (GLOBAL if api == GLOBAL else st.registry.get(api).slug)
    except KeyError as exc:
        return _error(exc)
    return st.quotas.status(key, known_apis=list(st.registry.apis))


@mcp.tool()
def piste_set_quota(
    api: str,
    per_second: int | None = None,
    per_minute: int | None = None,
    per_day: int | None = None,
    per_month: int | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Fixe les limites locales d'une API (ou "*" pour toutes les API cumulées).

    Valeur absente = inchangée, 0 = illimité. reset=true revient aux valeurs par défaut du catalogue.
    Les limites sont enregistrées et s'appliquent aux appels suivants.
    """
    st = state()
    try:
        key = GLOBAL if api == GLOBAL else st.registry.get(api).slug
    except KeyError as exc:
        return _error(exc)
    if reset:
        limits = st.quotas.reset_limits(key)
    else:
        limits = st.quotas.set_limits(key, per_second=per_second, per_minute=per_minute, per_day=per_day, per_month=per_month)
    return {"ok": True, "api": key, "limits": limits.as_dict() or "illimité"}


@mcp.tool()
async def piste_install_spec(api: str, source: str) -> dict[str, Any]:
    """Installe la spécification Swagger/OpenAPI d'une API depuis une URL publique ou un fichier local."""
    st = state()
    try:
        a = st.registry.get(api)
        if re.match(r"^https?://", source):
            async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
                resp = await http.get(source)
                resp.raise_for_status()
                text = resp.text
        else:
            text = Path(source).expanduser().read_text(encoding="utf-8-sig")
        try:
            doc = json.loads(text)
        except ValueError:
            doc = yaml.safe_load(text)
        spec = Spec(doc)
        st.settings.specs_dir.mkdir(parents=True, exist_ok=True)
        for old in st.settings.specs_dir.glob(f"{a.slug}.*"):
            old.unlink()
        target = st.settings.specs_dir / f"{a.slug}.json"
        target.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        st.registry.load_specs()
    except Exception as exc:
        return _error(exc)
    return {"ok": True, "api": a.slug, "file": str(target), "title": spec.title, "operations": len(spec.operations), "base_path": a.effective_base_path}


# ====================================================================== Légifrance
def _strip_html(text: str | None) -> str:
    text = re.sub(r"<br\s*/?>|</p>", "\n", text or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def _ms(day: str | None) -> int:
    d = date.fromisoformat(day) if day else datetime.now(timezone.utc).date()
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


def _compact_lf_results(data: dict[str, Any]) -> dict[str, Any]:
    results = []
    for r in data.get("results", []) or []:
        item: dict[str, Any] = {}
        titles = [{k: t.get(k) for k in ("id", "cid", "title") if t.get(k)} for t in r.get("titles", []) or []]
        if titles:
            item["titles"] = titles
        for key in ("nature", "etat", "date", "origin"):
            if r.get(key):
                item[key] = r[key]
        if r.get("text"):
            item["text"] = _strip_html(r["text"])[:500]
        extracts = []
        for section in r.get("sections", []) or []:
            for ex in section.get("extracts", []) or []:
                extracts.append({
                    "id": ex.get("id"),
                    "num": ex.get("num"),
                    "status": ex.get("legalStatus"),
                    "section": section.get("title"),
                    "snippet": _strip_html(" ".join(ex.get("values") or []))[:400],
                })
        for ex in r.get("extracts", []) or []:
            extracts.append({"id": ex.get("id"), "num": ex.get("num"), "status": ex.get("legalStatus"), "snippet": _strip_html(" ".join(ex.get("values") or []))[:400]})
        if extracts:
            item["extracts"] = extracts
        results.append(item)
    return {"total": data.get("totalResultNumber"), "results": results}


async def _legifrance(path: str, body: dict[str, Any], environment: str | None) -> dict[str, Any]:
    st = state()
    return await st.client.request(st.registry.get("legifrance"), "POST", path, body=body, env=environment)


@mcp.tool()
async def legifrance_search(
    query: str,
    fond: str = "ALL",
    code_name: str | None = None,
    date: str | None = None,
    page: int = 1,
    page_size: int = 10,
    environment: str | None = None,
) -> dict[str, Any]:
    """Recherche plein texte dans Légifrance.

    fond : ALL, CODE_DATE (codes en vigueur à `date`), LODA_DATE (lois et décrets), JORF, JURI (judiciaire),
    CETAT (administratif), CONSTIT, KALI (conventions collectives), CIRC, CNIL, ACCO.
    code_name : restreint à un code (ex. « Code civil ») avec fond=CODE_DATE. date : AAAA-MM-JJ (défaut aujourd'hui).
    """
    filtres: list[dict[str, Any]] = []
    if fond in ("CODE_DATE", "LODA_DATE"):
        filtres.append({"facette": "DATE_VERSION", "singleDate": _ms(date)})
    if code_name:
        filtres.append({"facette": "NOM_CODE", "valeurs": [code_name]})
    body = {
        "fond": fond,
        "recherche": {
            "champs": [{"typeChamp": "ALL", "criteres": [{"typeRecherche": "TOUS_LES_MOTS_DANS_UN_CHAMP", "valeur": query, "operateur": "ET"}], "operateur": "ET"}],
            "filtres": filtres,
            "pageNumber": page,
            "pageSize": page_size,
            "operateur": "ET",
            "sort": "PERTINENCE",
            "typePagination": "DEFAUT",
        },
    }
    try:
        res = await _legifrance("/search", body, environment)
    except Exception as exc:
        return _error(exc)
    if res.get("ok") and isinstance(res.get("data"), dict):
        res["data"] = _compact_lf_results(res["data"])
    return _truncate(res, None)


def _article_view(article: dict[str, Any]) -> dict[str, Any]:
    out = {k: article.get(k) for k in ("id", "cid", "num", "etat", "dateDebut", "dateFin", "nota") if article.get(k)}
    for key in ("dateDebut", "dateFin"):
        if isinstance(out.get(key), (int, float)):
            out[key] = datetime.fromtimestamp(out[key] / 1000, tz=timezone.utc).date().isoformat()
    if out.get("nota"):
        out["nota"] = _strip_html(out["nota"])
    out["texte"] = _strip_html(article.get("texteHtml") or article.get("texte"))
    ctx = article.get("context") or {}
    titles = [t.get("titre") for t in (ctx.get("titreTxt") or []) if t.get("titre")]
    if titles:
        out["texte_parent"] = titles[0]
    versions = article.get("articleVersions") or []
    if versions:
        out["versions"] = [{k: v.get(k) for k in ("id", "etat", "dateDebut", "dateFin")} for v in versions][:20]
        for v in out["versions"]:
            for key in ("dateDebut", "dateFin"):
                if isinstance(v.get(key), (int, float)):
                    v[key] = datetime.fromtimestamp(v[key] / 1000, tz=timezone.utc).date().isoformat()
    return out


@mcp.tool()
async def legifrance_get_article(article_id: str, environment: str | None = None) -> dict[str, Any]:
    """Texte intégral d'un article Légifrance à partir de son identifiant (LEGIARTI…, JORFARTI…, KALIARTI…)."""
    try:
        res = await _legifrance("/consult/getArticle", {"id": article_id}, environment)
    except Exception as exc:
        return _error(exc)
    if res.get("ok") and isinstance(res.get("data"), dict) and res["data"].get("article"):
        res["data"] = _article_view(res["data"]["article"])
    return _truncate(res, None)


@mcp.tool()
async def legifrance_get_code_article(code_name: str, article_number: str, date: str | None = None, environment: str | None = None) -> dict[str, Any]:
    """Article d'un code dans sa version en vigueur à `date` (AAAA-MM-JJ, défaut aujourd'hui).

    Exemple : code_name="Code civil", article_number="373-2-9".
    """
    body = {
        "fond": "CODE_DATE",
        "recherche": {
            "champs": [{"typeChamp": "NUM_ARTICLE", "criteres": [{"typeRecherche": "EXACTE", "valeur": article_number, "operateur": "ET"}], "operateur": "ET"}],
            "filtres": [{"facette": "NOM_CODE", "valeurs": [code_name]}, {"facette": "DATE_VERSION", "singleDate": _ms(date)}],
            "pageNumber": 1,
            "pageSize": 10,
            "operateur": "ET",
            "sort": "PERTINENCE",
            "typePagination": "ARTICLE",
        },
    }
    try:
        res = await _legifrance("/search", body, environment)
        if not res.get("ok"):
            return res
        candidates = _compact_lf_results(res.get("data") or {})["results"]
        ids = [ex["id"] for r in candidates for ex in r.get("extracts", []) if (ex.get("num") or "").strip() == article_number.strip()]
        if not ids:
            return {"ok": False, "error": f"Article {article_number} introuvable dans « {code_name} » (vérifier le nom exact du code).", "candidates": candidates[:3]}
        art = await _legifrance("/consult/getArticle", {"id": ids[0]}, environment)
    except Exception as exc:
        return _error(exc)
    if art.get("ok") and isinstance(art.get("data"), dict) and art["data"].get("article"):
        art["data"] = {"code": code_name, "date_version": date or datetime.now(timezone.utc).date().isoformat(), **_article_view(art["data"]["article"])}
    return _truncate(art, None)


# ====================================================================== JUDILIBRE
@mcp.tool()
async def judilibre_search(
    query: str,
    jurisdiction: str | None = None,
    chamber: str | None = None,
    date_start: str | None = None,
    date_end: str | None = None,
    publication: str | None = None,
    page: int = 0,
    page_size: int = 10,
    environment: str | None = None,
) -> dict[str, Any]:
    """Recherche de décisions de justice (Cour de cassation, cours d'appel, tribunaux judiciaires) via JUDILIBRE.

    jurisdiction : cc (Cour de cassation), ca (cours d'appel), tj (tribunaux judiciaires).
    chamber : ex. civ1, civ2, civ3, comm, soc, cr, mi, pl. publication : b (Bulletin), r (Rapport), l (Lettre), c (communiqué), n (non publié).
    Dates : AAAA-MM-JJ. page commence à 0.
    """
    st = state()
    params = {"query": query, "jurisdiction": jurisdiction, "chamber": chamber, "date_start": date_start, "date_end": date_end,
              "publication": publication, "page": page, "page_size": page_size, "resolve_references": "true"}
    try:
        res = await st.client.request(st.registry.get("judilibre"), "GET", "/search", query=params, env=environment)
    except Exception as exc:
        return _error(exc)
    data = res.get("data")
    if res.get("ok") and isinstance(data, dict):
        res["data"] = {
            "total": data.get("total"),
            "page": data.get("page"),
            "results": [
                {k: r.get(k) for k in ("id", "jurisdiction", "chamber", "number", "decision_date", "solution", "publication", "summary", "themes") if r.get(k)}
                | {"highlights": [h for v in (r.get("highlights") or {}).values() for h in v][:3]}
                for r in data.get("results", [])
            ],
        }
    return _truncate(res, None)


@mcp.tool()
async def judilibre_get_decision(decision_id: str, max_chars: int | None = None, environment: str | None = None) -> dict[str, Any]:
    """Texte intégral et métadonnées d'une décision JUDILIBRE (identifiant renvoyé par judilibre_search)."""
    st = state()
    try:
        res = await st.client.request(
            st.registry.get("judilibre"), "GET", "/decision", query={"id": decision_id, "resolve_references": "true"}, env=environment
        )
    except Exception as exc:
        return _error(exc)
    data = res.get("data")
    if res.get("ok") and isinstance(data, dict):
        keep = ("id", "jurisdiction", "chamber", "number", "decision_date", "ecli", "solution", "publication", "summary", "themes", "visa", "rapprochements", "text")
        res["data"] = {k: data.get(k) for k in keep if data.get(k)}
    return _truncate(res, max_chars)


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":
    main()
