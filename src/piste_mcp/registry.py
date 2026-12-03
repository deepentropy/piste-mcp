"""Catalogue des API PISTE (catalog.toml) et spécifications OpenAPI associées (dossier specs/)."""

from __future__ import annotations

import tomllib
import unicodedata
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from .config import Settings
from .openapi import SPEC_SUFFIXES, Spec
from .quota import GLOBAL, Limits


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return "".join(c for c in text.lower() if c.isalnum())


def _limits(raw: dict[str, Any] | None) -> Limits | None:
    if not raw:
        return None
    return Limits(**{k: int(v) for k, v in raw.items() if k in Limits.__dataclass_fields__})


@dataclass
class ApiDef:
    slug: str
    name: str
    family: str = ""
    description: str = ""
    base_path: str | None = None
    status: str = "unknown"
    cpro_account: bool = False
    docs: str = ""
    spec_url: str = ""
    notes: str = ""
    quota: Limits | None = None
    spec: Spec | None = None
    spec_error: str | None = None
    aliases: list[str] = field(default_factory=list)

    @property
    def effective_base_path(self) -> str | None:
        return self.base_path or (self.spec.base_path if self.spec else None)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"api": self.slug, "name": self.name, "family": self.family, "description": self.description}
        out["base_path"] = self.effective_base_path or "inconnu"
        out["base_path_status"] = self.status
        out["spec"] = f"{len(self.spec.operations)} opérations" if self.spec else (self.spec_error or "absente")
        if self.cpro_account:
            out["requires_cpro_account"] = True
        return out


class Registry:
    def __init__(self, settings: Settings):
        self.settings = settings
        raw = tomllib.loads(resources.files("piste_mcp").joinpath("catalog.toml").read_text(encoding="utf-8"))
        self._defaults = raw.get("defaults", {})
        self._global = raw.get("global", {})
        self.apis: dict[str, ApiDef] = {}
        for slug, item in raw.get("apis", {}).items():
            self.apis[slug] = ApiDef(
                slug=slug,
                name=item["name"],
                family=item.get("family", ""),
                description=item.get("description", ""),
                base_path=(item.get("base_path") or "").rstrip("/") or None,
                status=item.get("status", "unknown"),
                cpro_account=bool(item.get("cpro_account", False)),
                docs=item.get("docs", ""),
                spec_url=item.get("spec_url", ""),
                notes=item.get("notes", ""),
                quota=_limits(item.get("quota")),
                aliases=item.get("aliases", []),
            )
        self.load_specs()

    def load_specs(self) -> None:
        for api in self.apis.values():
            api.spec, api.spec_error = None, None
            path = self.spec_path(api)
            if path is None:
                continue
            try:
                api.spec = Spec.load(path)
            except Exception as exc:  # spec illisible : on le signale sans bloquer le serveur
                api.spec_error = f"spec illisible ({path.name}) : {exc}"

    def spec_path(self, api: ApiDef) -> Path | None:
        for suffix in SPEC_SUFFIXES:
            candidate = self.settings.specs_dir / f"{api.slug}{suffix}"
            if candidate.is_file():
                return candidate
        return None

    def get(self, name: str) -> ApiDef:
        key = _norm(name)
        for api in self.apis.values():
            if key in {_norm(api.slug), _norm(api.name), *(_norm(a) for a in api.aliases)}:
                return api
        raise KeyError(f"API inconnue {name!r}. Utiliser piste_list_apis pour voir les identifiants disponibles.")

    def default_limits(self) -> dict[str, Limits]:
        out: dict[str, Limits] = {"default": _limits(self._defaults.get("quota")) or Limits()}
        out[GLOBAL] = _limits(self._global.get("quota")) or Limits()
        for slug, api in self.apis.items():
            if api.quota:
                out[slug] = out["default"].merged(api.quota)
        return out
