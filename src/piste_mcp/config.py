"""Configuration lue dans les variables d'environnement (et un fichier .env optionnel)."""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

ENVIRONMENTS: dict[str, dict[str, str]] = {
    "production": {
        "oauth": "https://oauth.piste.gouv.fr/api/oauth/token",
        "gateway": "https://api.piste.gouv.fr",
    },
    "sandbox": {
        "oauth": "https://sandbox-oauth.piste.gouv.fr/api/oauth/token",
        "gateway": "https://sandbox-api.piste.gouv.fr",
    },
}

# Préfixe des variables par environnement : PISTE_CLIENT_ID (production), PISTE_SANDBOX_CLIENT_ID (sandbox)
_ENV_PREFIX = {"production": "PISTE_", "sandbox": "PISTE_SANDBOX_"}


def load_dotenv(path: Path) -> None:
    """Charge un fichier KEY=VALUE sans écraser les variables déjà définies."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Credentials:
    client_id: str
    client_secret: str


@dataclass
class Settings:
    default_env: str = "production"
    credentials: dict[str, Credentials] = field(default_factory=dict)
    # Valeur prête pour l'en-tête « cpro-account » (base64 de login:motdepasse) des API Chorus Pro
    cpro_account: dict[str, str] = field(default_factory=dict)
    specs_dir: Path = PROJECT_ROOT / "specs"
    state_dir: Path = PROJECT_ROOT / ".state"
    timeout: float = 60.0
    max_response_chars: int = 40_000
    max_retries: int = 3
    max_wait_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(Path(os.environ.get("PISTE_DOTENV", PROJECT_ROOT / ".env")))
        env = os.environ
        default_env = env.get("PISTE_ENV", "production").lower()
        if default_env not in ENVIRONMENTS:
            raise ValueError(f"PISTE_ENV doit valoir {sorted(ENVIRONMENTS)}, pas {default_env!r}")

        credentials: dict[str, Credentials] = {}
        cpro: dict[str, str] = {}
        for name, prefix in _ENV_PREFIX.items():
            cid, secret = env.get(f"{prefix}CLIENT_ID"), env.get(f"{prefix}CLIENT_SECRET")
            if cid and secret:
                credentials[name] = Credentials(cid.strip(), secret.strip())
            login, pwd = env.get(f"{prefix}CPRO_LOGIN"), env.get(f"{prefix}CPRO_PASSWORD")
            if login and pwd:
                cpro[name] = base64.b64encode(f"{login}:{pwd}".encode()).decode()

        return cls(
            default_env=default_env,
            credentials=credentials,
            cpro_account=cpro,
            specs_dir=Path(env.get("PISTE_SPECS_DIR", PROJECT_ROOT / "specs")),
            state_dir=Path(env.get("PISTE_STATE_DIR", PROJECT_ROOT / ".state")),
            timeout=float(env.get("PISTE_TIMEOUT", 60)),
            max_response_chars=int(env.get("PISTE_MAX_RESPONSE_CHARS", 40_000)),
            max_retries=int(env.get("PISTE_MAX_RETRIES", 3)),
            max_wait_seconds=float(env.get("PISTE_MAX_WAIT_SECONDS", 30)),
        )

    def resolve_env(self, env: str | None) -> str:
        name = (env or self.default_env).lower()
        if name not in ENVIRONMENTS:
            raise ValueError(f"Environnement inconnu {name!r} ; valeurs possibles : {sorted(ENVIRONMENTS)}")
        return name
