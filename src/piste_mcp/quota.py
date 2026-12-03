"""Gestion des quotas.

Trois niveaux :
1. Limites locales configurables (par seconde, minute, jour, mois), par API et globales (clé "*").
   Les compteurs jour/mois sont persistés dans ``<state_dir>/usage.json`` (jours et mois en UTC).
2. Retour de la passerelle PISTE : l'en-tête ``x-rate-limit`` (liste JSON de {window, type, remaining})
   est mémorisé ; si un compteur restant tombe à 0, les appels suivants attendent la fin de la fenêtre.
   Interprétation observée le 03/12/2026 : window=0 correspond à une limite par seconde, window>0 au
   nombre de secondes avant la remise à zéro quotidienne (minuit UTC).
3. Réponses HTTP 429 : respect de ``Retry-After`` (géré avec le client, voir client.py).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

GLOBAL = "*"


class QuotaExceeded(RuntimeError):
    pass


@dataclass
class Limits:
    per_second: int | None = None
    per_minute: int | None = None
    per_day: int | None = None
    per_month: int | None = None

    def merged(self, other: "Limits | None") -> "Limits":
        if other is None:
            return Limits(**asdict(self))
        return Limits(**{f.name: (getattr(other, f.name) if getattr(other, f.name) is not None else getattr(self, f.name)) for f in fields(self)})

    def as_dict(self) -> dict[str, int]:
        return {k: v for k, v in asdict(self).items() if v}


def parse_rate_limit_header(value: str | None) -> list[dict[str, Any]]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and "remaining" in item:
            try:
                out.append({"window": int(item.get("window", 0)), "type": item.get("type"), "remaining": int(item["remaining"])})
            except (TypeError, ValueError):
                continue
    return out


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


class QuotaManager:
    def __init__(
        self,
        state_dir: Path,
        defaults: dict[str, Limits] | None = None,
        max_wait_seconds: float = 30.0,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self._state_dir = Path(state_dir)
        self._defaults = defaults or {}
        self._max_wait = max_wait_seconds
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._windows: dict[str, dict[int, deque[float]]] = {}
        self._gateway: dict[str, dict[str, Any]] = {}
        self._overrides: dict[str, Limits] = self._load_overrides()
        self._usage: dict[str, Any] = self._load_usage()

    # ------------------------------------------------------------------ persistance
    @property
    def _usage_file(self) -> Path:
        return self._state_dir / "usage.json"

    @property
    def _overrides_file(self) -> Path:
        return self._state_dir / "quotas.json"

    def _load_usage(self) -> dict[str, Any]:
        try:
            data = json.loads(self._usage_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("apis", {})
        return data

    def _load_overrides(self) -> dict[str, Limits]:
        try:
            raw = json.loads(self._overrides_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        known = {f.name for f in fields(Limits)}
        return {k: Limits(**{kk: vv for kk, vv in v.items() if kk in known}) for k, v in raw.items()}

    def _write(self, path: Path, data: Any) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    # ------------------------------------------------------------------ limites
    def limits_for(self, key: str) -> Limits:
        base = self._defaults.get(key, Limits() if key == GLOBAL else self._defaults.get("default", Limits()))
        return base.merged(self._overrides.get(key))

    def set_limits(self, key: str, **values: int | None) -> Limits:
        """None = inchangé, 0 = illimité (masque aussi la valeur par défaut)."""
        current = self._overrides.setdefault(key, Limits())
        for name, value in values.items():
            if value is not None:
                setattr(current, name, max(0, int(value)))
        stored = {k: {f.name: getattr(lim, f.name) for f in fields(Limits) if getattr(lim, f.name) is not None} for k, lim in self._overrides.items()}
        self._write(self._overrides_file, stored)
        return self._effective(key)

    def reset_limits(self, key: str) -> Limits:
        """Supprime les surcharges de l'utilisateur pour revenir aux valeurs par défaut."""
        self._overrides.pop(key, None)
        stored = {k: {f.name: getattr(lim, f.name) for f in fields(Limits) if getattr(lim, f.name) is not None} for k, lim in self._overrides.items()}
        self._write(self._overrides_file, stored)
        return self._effective(key)

    def _effective(self, key: str) -> Limits:
        lim = self.limits_for(key)
        # 0 stocké = illimité explicite
        return Limits(**{f.name: (getattr(lim, f.name) or None) for f in fields(Limits)})

    # ------------------------------------------------------------------ compteurs
    def _rollover(self, now: float) -> None:
        day, month = _utc(now).strftime("%Y-%m-%d"), _utc(now).strftime("%Y-%m")
        if self._usage.get("day") != day:
            self._usage["day"] = day
            for entry in self._usage["apis"].values():
                entry["day"] = 0
        if self._usage.get("month") != month:
            self._usage["month"] = month
            for entry in self._usage["apis"].values():
                entry["month"] = 0

    def _entry(self, key: str) -> dict[str, Any]:
        return self._usage["apis"].setdefault(key, {"day": 0, "month": 0, "total": 0, "http_429": 0, "last_call": None})

    def _window(self, key: str, seconds: int, now: float) -> deque[float]:
        dq = self._windows.setdefault(key, {}).setdefault(seconds, deque())
        while dq and dq[0] <= now - seconds:
            dq.popleft()
        return dq

    def _next_reset(self, now: float, period: str) -> str:
        d = _utc(now)
        if period == "day":
            nxt = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return nxt.isoformat()

    async def acquire(self, api: str) -> None:
        """Réserve un appel pour l'API ; attend si nécessaire, lève QuotaExceeded sinon."""
        async with self._lock:
            while True:
                now = self._clock()
                self._rollover(now)
                keys = (api, GLOBAL)
                for key in keys:
                    lim, entry = self._effective(key), self._entry(key)
                    label = "global" if key == GLOBAL else f"de l'API {key}"
                    if lim.per_day and entry["day"] >= lim.per_day:
                        raise QuotaExceeded(f"Quota journalier {label} atteint ({entry['day']}/{lim.per_day}) ; remise à zéro le {self._next_reset(now, 'day')}.")
                    if lim.per_month and entry["month"] >= lim.per_month:
                        raise QuotaExceeded(f"Quota mensuel {label} atteint ({entry['month']}/{lim.per_month}) ; remise à zéro le {self._next_reset(now, 'month')}.")

                wait = max(0.0, self._gateway.get(api, {}).get("blocked_until", 0.0) - now)
                for key in keys:
                    lim = self._effective(key)
                    for seconds, limit in ((1, lim.per_second), (60, lim.per_minute)):
                        if limit:
                            dq = self._window(key, seconds, now)
                            if len(dq) >= limit:
                                wait = max(wait, dq[0] + seconds - now)

                if wait <= 0:
                    for key in keys:
                        for seconds in (1, 60):
                            self._window(key, seconds, now).append(now)
                        entry = self._entry(key)
                        entry["day"] += 1
                        entry["month"] += 1
                        entry["total"] += 1
                        entry["last_call"] = _utc(now).isoformat(timespec="seconds")
                    self._write(self._usage_file, self._usage)
                    return
                if wait > self._max_wait:
                    raise QuotaExceeded(f"Quota de l'API {api} momentanément épuisé ; nouvel essai possible dans {wait:.0f} s.")
                await self._sleep(wait)

    def record_response(self, api: str, status: int, headers: Any) -> dict[str, Any] | None:
        """Mémorise l'état des quotas renvoyé par la passerelle ; renvoie un résumé."""
        now = self._clock()
        quotas = parse_rate_limit_header(headers.get("x-rate-limit") if headers is not None else None)
        state = self._gateway.setdefault(api, {"blocked_until": 0.0})
        if quotas:
            state["quotas"] = quotas
            state["observed_at"] = now
            for q in quotas:
                if q["remaining"] <= 0:
                    state["blocked_until"] = max(state["blocked_until"], now + (q["window"] if q["window"] > 0 else 1))
        if status == 429:
            self._entry(api)["http_429"] += 1
            retry = _retry_after(headers)
            state["blocked_until"] = max(state["blocked_until"], now + (retry if retry is not None else 1.0))
            self._write(self._usage_file, self._usage)
        return self._gateway_summary(api, now)

    def _gateway_summary(self, api: str, now: float) -> dict[str, Any] | None:
        state = self._gateway.get(api)
        if not state or "quotas" not in state:
            return None
        quotas = state["quotas"]
        per_second = [q["remaining"] for q in quotas if q["window"] == 0]
        daily = [q for q in quotas if q["window"] > 0]
        summary: dict[str, Any] = {}
        if per_second:
            summary["remaining_per_second_min"] = min(per_second)
        if daily:
            tightest = min(daily, key=lambda q: q["remaining"])
            age = now - state["observed_at"]
            summary["remaining_daily_min"] = tightest["remaining"]
            summary["daily_reset_in_s"] = max(0, int(tightest["window"] - age))
        if state["blocked_until"] > now:
            summary["blocked_for_s"] = round(state["blocked_until"] - now, 1)
        return summary

    def status(self, api: str | None = None, known_apis: list[str] | None = None) -> dict[str, Any]:
        now = self._clock()
        self._rollover(now)
        keys = [api] if api else sorted(set(self._usage["apis"]) | set(known_apis or []) | {GLOBAL})
        out: dict[str, Any] = {
            "utc_day": self._usage["day"],
            "utc_month": self._usage["month"],
            "next_daily_reset": self._next_reset(now, "day"),
        }
        apis = {}
        for key in keys:
            entry = self._usage["apis"].get(key, {"day": 0, "month": 0, "total": 0, "http_429": 0, "last_call": None})
            item: dict[str, Any] = {
                "limits": self._effective(key).as_dict(),
                "usage": {**entry, "last_second": len(self._window(key, 1, now)), "last_minute": len(self._window(key, 60, now))},
            }
            gateway = self._gateway_summary(key, now)
            if gateway:
                item["gateway"] = gateway
            if api or entry["total"] or key == GLOBAL:
                apis[key] = item
        out["apis"] = apis
        return out


def _retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime

            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError):
            return None
