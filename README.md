<p align="center"><img src="assets/logo.svg" alt="piste-mcp" width="440"></p>

# piste-mcp

Serveur [MCP](https://modelcontextprotocol.io) qui donne à un modèle de langage (Claude, Codex, etc.) l'accès aux API de l'État publiées sur la plateforme [PISTE](https://piste.gouv.fr) : Légifrance, JUDILIBRE, Justice back, DECP, DUME, Chorus Pro et facturation électronique G2B/PPF. Il gère le jeton OAuth et les quotas d'appel.

> **⚠️ Projet non officiel.** Ce serveur MCP est un projet indépendant. Il n'est ni produit, ni validé, ni soutenu par l'AIFE, la plateforme PISTE, la DILA, la Cour de cassation ou une autre administration. Le logo s'inspire librement de l'identité visuelle de PISTE et n'est pas un logo officiel. Les données restent soumises aux CGU de chaque API sur piste.gouv.fr.

---

## 1. Procédure manuelle préalable (à faire une fois)

Rien ne fonctionne tant que ces étapes ne sont pas faites sur le site de PISTE. Elles ne peuvent pas être automatisées.

### 1.1 Créer un compte PISTE

1. Aller sur <https://piste.gouv.fr> et cliquer sur **Inscription**.
2. Valider l'adresse électronique avec le lien reçu, puis se connecter.

### 1.2 Accepter les conditions générales (CGU) des API

1. Menu **API** → **Consentement CGU API**.
2. Dans la liste, cocher la case **Consentement CGU** de chaque API voulue (on peut toutes les cocher).
3. Cliquer sur le bouton **Valider mes choix CGU**.

Une API dont les CGU ne sont pas acceptées n'apparaît pas dans la liste de l'étape 1.4.

### 1.3 Créer une application

1. Menu **Applications** → **Créer une application**.
2. Choisir l'environnement :
   - **Production** pour les vraies données (Légifrance, JUDILIBRE, DECP…) ;
   - **Sandbox** pour les essais. Une application sandbox a ses propres identifiants : ils ne fonctionnent pas en production, et inversement.
3. Donner un nom, puis enregistrer.

### 1.4 Rattacher les API à l'application (étape souvent oubliée)

1. Menu **Applications** → ouvrir l'application → cliquer sur le bouton **Modifier l'application**.
2. Dans la liste des API, **sélectionner chaque API** voulue (par exemple Légifrance, JUDILIBRE, API DECP…).
3. Cliquer sur **Appliquer les modifications**, puis attendre quelques minutes.

Accepter les CGU ne suffit pas. Sans cette étape, le jeton est bien délivré mais chaque appel renvoie **HTTP 403 Forbidden**.

### 1.5 Récupérer les identifiants OAuth

Sur la page de l'application, section **Identifiants OAuth** : copier le **Client ID** et le **Client Secret**.

La **Clé API** (API Key) affichée sur la même page **ne sert pas** ici. Si on utilise la clé API ou les identifiants d'un autre environnement, l'authentification échoue avec `invalid_client`.

### 1.6 Chorus Pro et facturation électronique G2B (seulement si on les utilise)

Les API Chorus Pro (Factures, FacturesTravaux, EngagementJuridique, Engagements, Structures, Transverses, Utilisateurs, Référentiel des Organisations, Tickets) et G2B (Annuaire G2B, Dépôt flux, E-Reporting, Recherche Factures) exigent en plus un **compte technique Chorus Pro**. Le serveur l'envoie dans l'en-tête `cpro-account`.

D'après la documentation publiée dans la spécification de l'API Utilisateurs :

1. **Créer un compte utilisateur Chorus Pro.** Pour la sandbox, c'est l'environnement de qualification : <https://chorus-pro.gouv.fr/qualif>.
2. **En qualification, générer un jeu de données d'essai** (le « matelas de données ») : <https://communaute.chorus-pro.gouv.fr/documentation/portail-de-qualification-sur-chorus-pro>.
3. **Créer un raccordement OAuth2** dans Chorus Pro, qui fournit l'identifiant et le mot de passe du compte technique : <https://communaute.chorus-pro.gouv.fr/documentation/aides-aux-developpeurs-api-en-mode-oauth2/>.
4. **Reporter ces valeurs** dans `PISTE_CPRO_LOGIN` / `PISTE_CPRO_PASSWORD` (ou `PISTE_SANDBOX_CPRO_*`). Voir la section 2.

### 1.7 Consulter ses quotas

PISTE ne publie pas de quotas chiffrés : ils sont fixés par application. Ils sont visibles sur la page de l'application (**Consulter les quotas**).

---

## 2. Installation

Prérequis : [uv](https://docs.astral.sh/uv/) et Python 3.11 ou plus récent.

```bash
git clone https://github.com/deepentropy/piste-mcp.git
cd piste-mcp
uv sync
cp .env.example .env      # puis remplir .env
```

Contenu de `.env`. Ce fichier ne doit jamais être versionné, et le `.gitignore` l'exclut.

```ini
PISTE_ENV=production                 # environnement par défaut : production ou sandbox
PISTE_CLIENT_ID=...                  # identifiants OAuth de l'application de production
PISTE_CLIENT_SECRET=...
# PISTE_SANDBOX_CLIENT_ID=...        # identifiants de l'application sandbox (optionnel)
# PISTE_SANDBOX_CLIENT_SECRET=...
# PISTE_CPRO_LOGIN=...               # compte technique Chorus Pro (production)
# PISTE_CPRO_PASSWORD=...
# PISTE_SANDBOX_CPRO_LOGIN=...       # compte technique Chorus Pro (qualification)
# PISTE_SANDBOX_CPRO_PASSWORD=...
```

Variables facultatives :

| Variable | Défaut | Rôle |
|---|---|---|
| `PISTE_DOTENV` | `<projet>/.env` | autre emplacement du fichier `.env` |
| `PISTE_SPECS_DIR` | `<projet>/specs` | dossier des spécifications OpenAPI |
| `PISTE_STATE_DIR` | `<projet>/.state` | compteurs d'appels et limites personnalisées |
| `PISTE_TIMEOUT` | `60` | délai d'attente HTTP (secondes) |
| `PISTE_MAX_RESPONSE_CHARS` | `40000` | taille maximale d'une réponse renvoyée au modèle |
| `PISTE_MAX_RETRIES` | `3` | nouvelles tentatives sur 429 / 502 / 503 / 504 |
| `PISTE_MAX_WAIT_SECONDS` | `30` | attente maximale avant de refuser un appel pour cause de quota |

### Vérifier l'accès

```bash
uv run python -c "import asyncio, json; from piste_mcp import server as s; print(json.dumps(asyncio.run(s.legifrance_get_code_article('Code civil', '371-1')), ensure_ascii=False)[:600])"
```

Une réponse `"ok": true` avec le texte de l'article confirme que tout fonctionne.

| Erreur | Cause probable |
|---|---|
| `invalid_client` | mauvais identifiants : clé API au lieu du Client ID, ou identifiants d'un autre environnement |
| `403` | API non cochée dans l'application (étape 1.4), ou chemin inexistant dans l'API |
| `400` sur Chorus Pro / G2B | compte technique absent (étape 1.6) |

---

## 3. Déclarer le serveur dans un client MCP

Commande de lancement (transport stdio) :

```bash
uv run --directory /chemin/vers/piste-mcp piste-mcp
```

- **Atelier** : Paramètres → MCP servers, ou en HTTP sur `POST /api/mcp` :
  `{"name":"piste","type":"stdio","command":"uv","args":["run","--directory","${ATELIER_ROOT}/piste-mcp","piste-mcp"]}`.
  Tous les modèles d'Atelier y ont alors accès.
- **Claude Code** :
  `claude mcp add piste -s user -- uv run --directory /chemin/vers/piste-mcp piste-mcp`.
- **Autres clients** (Claude Desktop, etc.) : déclarer `command: "uv"` et
  `args: ["run", "--directory", "/chemin/vers/piste-mcp", "piste-mcp"]`.

---

## 4. Outils exposés

| Outil | Rôle |
|---|---|
| `piste_list_apis` | liste des API, chemin de base, état de la spécification, identifiants configurés |
| `piste_list_operations` | opérations d'une API, avec un filtre par texte ou par tag |
| `piste_describe_operation` | paramètres, schéma du corps et réponses d'une opération |
| `piste_call` | appel d'une opération (`operation`), ou appel libre (`method` + `path`), en production ou en sandbox |
| `piste_quota_status` | consommation du jour et du mois, limites locales, quotas restants signalés par PISTE |
| `piste_set_quota` | modifie les limites locales d'une API, ou de l'ensemble avec `"*"` |
| `piste_install_spec` | installe ou met à jour une spécification depuis une URL ou un fichier |
| `legifrance_search` | recherche plein texte (codes, lois, JORF, jurisprudence, conventions collectives…) |
| `legifrance_get_article` | texte intégral d'un article à partir de son identifiant (LEGIARTI…) |
| `legifrance_get_code_article` | article d'un code par son numéro, par exemple `Code civil` / `373-2-9`, à une date donnée |
| `judilibre_search` / `judilibre_get_decision` | recherche et texte intégral des décisions judiciaires |

### API couvertes

Les 25 API ci-dessous sont décrites dans `src/piste_mcp/catalog.toml`. Leurs spécifications OpenAPI sont dans `specs/` (toutes sauf Tickets).

| Famille | API (identifiant) |
|---|---|
| Droit et justice | `legifrance`, `judilibre`, `justice_back` |
| Commande publique | `decp`, `dume_acheteurs`, `dume_operateurs`, `dume_donnees`, `dume_metadonnees`, `dume_referentiels`, `dume_ecertis`, `dume_attestations` |
| Chorus Pro | `factures`, `factures_travaux`, `engagements_juridiques`, `engagements`, `structures`, `transverses`, `utilisateurs`, `organisations`, `tickets` |
| Facturation électronique (PPF / G2B) | `annuaire_ppf`, `annuaire_g2b`, `g2b_flux`, `g2b_reporting`, `g2b_factures` |

Chaque préfixe a été vérifié sur la passerelle de production le 03/12/2026. Tickets n'a pas de spécification publique : on l'appelle avec `method` + `path`.

---

## 5. Gestion des quotas

1. **Limites locales.** On peut fixer un nombre maximal d'appels par seconde, par minute, par jour et par mois, pour chaque API et pour l'ensemble (`"*"`).
   - Valeurs par défaut (dans `catalog.toml`) : 10 requêtes/s par API, 20 requêtes/s au total.
   - Les compteurs du jour et du mois sont enregistrés dans `.state/usage.json` et repartent à zéro à minuit UTC.
   - Les limites modifiées avec `piste_set_quota` sont enregistrées dans `.state/quotas.json`.
2. **Retour de la passerelle.** Chaque réponse de PISTE contient l'en-tête `x-rate-limit`, qui indique ce qu'il reste à consommer. Le serveur le lit à chaque appel.
   - Si un compteur tombe à 0, les appels suivants attendent la fin de la fenêtre. Si l'attente dépasse `PISTE_MAX_WAIT_SECONDS`, l'appel est refusé avec un message clair.
   - Ce que l'on a observé le 03/12/2026 : `window: 0` correspond à une limite par seconde ; `window > 0` donne le nombre de secondes avant la remise à zéro quotidienne.
3. **Erreurs 429.** Le délai `Retry-After` est respecté, puis l'appel est retenté jusqu'à `PISTE_MAX_RETRIES` fois.

Le résultat de chaque appel inclut un résumé `quota` : requêtes restantes par seconde et par jour, et délai avant la remise à zéro.

---

## 6. Développement

```bash
uv run pytest          # tests unitaires (sans réseau)
```

- `src/piste_mcp/server.py` : outils MCP.
- `client.py` : appels HTTP, nouvelles tentatives.
- `auth.py` : jeton OAuth.
- `quota.py` : quotas.
- `openapi.py` : lecture des spécifications.
- `registry.py` et `catalog.toml` : catalogue des API.

Les spécifications de `specs/` proviennent du portail PISTE (récupérées le 03/12/2026). Pour les mettre à jour, utiliser `piste_install_spec` ou remplacer le fichier `specs/<identifiant>.json`.

## Limites connues

- **Justice back** renvoie HTTP 500 sur les points d'accès testés le 03/12/2026. Le problème semble venir du serveur, sans certitude.
- La passerelle PISTE renvoie **403** à la fois pour une API non autorisée et pour un chemin inexistant.
- Les API Chorus Pro et G2B n'ont pas été testées avec un compte technique.

## Avertissement

Projet indépendant et non officiel, fourni sans garantie. « PISTE », « Légifrance », « JUDILIBRE » et « Chorus Pro » sont des services de l'administration française cités uniquement pour décrire les API utilisées.
