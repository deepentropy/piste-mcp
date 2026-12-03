import json

import httpx

from piste_mcp.client import PisteClient
from piste_mcp.config import Credentials, Settings
from piste_mcp.openapi import Spec
from piste_mcp.quota import QuotaManager
from piste_mcp.registry import ApiDef

SWAGGER2 = {
    "swagger": "2.0",
    "basePath": "/cpro/factures/v1",
    "paths": {
        "/consulter/facture": {
            "post": {
                "operationId": "consulterFacture",
                "summary": "Consulter une facture",
                "tags": ["Factures"],
                "parameters": [{"in": "body", "name": "body", "required": True, "schema": {"$ref": "#/definitions/Req"}}],
                "responses": {"200": {"description": "OK", "schema": {"$ref": "#/definitions/Node"}}},
            }
        },
        "/items/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True, "type": "string"}], "responses": {}}},
    },
    "definitions": {
        "Req": {"type": "object", "required": ["idFacture"], "properties": {"idFacture": {"type": "integer"}}},
        "Node": {"type": "object", "properties": {"child": {"$ref": "#/definitions/Node"}}},
    },
}

OAS3 = {
    "openapi": "3.0.1",
    "servers": [{"url": "https://api.piste.gouv.fr/cassation/judilibre/v1.0"}],
    "paths": {"/search": {"get": {"operationId": "search", "parameters": [{"name": "query", "in": "query", "schema": {"type": "string"}}], "responses": {}}}},
}


def test_swagger2_parsing_and_cycles():
    spec = Spec(SWAGGER2)
    assert spec.base_path == "/cpro/factures/v1"
    assert {o["operation"] for o in spec.list()} == {"consulterFacture", "get_items_id"}
    d = spec.describe(spec.find("consulterFacture"))
    assert d["body"]["schema"]["required"] == ["idFacture"]
    assert d["responses"]["200"]["schema"]["properties"]["child"] == "<Node>"
    assert spec.find("GET /items/{id}").operation_id == "get_items_id"
    assert spec.list(contains="facture")[0]["operation"] == "consulterFacture"


def test_oas3_base_path():
    assert Spec(OAS3).base_path == "/cassation/judilibre/v1.0"


async def test_client_token_quota_and_url(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if "oauth" in request.url.host:
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3600})
        if len([c for c in calls if "oauth" not in c.url.host]) == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(
            200,
            json={"ok": 1},
            headers={"x-rate-limit": '[{"window":0,"remaining":5},{"window":100,"remaining":42}]'},
        )

    settings = Settings(credentials={"production": Credentials("id", "secret")}, cpro_account={"production": "B64"}, state_dir=tmp_path)
    quotas = QuotaManager(tmp_path)
    client = PisteClient(settings, quotas, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    api = ApiDef(slug="factures", name="Factures", base_path="/cpro/factures/v1", cpro_account=True)

    res = await client.request(api, "GET", "/items/{id}", path_params={"id": "a/b"})
    assert res["ok"] and res["retries"] == 1
    assert res["quota"]["remaining_daily_min"] == 42
    last = calls[-1]
    assert str(last.url) == "https://api.piste.gouv.fr/cpro/factures/v1/items/a%2Fb"
    assert last.headers["authorization"] == "Bearer T"
    assert last.headers["cpro-account"] == "B64"
    assert sum("oauth" in c.url.host for c in calls) == 1
    usage = json.loads((tmp_path / "usage.json").read_text())
    assert usage["apis"]["factures"]["total"] == 2 and usage["apis"]["factures"]["http_429"] == 1

    # un chemin qui contient déjà le préfixe n'est pas doublé
    assert client.build_url(api, "/cpro/factures/v1/x", None, "sandbox") == "https://sandbox-api.piste.gouv.fr/cpro/factures/v1/x"
